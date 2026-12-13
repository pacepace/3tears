"""A copy counts a withheld state's change only once that state has committed at the change's own write.

Why (the owner's ruling of 2026-12-13, Design A of ``design-dead-write-rows-stay-out``; reports' dev, 2026-12-13
16:15Z): an LSF update died part way and left 36 states withheld; both pods then started from the volume and labelled
every one "held" for good (``CopyFollower._label`` compared the scope against an epoch the start never kept), and the
forecast loader spun about 340 empty loads in ten minutes. A copy now applies a withheld state's changes whose write
version is at most the state's committed epoch, holds back only those above it, and labels the state only withheld at
that epoch once nothing at or below it is held back, whatever it started from: the volume, a checkpoint, or both. A
full a writer published before the commit gate is refused while a scope of it is withheld.

The world: one scoped table keyed ``(state, run_id, geo_id)``, every load a run replacing its ``{state, run_id}``
prefix from its delta file, as reports' LSF loads do. L3 is never read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from prometheus_client import REGISTRY  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_checkpoint import CopyCheckpoints  # noqa: E402
import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

_TABLE = "lsf"
_KEY = ("state", "run_id", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="run_id", column_type=BIGINT_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_FOLLOWED = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)
#: a table no delta file carries, which a copy on the volume keeps in its checkpoint (empty here: L3 answers no row)
_PLAIN = FollowedTable(name="plain", key=_KEY, columns=_COLUMNS, scope=("state", "state:"))
_TYPES = rail_arrow_types(_COLUMNS)
_SCHEMA = pa.schema(list(_TYPES.items()))
_NAMES = list(_SCHEMA.names)
_ROWS = 4
#: the votes of a dead write's rows: no committed write wrote them
_DEAD = 999


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    yield tmp_path


def _runs(states: Sequence[str], run: int, votes: int, rows: int = _ROWS) -> Any:
    """a run's rows of each state, each key once."""
    count = len(states) * rows
    return pa.table(
        {
            "state": pa.array([state for state in states for _ in range(rows)], pa.string()),
            "run_id": pa.array([run] * count, pa.int64()),
            "geo_id": pa.array([geo for _ in states for geo in range(rows)], pa.int64()),
            "votes": pa.array([votes] * count, pa.int64()),
        }
    ).cast(_SCHEMA)


class _Log:
    """the table's write generation and its change records; each record read counted."""

    def __init__(self) -> None:
        self.count = 1
        self.records: dict[str, EpochChange] = {}
        self.read = 0
        #: called once, after the generation is answered at the next read of it (a commit landing just after)
        self.after_current: Any = None

    async def current(self, table: str) -> str:
        token = f"inc:{self.count}"
        hook, self.after_current = self.after_current, None
        if hook is not None:
            hook()
        return token

    def load(self, states: Sequence[str], run: int, delta_file: str) -> str:
        """a run's commit: each state's (state, run) prefix replaced from its delta file."""
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(
            table=_TABLE,
            token=token,
            whole_table=True,
            prefixes=[{"state": state, "run_id": str(run)} for state in states],
            delta_file=delta_file,
        )
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        self.read += 1
        return self.records.get(token)

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        self.read += len(tokens)
        return tuple(self.records.get(token) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record as ``ScopeEpochs.settled`` answers it with no write in progress: each scope's epoch, the
    scopes pending (a dead write's withhold), and of those the ones only withheld (``EpochSnapshot.withheld``)."""

    def __init__(self, states: Sequence[str] = ("VA", "IL")) -> None:
        self.version = 1
        #: the last number a write began at: each begin takes the next, committed or not
        self.issued = 1
        self.epochs = {f"state:{state}": 1 for state in states}
        self.withheld: frozenset[str] = frozenset()
        self.reads = 0
        #: with lanes: every row holding a scope pending (``EpochSnapshot.holders``), each lane row's epoch
        #: (``lane_epochs``) and the lanes; None for a record that names no rows
        self.holders: dict[str, int] | None = None
        self.lane_epochs: dict[str, int] = {}
        self.lanes: frozenset[str] = frozenset()

    async def settled(self) -> Any:
        self.reads += 1
        laned = (
            {"holders": dict(self.holders), "lane_epochs": dict(self.lane_epochs), "lanes": self.lanes}
            if self.holders is not None
            else {}
        )
        return SimpleNamespace(
            version=self.version, epochs=dict(self.epochs), pending=self.withheld, withheld=self.withheld, **laned
        )

    def begin(self) -> int:
        """a write's version: above every number taken before, as ``ScopeEpochs.begin`` takes it."""
        self.issued += 1
        return self.issued

    def commit(self, version: int, *states: str) -> None:
        """write ``version`` commits ``states``: each moves to it."""
        self.version = version
        for state in states:
            self.epochs[f"state:{state}"] = version


class _L3:
    """L3, never read: every statement counted."""

    def __init__(self) -> None:
        self.statements = 0

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return []


class _Objects:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put(self, name: str, data: bytes) -> None:
        self.objects[name] = data

    async def get(self, name: str) -> bytes:
        return self.objects[name]

    async def require_room(self, objects: Sequence[tuple[str, int]]) -> int:
        return sum(size for _, size in objects)

    async def list_names(self, *, prefix: str = "") -> list[str]:
        return [n for n in self.objects if n.startswith(prefix)]

    async def retire(self, names: list[str]) -> None:
        for name in names:
            self.objects.pop(name, None)


class _Pointers:
    def __init__(self) -> None:
        self.entries: dict[str, tuple[bytes, int]] = {}
        self.revision = 0

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        return self.entries.get(key)

    async def create(self, *, key: str, value: bytes, ttl: Any = None) -> int | None:
        if key in self.entries:
            return None
        self.revision += 1
        self.entries[key] = (value, self.revision)
        return self.revision

    async def update(self, *, key: str, value: bytes, revision: int, ttl: Any = None) -> int | None:
        held = self.entries.get(key)
        if held is None or held[1] != revision:
            return None
        self.revision += 1
        self.entries[key] = (value, self.revision)
        return self.revision

    async def delete(self, *, key: str, revision: int | None = None, marker_ttl: Any = None) -> bool:
        return self.entries.pop(key, None) is not None

    async def list_keys(self, *, prefix: str = "") -> list[str]:
        return [k for k in self.entries if k.startswith(prefix)]


def _encode(stamp: Any) -> Any:
    if isinstance(stamp, PartialStamp):
        return {"epochs": dict(stamp.epochs), "held": sorted(stamp.held), "version": stamp.version}
    return {"epochs": dict(stamp.epochs), "version": stamp.version}


def _decode(data: Any) -> Any:
    if "held" in data:
        return PartialStamp(epochs=data["epochs"], held=frozenset(data["held"]), version=data["version"])
    return SimpleNamespace(version=data["version"], epochs=data["epochs"], pending=frozenset(), withheld=frozenset())


def _saved(volume: Path, version: int, name: str, rows: Any) -> str:
    """a commit's delta file, named by its write's version as a writer names it (decision 53)."""
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    delta.arrow(rows, _NAMES)
    return write_delta_file(volume, delta, versioned_write_id(version, name))


def _commit(
    volume: Path, log: _Log, lock: _Scopes, states: Sequence[str], run: int, votes: int, rows: int = _ROWS
) -> None:
    """a write that commits ``states``: its file under its version, its record, the record's commit. Blocking."""
    version = lock.begin()
    file = _saved(volume, version, f"r{run}v{version}", _runs(states, run, votes, rows))
    log.load(states, run, file)
    lock.commit(version, *states)


def _dies(volume: Path, log: _Log, lock: _Scopes, states: Sequence[str], run: int, rows: int = _ROWS) -> None:
    """a write that lands its rows of ``states`` part way and dies: its file and record, its version never committed,
    and the writer's record withholding the states. Blocking."""
    version = lock.begin()
    file = _saved(volume, version, f"r{run}v{version}dead", _runs(states, run, _DEAD, rows))
    log.load(states, run, file)
    lock.withheld = lock.withheld | frozenset(f"state:{state}" for state in states)


def _full(
    volume: Path, log: _Log, votes: dict[str, int], *, gated: bool = True, term: int = 1, rows: int = _ROWS
) -> None:
    """the writer's full at the log's head: each state's run 1. Blocking."""
    folded = f"inc:{log.count}"
    parts = tuple(
        write_full_part(volume, _TABLE, f"state:{state}", _runs([state], 1, value, rows), folded, key=_KEY)
        for state, value in votes.items()
    )
    publish_full_manifest(
        volume, term=term, tables={_TABLE: FullTable(version=folded, parts=parts, commit_gated=gated)}
    )


class _Replica:
    """one copy: from the volume (``fulls``), from a checkpoint (``checkpoints``), or from both."""

    def __init__(
        self,
        volume: Path,
        log: _Log,
        lock: _Scopes,
        *,
        fulls: bool,
        checkpoints: tuple[_Objects, _Pointers] | None,
        owner: str,
    ) -> None:
        self.l3 = _L3()
        # with a checkpoint, a table no delta file carries beside: on the volume it is the checkpoint's alone
        tables = [_FOLLOWED] if checkpoints is None else [_FOLLOWED, _PLAIN]
        self.shared = SharedCopy(tables)
        registry = CollectionRegistry()
        for table in tables:
            registry.follow_generation(table.name)
        kept = None
        if checkpoints is not None:
            objects, pointers = checkpoints
            kept = CopyCheckpoints(
                name="lsf",
                tables=[_PLAIN] if fulls else tables,
                backend=self.shared.copy,
                store=objects,
                pointers=pointers,
                retire=objects.retire,
                owner=owner,
                encode_stamp=_encode,
                decode_stamp=_decode,
            )
        self.follower = CopyFollower(
            registry,
            tables,
            self.shared.copy,
            self.l3,
            settled=lock.settled,
            generation=log.current,
            changes=log,
            page_size=50_000,
            stamp_table="scope_epochs",
            fulls=VolumeFulls(volume, [_FOLLOWED], poll_seconds=0.01) if fulls else None,
            checkpoints=kept,
            drift_workers=COPY_WORKERS,
            queries=self.shared.queries,
        )

    async def start(self) -> None:
        self.follower.register()
        await self.shared.started()
        await self.follower.start()

    async def close(self) -> None:
        self.follower.stop()
        await self.shared.close()

    def votes(self, state: str) -> list[int]:
        """the votes of a state's rows, as the copy's current version serves them."""
        return sorted(int(row[3]) for row in self.shared.rows(_TABLE) if row[0] == state)


def _refusals() -> float:
    return REGISTRY.get_sample_value("copy_follower_ungated_full_refusals_total", {"table": _TABLE}) or 0.0


@pytest.mark.parametrize("start", ["volume", "checkpoint", "both"])
async def test_a_started_copy_applies_a_withheld_states_commit_holds_its_dead_write_and_says_only_withheld(
    _volume: Path, start: str
) -> None:
    """Flips if a copy started from the volume, a checkpoint or both, with IL's committed run 3 after its start point
    and a dead write's run 2 after that (IL withheld), does not apply run 3, applies any of run 2, or does not label IL
    only withheld at its committed epoch on its first pass and every later one. Before the fix, from the volume (alone
    or with a checkpoint, whose stamp a volume start drops) the copy held run 3 back with the dead write's and called
    IL held for good (reports' dev, 2026-12-13 16:15Z); from a checkpoint its label kept IL at the checkpoint's epoch,
    below the commit, for good. A copy on the volume keeps its other tables in the checkpoint (``plain``); one with no
    volume keeps the delta-files table there too."""
    log, lock = _Log(), _Scopes()
    objects, pointers = _Objects(), _Pointers()
    volume = start in ("volume", "both")

    def night() -> None:
        _commit(_volume, log, lock, ["VA"], 1, 10)
        _commit(_volume, log, lock, ["IL"], 1, 20)
        if volume:
            _full(_volume, log, {"VA": 10, "IL": 20})
        # a commit after the full: the first replica applies it before its checkpoint
        _commit(_volume, log, lock, ["VA"], 2, 11)

    # the first replica writes the checkpoint the second may start from: on the volume it loads the full; without it,
    # it starts before any write (L3 is empty) and follows every write from the log
    first = _Replica(_volume, log, lock, fulls=volume, checkpoints=(objects, pointers), owner="a")
    if volume:
        await asyncio.to_thread(night)
        await first.start()
    else:
        await first.start()
        # its whole read of an empty L3, done before any write
        assert await first.follower.catch_up()
        await asyncio.to_thread(night)
    try:
        assert await first.follower.catch_up()
        assert first.votes("VA") == [10] * _ROWS + [11] * _ROWS
        await first.follower.checkpointed()
        assert pointers.entries, "the first replica wrote no checkpoint"
    finally:
        await first.close()

    def after() -> None:
        # IL's run 3 commits after every start point; then a write dies part way through IL's run 2
        _commit(_volume, log, lock, ["IL"], 3, 30)
        _dies(_volume, log, lock, ["IL"], 2)

    await asyncio.to_thread(after)
    replica = _Replica(
        _volume, log, lock, fulls=volume, checkpoints=(objects, pointers) if start != "volume" else None, owner="b"
    )
    statements = 0
    await replica.start()
    try:
        statements = replica.l3.statements
        for attempt in range(3):
            await replica.follower.catch_up()
            stamp = replica.follower.stamp
            assert isinstance(stamp, PartialStamp) and stamp.held == frozenset({"state:IL"}), stamp
            assert stamp.withheld == frozenset({"state:IL"}), (
                f"pass {attempt + 1} after a start from {start} did not call IL only withheld"
            )
            assert stamp.epoch("state:IL") == lock.epochs["state:IL"], "IL labelled below its committed epoch"
            assert replica.votes("IL") == [20] * _ROWS + [30] * _ROWS, (
                f"pass {attempt + 1}: IL's committed run 3 not applied, or the dead write's run 2 applied"
            )
            assert replica.votes("VA") == [10] * _ROWS + [11] * _ROWS
        assert replica.l3.statements == statements, "a pass read L3"
    finally:
        await replica.close()


async def test_a_full_from_before_the_commit_gate_is_refused_loudly_while_a_scope_of_it_is_withheld(
    _volume: Path,
) -> None:
    """Flips if a copy starts a table from a full without ``commit_gated`` while a scope of that table is withheld:
    its parts may hold the dead write's part-way rows of that scope (a writer before the gate folded each commit as it
    landed), and the copy would serve them as committed. It refuses: the error says how to fix it, the counter moves,
    nothing is applied, L3 is not read."""
    log, lock = _Log(), _Scopes()

    def night() -> None:
        _commit(_volume, log, lock, ["VA"], 1, 10)
        _commit(_volume, log, lock, ["IL"], 1, 20)
        _dies(_volume, log, lock, ["IL"], 2)
        _full(_volume, log, {"VA": 10, "IL": _DEAD}, gated=False)

    await asyncio.to_thread(night)
    before = _refusals()
    replica = _Replica(_volume, log, lock, fulls=True, checkpoints=None, owner="b")
    try:
        with pytest.raises(copy_follower.UngatedFullRefusedError) as refused:
            await replica.start()
        said = str(refused.value)
        assert "HOW TO FIX" in said and "commit_gated" in said and "state:IL" in said, said
        assert _refusals() == before + 1
        assert replica.votes("IL") == [] and replica.votes("VA") == [], "a refused start applied rows"
        assert replica.l3.statements == 0
    finally:
        await replica.close()


async def test_a_full_from_before_the_commit_gate_loads_as_before_while_no_scope_is_withheld(_volume: Path) -> None:
    """Flips if the rolling upgrade's path is closed: a full without ``commit_gated`` while no scope is withheld holds
    no dead write's rows, and a new copy loads it as before, uncounted."""
    log, lock = _Log(), _Scopes()

    def night() -> None:
        _commit(_volume, log, lock, ["VA"], 1, 10)
        _commit(_volume, log, lock, ["IL"], 1, 20)
        _full(_volume, log, {"VA": 10, "IL": 20}, gated=False)

    await asyncio.to_thread(night)
    before = _refusals()
    replica = _Replica(_volume, log, lock, fulls=True, checkpoints=None, owner="b")
    await replica.start()
    try:
        assert await replica.follower.catch_up()
        assert replica.votes("IL") == [20] * _ROWS and replica.votes("VA") == [10] * _ROWS
        assert _refusals() == before
    finally:
        await replica.close()


async def test_a_commit_landing_between_the_generation_and_the_stamp_is_never_taken_as_applied(_volume: Path) -> None:
    """Flips if a pass applies a dead write's change, or calls IL only withheld, on the strength of a commit its stamp
    holds and its log read has not heard. IL is withheld by dead write D1; just after the pass reads the log's
    generation (before it reads the stamp), a rescue W rewrites D1's run and commits IL, and another write D2 dies
    part way through IL, so the stamp says IL is withheld at W's epoch. Taken at its word, the pass would apply D1's
    part-way rows without W's (unheard), and call IL caught up. The pass after it, having heard W, applies D1 then W,
    holds D2, and says only withheld at W's epoch."""
    log, lock = _Log(), _Scopes()

    def night() -> None:
        _commit(_volume, log, lock, ["VA"], 1, 10)
        _commit(_volume, log, lock, ["IL"], 1, 20)
        _full(_volume, log, {"VA": 10, "IL": 20})
        _dies(_volume, log, lock, ["IL"], 2)

    await asyncio.to_thread(night)
    replica = _Replica(_volume, log, lock, fulls=True, checkpoints=None, owner="b")
    await replica.start()
    try:
        await replica.follower.catch_up()
        stamp = replica.follower.stamp
        assert isinstance(stamp, PartialStamp) and stamp.withheld == frozenset({"state:IL"}), stamp

        def lands() -> None:
            # the rescue rewrites run 2 and commits IL; then another write dies part way through IL's run 5
            _commit(_volume, log, lock, ["IL"], 2, 40)
            _dies(_volume, log, lock, ["IL"], 5)

        log.after_current = lands
        await replica.follower.catch_up()
        stamp = replica.follower.stamp
        assert replica.votes("IL") == [20] * _ROWS, "a change applied on a commit the pass had not heard"
        assert isinstance(stamp, PartialStamp) and "state:IL" in stamp.held
        assert "state:IL" not in stamp.withheld, "IL called only withheld while the copy lacks a commit of it"
        await replica.follower.catch_up()
        stamp = replica.follower.stamp
        assert replica.votes("IL") == [20] * _ROWS + [40] * _ROWS
        assert isinstance(stamp, PartialStamp) and stamp.withheld == frozenset({"state:IL"})
        assert stamp.epoch("state:IL") == lock.epochs["state:IL"]
    finally:
        await replica.close()


async def test_another_lanes_commit_never_lets_the_withholding_lanes_dead_change_through(_volume: Path) -> None:
    """Flips if, with lanes, a dead write's change of IL is applied because another lane later committed IL past its
    version, or IL is then not called only withheld at the withholding lane's own last commit of it: that commit bounds
    what counts (``complete_copy.committed_bounds``, the copy's ``_withheld_bounds``), so the other lane's commit above
    it waits too (late, never wrong), as it does under a write in progress, and the copy holds IL exactly at the
    bound."""
    log, lock = _Log(), _Scopes()
    lsf_last = 0

    def night() -> None:
        nonlocal lsf_last
        _commit(_volume, log, lock, ["VA"], 1, 10)
        _commit(_volume, log, lock, ["IL"], 1, 20)
        lsf_last = lock.epochs["state:IL"]
        _full(_volume, log, {"VA": 10, "IL": 20})
        dead = lock.issued + 1
        _dies(_volume, log, lock, ["IL"], 2)
        # the ap lane commits IL's run 4 after the lsf lane's write died: IL's epoch moves, the lsf mark withholds it
        _commit(_volume, log, lock, ["IL"], 4, 40)
        lock.holders = {"*lane:lsf|state:IL": -dead}
        lock.lane_epochs = {"*lane:lsf|state:IL": lsf_last, "*lane:ap|state:IL": lock.epochs["state:IL"]}
        lock.lanes = frozenset({"lsf", "ap"})

    await asyncio.to_thread(night)
    replica = _Replica(_volume, log, lock, fulls=True, checkpoints=None, owner="b")
    await replica.start()
    try:
        for attempt in range(2):
            await replica.follower.catch_up()
            stamp = replica.follower.stamp
            assert replica.votes("IL") == [20] * _ROWS, f"pass {attempt + 1} applied a change above IL's bound"
            assert isinstance(stamp, PartialStamp) and "state:IL" in stamp.held
            if attempt:
                assert "state:IL" in stamp.withheld, f"pass {attempt + 1} kept IL held, not only withheld"
                assert stamp.epoch("state:IL") == lsf_last
    finally:
        await replica.close()


async def test_a_lanes_commit_not_touching_a_dead_writes_state_never_lets_its_change_through(_volume: Path) -> None:
    """Flips if a dead write's change of IL is applied, or IL is not called only withheld at the lane's last commit of
    it, once a later commit on the same lane that does not touch IL takes IL's epoch past the dead write's version:
    that commit never committed IL at the dead write, so the bound (``_withheld_bounds``) stays at the lane's own last
    commit of IL and below the dead write (the study "The exact rule with two lanes", 2026-12-13)."""
    log, lock = _Log(), _Scopes()
    lsf_last = dead = 0

    def night() -> None:
        nonlocal lsf_last, dead
        _commit(_volume, log, lock, ["VA"], 1, 10)
        _commit(_volume, log, lock, ["IL"], 1, 20)
        lsf_last = lock.epochs["state:IL"]
        _full(_volume, log, {"VA": 10, "IL": 20})
        dead = lock.issued + 1
        _dies(_volume, log, lock, ["IL"], 2)
        # the lane's next write commits VA only; the record's IL epoch passes the dead write's version anyway
        _commit(_volume, log, lock, ["VA"], 3, 30)
        lock.epochs["state:IL"] = lock.epochs["state:VA"]
        lock.holders = {"*lane:lsf|state:IL": -dead}
        lock.lane_epochs = {"*lane:lsf|state:IL": lsf_last, "*lane:lsf|state:VA": lock.epochs["state:VA"]}
        lock.lanes = frozenset({"lsf"})

    await asyncio.to_thread(night)
    assert lock.epochs["state:IL"] > dead > lsf_last
    replica = _Replica(_volume, log, lock, fulls=True, checkpoints=None, owner="b")
    await replica.start()
    try:
        for attempt in range(2):
            await replica.follower.catch_up()
            stamp = replica.follower.stamp
            assert replica.votes("IL") == [20] * _ROWS, f"pass {attempt + 1} applied the dead write's rows"
            assert sorted(replica.votes("VA")) == [10] * _ROWS + [30] * _ROWS, "the lane's commit of VA waits"
            assert isinstance(stamp, PartialStamp) and "state:IL" in stamp.held
            if attempt:
                assert "state:IL" in stamp.withheld, f"pass {attempt + 1} kept IL held, not only withheld"
                assert stamp.epoch("state:IL") == lsf_last
    finally:
        await replica.close()


async def test_a_change_naming_no_write_version_keeps_a_withheld_state_held(_volume: Path) -> None:
    """Flips if a change of a withheld state whose file names no write version (an older writer's file name) is
    applied, or the state called only withheld while it is held back: it may be a commit of the state, so the copy
    cannot say it holds the state at its committed epoch."""
    log, lock = _Log(), _Scopes()

    def night() -> None:
        _commit(_volume, log, lock, ["VA"], 1, 10)
        _commit(_volume, log, lock, ["IL"], 1, 20)
        _full(_volume, log, {"VA": 10, "IL": 20})
        # IL's run 3 committed by an older writer, its file of the older, unversioned name
        delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
        delta.arrow(_runs(["IL"], 3, 30), _NAMES)
        log.load(["IL"], 3, write_delta_file(_volume, delta, "il3-unversioned"))
        lock.commit(lock.begin(), "IL")
        _dies(_volume, log, lock, ["IL"], 2)

    await asyncio.to_thread(night)
    replica = _Replica(_volume, log, lock, fulls=True, checkpoints=None, owner="b")
    await replica.start()
    try:
        for attempt in range(2):
            await replica.follower.catch_up()
            stamp = replica.follower.stamp
            assert isinstance(stamp, PartialStamp) and "state:IL" in stamp.held, stamp
            assert "state:IL" not in stamp.withheld, f"pass {attempt + 1} called IL only withheld"
            assert replica.votes("IL") == [20] * _ROWS
    finally:
        await replica.close()


async def _night_start(volume: Path, rows: int, withheld: int, scopes: int) -> dict[str, int]:
    """a copy's start from the volume at night size: ``scopes`` states, each a part of ``rows`` rows a state, then one
    write committing the first ``withheld`` of them and one dying part way through the same states. What the start
    and its first passes read."""
    states = [f"S{at:03d}" for at in range(scopes)]
    log, lock = _Log(), _Scopes(states)
    dead = states[:withheld]

    def night() -> None:
        _full(volume, log, dict.fromkeys(states, 10), rows=rows)
        _commit(volume, log, lock, dead, 3, 30, rows=2)
        _dies(volume, log, lock, dead, 2, rows=2)

    await asyncio.to_thread(night)
    replica = _Replica(volume, log, lock, fulls=True, checkpoints=None, owner="b")
    await replica.start()
    try:
        lock.reads = log.read = 0
        for _ in range(2):
            await replica.follower.catch_up()
        stamp = replica.follower.stamp
        assert isinstance(stamp, PartialStamp) and stamp.withheld == frozenset(f"state:{state}" for state in dead)
        return {"l3_statements": replica.l3.statements, "records_read": log.read, "stamp_reads": lock.reads}
    finally:
        await replica.close()


async def test_a_night_size_start_with_withheld_scopes_reads_by_the_changes_never_by_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The change-cost rule at night size (dev, 2026-12-13: 372 withheld scopes). Flips if a copy's start beside 372
    withheld scopes among 400 reads anything that grows with the table: L3 is never read, the writer's record is read
    once a pass (``ScopeEpochs.snapshot``: its pending index and the scopes moved, never the table), and the change
    records read are the changes after the full (each at most twice: the walk, the take), the same whether each
    state's part holds 2 rows or 40."""
    counts = {}
    for rows in (2, 40):
        volume = tmp_path / f"rows{rows}"
        volume.mkdir()
        monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
        counts[rows] = await _night_start(volume, rows, withheld=372, scopes=400)
    assert counts[2] == counts[40], counts
    assert counts[2]["l3_statements"] == 0
    assert counts[2]["stamp_reads"] <= 2 * 2, "the writer's record read more than twice a pass"
    # each change after the full read once by the walk, and once more by the take that reads its file
    assert counts[2]["records_read"] <= 2 * 2, counts
