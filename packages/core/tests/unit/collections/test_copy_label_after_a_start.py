"""A copy started from the volume while a dead write leaves a scope withheld: what its label says of that scope, and
which rows of it the copy serves.

Why (reports' dev, 2026-12-13 16:10Z, ``diagnosis-lsf-spin-after-restart``): an LSF update died part way at 05:41Z and
left 36 states withheld. Both pods were then started from the volume. ``CopyFollower._label`` calls a scope only
withheld only when the epoch its previous label kept for it equals the committed one; a start from the volume records
no label, so nothing was kept and every such scope was labelled held, for good. The writer's drops then neither rescue
nor load a held scope, and the forecast loader spun on empty loads.

The world: one scoped table keyed ``(state, run_id, geo_id)``, every load a run replacing its ``{state, run_id}`` prefix
from its delta file, as reports' LSF loads do. VA and IL each commit run 1. Then a write touches IL, writes run 2 part
way and dies: its commit of the rows landed (L3 and the log hold them), the write's version never committed, and the
writer's record withholds IL (``ScopeEpochs``' "A write begun withheld"). L3 is never read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.scope_epochs import EpochSnapshot  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    current_full_manifest,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.shared_arrow import read_version  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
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
_TYPES = rail_arrow_types(_COLUMNS)
_SCHEMA = pa.schema(list(_TYPES.items()))
_NAMES = list(_SCHEMA.names)
_WRITER_SCHEMA = TableSchema(
    name=_TABLE, primary_key=_KEY, columns=list(_COLUMNS), l1_eviction=TEST_L1_TABLE, delta_files=True
)
_ROWS = 20
#: the votes of the dead write's rows: no committed write wrote them
_DEAD_VOTES = 999


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    yield tmp_path


def _run(state: str, run: int, votes: int) -> Any:
    """a run's rows of a state, each key once."""
    return pa.table(
        {
            "state": pa.array([state] * _ROWS, pa.string()),
            "run_id": pa.array([run] * _ROWS, pa.int64()),
            "geo_id": pa.array(range(_ROWS), pa.int64()),
            "votes": pa.array([votes] * _ROWS, pa.int64()),
        }
    ).cast(_SCHEMA)


class _Log:
    """the table's write generation and its change records."""

    def __init__(self) -> None:
        self.count = 1
        self.records: dict[str, EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count}"

    def load(self, state: str, run: int, delta_file: str) -> str:
        """a run's commit: its (state, run) prefix replaced from its delta file."""
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(
            table=_TABLE,
            token=token,
            whole_table=True,
            prefixes=[{"state": state, "run_id": str(run)}],
            delta_file=delta_file,
        )
        return token

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("the fold reads the generation, never advances it")

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(self.records.get(token) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record as ``ScopeEpochs.settled`` answers it with no write in progress: each scope's epoch, the
    scopes pending (a dead write's withhold), and of those the ones only withheld (``EpochSnapshot.withheld``)."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs = {"state:VA": 1, "state:IL": 1}
        self.withheld: frozenset[str] = frozenset()

    async def settled(self) -> Any:
        return SimpleNamespace(
            version=self.version, epochs=dict(self.epochs), pending=self.withheld, withheld=self.withheld
        )

    async def held(self) -> EpochSnapshot:
        """the record as ``ScopeEpochs.held`` reads it for a writer's fold at its start (``DeltaFolds.start``)."""
        return EpochSnapshot(
            version=self.version,
            writing=None,
            epochs=dict(self.epochs),
            previous={},
            pending=self.withheld,
            withheld=self.withheld,
        )

    def commit(self, state: str) -> None:
        self.version += 1
        self.epochs[f"state:{state}"] = self.version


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


def _saved(volume: Path, version: int, name: str, rows: Any) -> str:
    """a commit's delta file, named by its write's version as a writer names it (decision 53)."""
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    delta.arrow(rows, _NAMES)
    return write_delta_file(volume, delta, versioned_write_id(version, name))


class _World:
    """the copy, started from the volume once the night's full and log are in place."""

    def __init__(self, volume: Path, log: _Log, lock: _Scopes) -> None:
        self.l3 = _L3()
        self.lock = lock
        self.shared = SharedCopy([_FOLLOWED])
        registry = CollectionRegistry()
        registry.follow_generation(_TABLE)
        self.follower = CopyFollower(
            registry,
            [_FOLLOWED],
            self.shared.copy,
            self.l3,
            settled=lock.settled,
            generation=log.current,
            changes=log,
            page_size=50_000,
            stamp_table="scope_epochs",
            fulls=VolumeFulls(volume, [_FOLLOWED], poll_seconds=0.01),
            drift_workers=COPY_WORKERS,
            queries=self.shared.queries,
        )

    async def __aenter__(self) -> _World:
        self.follower.register()
        await self.shared.started()
        await self.follower.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        self.follower.stop()
        await self.shared.close()

    def votes(self, state: str) -> list[int]:
        """the votes of a state's rows, as the copy's current version serves them."""
        current = self.shared.store.current
        assert current is not None
        with read_version(self.shared.store.root, current.name) as mapped:
            rows = mapped.tables[_TABLE].to_pylist()
        return sorted(int(row["votes"]) for row in rows if row["state"] == state)


def _committed_night(volume: Path, log: _Log, lock: _Scopes) -> dict[str, str]:
    """VA's and IL's run 1, each a committed write: each commit's file, by its log token. Blocking: setup, on a thread."""
    told: dict[str, str] = {}
    for state, votes in (("VA", 10), ("IL", 20)):
        version = lock.version + 1
        file = _saved(volume, version, f"{state.lower()}1", _run(state, 1, votes))
        told[log.load(state, 1, file)] = file
        lock.commit(state)
    return told


async def test_a_copy_started_from_the_volume_labels_a_dead_writes_withheld_scope_only_withheld(_volume: Path) -> None:
    """Flips if a copy started from the volume, while a dead write leaves IL withheld, labels IL held by a write in
    progress (not in ``PartialStamp.withheld``) on its first pass or any later one: its writer's drops then neither
    rescue IL nor load it, and the forecast loader spins (reports' dev, 2026-12-13 16:10Z). The full holds IL as its
    last commit left it, and the dead write's rows are after the full, held back by the copy."""
    log, lock = _Log(), _Scopes()

    def night() -> None:
        _committed_night(_volume, log, lock)
        folded = log.count
        parts = [
            write_full_part(_volume, _TABLE, f"state:{state}", _run(state, 1, votes), f"inc:{folded}", key=_KEY)
            for state, votes in (("VA", 10), ("IL", 20))
        ]
        # published by a writer whose fold waits for a write's commit: the parts hold no dead write's rows
        publish_full_manifest(
            _volume,
            term=1,
            tables={_TABLE: FullTable(version=f"inc:{folded}", parts=tuple(parts), commit_gated=True)},
        )
        # the dead write: IL's run 2 landed part way after the full, its version never committed; IL withheld
        log.load("IL", 2, _saved(_volume, lock.version + 1, "il2", _run("IL", 2, _DEAD_VOTES)))
        lock.withheld = frozenset({"state:IL"})

    await asyncio.to_thread(night)
    async with _World(_volume, log, lock) as world:
        for attempt in range(3):
            await world.follower.catch_up()
            stamp = world.follower.stamp
            assert isinstance(stamp, PartialStamp) and stamp.held == frozenset({"state:IL"}), stamp
            assert stamp.withheld == frozenset({"state:IL"}), (
                f"pass {attempt + 1} after the start labelled IL held by a write in progress, not only withheld"
            )
            assert stamp.epoch("state:IL") == lock.epochs["state:IL"]
        assert await asyncio.to_thread(world.votes, "IL") == [20] * _ROWS, (
            "the dead write's rows of a withheld scope were applied"
        )
        assert world.l3.statements == 0


async def test_a_copy_started_from_the_volume_never_calls_a_scope_only_withheld_while_behind_its_last_commit(
    _volume: Path,
) -> None:
    """Flips if the first label after a start from the volume says IL is only withheld while the copy lacks IL's last
    committed write: the full's IL part is older than that commit, and the copy holds the commit's rows back with the
    dead write's because the writer's record withholds IL. The label's promise (``WriterDrops._prune``'s and
    ``ready``'s WHY: only withheld means the copy holds the scope at its last committed epoch) would be false, and a
    rescue would name drops from held units missing that commit's removals. What guards a fix that takes the full's
    part versions as the epochs the copy holds: a part's version is a log position, never a writer's epoch."""
    log, lock = _Log(), _Scopes()

    def night() -> None:
        _committed_night(_volume, log, lock)
        folded = log.count
        parts = [
            write_full_part(_volume, _TABLE, f"state:{state}", _run(state, 1, votes), f"inc:{folded}", key=_KEY)
            for state, votes in (("VA", 10), ("IL", 20))
        ]
        # published by a writer whose fold waits for a write's commit: the parts hold no dead write's rows
        publish_full_manifest(
            _volume,
            term=1,
            tables={_TABLE: FullTable(version=f"inc:{folded}", parts=tuple(parts), commit_gated=True)},
        )
        # IL's run 3 commits after the full (its part not folded past it), then a write dies part way through IL
        version = lock.version + 1
        log.load("IL", 3, _saved(_volume, version, "il3", _run("IL", 3, 30)))
        lock.commit("IL")
        log.load("IL", 2, _saved(_volume, lock.version + 1, "il2", _run("IL", 2, _DEAD_VOTES)))
        lock.withheld = frozenset({"state:IL"})

    await asyncio.to_thread(night)
    async with _World(_volume, log, lock) as world:
        for attempt in range(3):
            await world.follower.catch_up()
            stamp = world.follower.stamp
            assert isinstance(stamp, PartialStamp) and "state:IL" in stamp.held, stamp
            # today the copy holds IL's last commit back with the dead write's; a copy that applied it would hold IL at
            # its last committed epoch, and could say so
            if 30 not in await asyncio.to_thread(world.votes, "IL"):
                assert "state:IL" not in stamp.withheld, (
                    f"pass {attempt + 1} called IL only withheld while the copy lacks IL's last commit"
                )


async def test_a_copy_started_from_the_volume_serves_no_row_of_a_dead_write_the_fold_took(_volume: Path) -> None:
    """Flips if a copy started from the volume serves rows of a write that never committed, in a scope the writer's
    record withholds for it ("stale is fine, missing or partial is not", owner 2026-12-01). The writer tells its fold
    each landed commit's delta file as the commit lands, under the write's version, before that write commits or dies
    (reports ``storage._fold_committed``); a fold that did not ask whether the write committed folded the dead write's
    rows into IL's part, and the copy loaded that part whole while its label still said IL is held. The writer's fold
    is commit gated (``DeltaFolds``' "A share folds only once its write committed the state"): told each commit's moved
    scopes as it commits (``settled``), and nothing of the dead write, which never commits."""
    log, lock = _Log(), _Scopes()
    told: dict[str, str] = {}
    await asyncio.to_thread(
        publish_full_manifest, _volume, term=1, tables={_TABLE: FullTable(version=f"inc:{log.count}")}
    )

    def night() -> None:
        told.update(_committed_night(_volume, log, lock))
        # the dead write: its commit of IL's run 2 landed (told to the fold as it landed); the write never committed
        dead = lock.version + 1
        file = _saved(_volume, dead, "il2", _run("IL", 2, _DEAD_VOTES))
        told[log.load("IL", 2, file)] = file
        lock.withheld = frozenset({"state:IL"})

    workers = ProcessWorkers(workers=1, name="test dead write folds")
    try:
        folds = DeltaFolds(
            _volume,
            [FoldedTable.of(_WRITER_SCHEMA, scope=("state", "state:"))],
            retention="keep",
            workers=workers,
            commit_gated=True,
        )
        # the writer's start, as a real writer's: its fold started under its first write's version with its record of
        # the held scopes (``scopes=``), before any of the night's writes; the full is current, so L3 is never read
        await folds.start(_L3(), log, changes=log, version=lock.version + 1, scopes=lock)
        await asyncio.to_thread(night)
        for token, file in told.items():
            # each commit told as it landed, under its own write's version, that write still open
            version = int(file.rsplit("/", 1)[-1].split("-", 1)[0].removeprefix("v"))
            folds.committed({_TABLE: file}, {_TABLE: token}, version=version, in_flight_from=version)
            # then its write's commit, which moved its state (the dead write's never came)
            moved = {scope: epoch for scope, epoch in lock.epochs.items() if epoch == version}
            if moved:
                folds.settled(moved)
            await folds.wait()
        await folds.close()
    finally:
        await workers.close()
    manifest = current_full_manifest(_volume)
    assert manifest is not None and {part.scope for part in manifest.tables[_TABLE].parts} == {"state:VA", "state:IL"}

    async with _World(_volume, log, lock) as world:
        for _ in range(3):
            await world.follower.catch_up()
        stamp = world.follower.stamp
        assert isinstance(stamp, PartialStamp) and "state:IL" in stamp.held, "the case: IL is withheld"
        assert _DEAD_VOTES not in await asyncio.to_thread(world.votes, "IL"), (
            "the copy serves rows of a write that never committed: the fold took them into IL's part"
        )
