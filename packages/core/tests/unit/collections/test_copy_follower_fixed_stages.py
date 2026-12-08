"""a stage of finished loads' changes is fixed when staged (order B5 of design "the copy applies finished loads under a
write", 14-eng-ai-bot-agent-reports ``.prawduct/artifacts``, 2.4).

The registry, the follower, the delta files, the fulls and ``complete_copy`` are the real ones; the writer's stamp is a
fake that answers as ScopeEpochs does (each state's epoch, the rows holding a state pending, the writes in progress);
L3 is a DuckDB that counts every statement it answers. The contract this pins:

- a state past the pass's bound alone is staged from its finished files a slice a pass under the write, kept staged
  unapplied until whole, then applied, though a commit moved the stamp and the next write holds the state while the
  pass read (T3); the running load's rows never show;
- a load that fails after it began: its partial changes are never applied while it holds the state, the finished loads
  before it are; once a later load commits, every change applies in order, equal to L3 (T4);
- a table reset while a finished stage of it is kept: the stage and the changes held are forgotten, the table waits for
  a full past the reset, nothing of before the reset is applied (T6);
- a table of no scope whose stage the stamp moved under is forgotten alone; every other table's change applies (T9);
- a table of no scope is applied under a write up to its committed bound (``complete_copy.unscoped_bound``);
- none of it reads L3.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import BigInteger, Column as SaColumn, MetaData, String, Table
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from threetears.core.cache.duckdb import DuckDBBackend  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
from threetears.core.collections.complete_copy import Unsettled  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    RESET_REASON,
    ChangedRow,
    EpochChange,
    EpochWalk,
    walk_by_count,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.collections.invalidation_rows import invalidation_batches  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402
from threetears.core.testing.published_copy import PublishedCopy  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS as _WORKERS  # noqa: E402

_A, _B = "results", "tallies"
#: a table of no scope (one state: the whole table), on delta files
_P = "plain"
_KEY = ("state", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_NAMES = tuple(column.name for column in _COLUMNS)
_TYPES = rail_arrow_types(_COLUMNS)
_EVERY = list(_NAMES)
#: the keys a state holds in each table at the start
_KEYS_A_STATE = 4
#: the pass's bound in these tests (``PASS_STAGE_KEYS``): a state of 25 keys in each of two tables is past it alone
_BOUND = 40
_BIG = 25
_KEPT = "copy follower kept its stages for the next pass"

_OPENED: list[Callable[[], Any]] = []


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    yield
    while _OPENED:
        _OPENED.pop()()
    _WORKERS.jobs.clear()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the delta files and the fulls are saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _metadata(tables: Sequence[str]) -> MetaData:
    metadata = MetaData()
    for name in tables:
        Table(
            name,
            metadata,
            SaColumn("state", String(8), primary_key=True),
            SaColumn("geo_id", BigInteger, primary_key=True),
            SaColumn("votes", BigInteger),
            info={L1_EVICTION_INFO: TEST_L1_TABLE},
        )
    return metadata


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


class _L3:
    """L3 as a DuckDB of the tables answering ``fetch``; counts every statement that reads a table."""

    def __init__(self, tables: Sequence[str]) -> None:
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        for name in tables:
            self.db.execute(
                f"CREATE TABLE {name} (state VARCHAR, geo_id BIGINT, votes BIGINT, PRIMARY KEY (state, geo_id))"
            )
        self.statements = 0

    def put(self, table: str, state: str, geo_id: int, votes: int) -> None:
        self.db.execute(f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?)", [state, geo_id, votes])  # noqa: S608

    def held(self, table: str) -> dict[tuple[str, int], int]:
        found = self.db.execute(f"SELECT state, geo_id, votes FROM {table}").fetchall()  # noqa: S608
        return {(state, int(geo)): int(votes) for state, geo, votes in found}

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        rows = await asyncio.to_thread(run_bound, self.db.cursor(), sql, params, _dict_rows)
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return rows


class _Logs:
    """each table's write generation and change records, each naming its commit's delta file."""

    def __init__(self, tables: Sequence[str]) -> None:
        self.count: dict[str, int] = dict.fromkeys(tables, 0)
        self.records: dict[tuple[str, str], EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count[table]}"

    def commit(self, table: str, keys: Sequence[tuple[str, int]], delta_file: str | None = None) -> str:
        self.count[table] += 1
        token = f"inc:{self.count[table]}"
        self.records[(table, token)] = EpochChange(
            table=table, token=token, rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys], delta_file=delta_file
        )
        return token

    def reset(self, table: str) -> str:
        """an operator's reset of ``table``: its record in the log."""
        self.count[table] += 1
        token = f"inc:{self.count[table]}"
        self.records[(table, token)] = EpochChange(table=table, token=token, whole_table=True, reason=RESET_REASON)
        return token

    async def advance(self, table_name: str) -> str:
        self.count[table_name] += 1
        return f"inc:{self.count[table_name]}"

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get((table_name, token))

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Stamp:
    """the writer's record as ScopeEpochs answers it: each state's epoch, and while a write is in progress the rows
    holding states pending and the writes in progress. One counter for versions and epochs."""

    def __init__(self, states: Sequence[str]) -> None:
        self.version = 1
        self.epochs: dict[str, int] = dict.fromkeys(states, 1)
        self.holders: dict[str, int] = {}
        self.writes: dict[str | None, int] = {}
        self.reads = 0
        self.on_read: Callable[[], Any] | None = None

    async def settled(self) -> Any:
        self.reads += 1
        if self.on_read is not None:
            hook, self.on_read = self.on_read, None
            await hook()
        if not self.holders:
            return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())
        return Unsettled(
            "a load",
            epochs=dict(self.epochs),
            pending=frozenset(self.holders),
            version=self.version,
            holders=dict(self.holders),
            lane_epochs={},
            writes=dict(self.writes),
            laned=False,
        )

    def begin(self, states: Sequence[str]) -> int:
        """a write begins on ``states``: its version, the next the counter gives."""
        version = self.version + 1
        self.writes = {None: version}
        self.holders = dict.fromkeys(states, version)
        return version

    def commit(self) -> int:
        """the write in progress commits every state it holds at its own version."""
        [version] = self.writes.values()
        self.version = version
        for state in self.holders:
            self.epochs[state] = version
        self.holders, self.writes = {}, {}
        return version

    def committed(self, states: Sequence[str]) -> int:
        """a write begun and committed at once: its version."""
        self.begin(states)
        return self.commit()

    def failed(self, states: Sequence[str], *, withheld: bool) -> None:
        """the write in progress failed: begun withheld, its abandon withholds its states (each row holds the version
        negated, no write in progress); not begun withheld, its abandon commits it."""
        if not withheld:
            self.commit()
            return
        [version] = self.writes.values()
        self.holders = {state: -version for state in states}
        self.writes = {}


class _World:
    def __init__(
        self,
        volume: Path,
        states: Sequence[str],
        *,
        plain: bool = False,
        fulls: bool = False,
        registry: CollectionRegistry | None = None,
    ) -> None:
        self.volume = volume
        self.tables = (_A, _B, _P) if plain else (_A, _B)
        self.l3, self.logs = _L3(self.tables), _Logs(self.tables)
        self.stamp = _Stamp([f"state:{state}" for state in states])
        self.backend = DuckDBBackend()
        _OPENED.append(self.backend.reset)
        self.backend.initialize(_metadata(self.tables))
        self.registry = CollectionRegistry() if registry is None else registry
        for name in self.tables:
            self.registry.follow_generation(name)
        followed = [
            FollowedTable(
                name=name,
                key=_KEY,
                columns=_COLUMNS,
                scope=None if name == _P else ("state", "state:"),
                delta_files=True,
            )
            for name in self.tables
        ]
        published = PublishedCopy(self.backend)
        self.follower = CopyFollower(
            self.registry,
            followed,
            published,
            self.l3,
            settled=self.stamp.settled,
            generation=self.logs.current,
            changes=self.logs,
            stamp_table="scope_epochs",
            fulls=VolumeFulls(volume, followed, poll_seconds=0.01) if fulls else None,
            drift_workers=_WORKERS,
            queries=published.queries,
        )
        self.follower.register()
        self.fulls = fulls
        self.states = tuple(states)

    async def started(self) -> dict[str, dict[tuple[str, int], int]]:
        """every state's keys in every table, the copy started from them (warmed from L3, or from the writer's
        full); L3's statement count zeroed after."""
        held: dict[str, dict[tuple[str, int], int]] = {}
        for name in self.tables:
            held[name] = {}
            for state in self.states:
                for geo in range(_KEYS_A_STATE):
                    self.l3.put(name, state, geo, geo)
                    held[name][(state, geo)] = geo
            self.logs.commit(name, list(held[name]))
        if self.fulls:
            publish_full_manifest(
                self.volume,
                term=1,
                tables={name: self._full(name, held[name], f"inc:{self.logs.count[name]}") for name in self.tables},
            )
            await self.follower.start()
        else:
            await self.follower.warm()
        assert await self.follower.catch_up()
        assert self.copy() == held
        self.l3.statements = 0
        return held

    def _full(self, table: str, rows: dict[tuple[str, int], int], version: str) -> FullTable:
        parts = []
        for state in sorted({state for state, _ in rows}):
            mine = sorted((key, votes) for key, votes in rows.items() if key[0] == state)
            part = pa.table(
                {
                    "state": pa.array([key[0] for key, _ in mine], pa.string()),
                    "geo_id": pa.array([key[1] for key, _ in mine], pa.int64()),
                    "votes": pa.array([votes for _, votes in mine], pa.int64()),
                }
            )
            parts.append(write_full_part(self.volume, table, f"state:{state}", part, version))
        return FullTable(version=version, parts=tuple(parts))

    def copy(self) -> dict[str, dict[tuple[str, int], int]]:
        with self.backend.read_snapshot() as cursor:
            return {
                name: {
                    (state, int(geo)): int(votes)
                    for state, geo, votes in cursor.execute(f"SELECT state, geo_id, votes FROM {name}").fetchall()  # noqa: S608
                }
                for name in self.tables
            }

    def write(
        self, table: str, version: int, label: str, rows: Sequence[tuple[str, int, int]], *, from_l3: bool = False
    ) -> str:
        """a write's change of ``table``: its file saved (or as the writer rewrites one from L3), its rows in L3 at once
        (committed part way, as a load's pages are), its record in the log."""
        delta = TableDelta(name=table, types=_TYPES, key=_KEY, from_l3=from_l3)
        delta.rows([{"state": s, "geo_id": g, "votes": v} for s, g, v in rows], _EVERY)
        file = write_delta_file(self.volume, delta, versioned_write_id(version, label))
        for state, geo, votes in rows:
            self.l3.put(table, state, geo, votes)
        self.logs.commit(table, [(s, g) for s, g, _ in rows], delta_file=file)
        return file

    def staged_tables(self) -> set[str]:
        """the tables a stage is kept of beside the copy (the backend's own list of its stages, by name)."""
        return {name for name in self.tables for stage in self.backend.staged_stages() if f"__{name}__" in stage}


def _of(copy: dict[str, dict[tuple[str, int], int]], table: str, state: str) -> dict[int, int]:
    return {geo: votes for (s, geo), votes in copy[table].items() if s == state}


def _big(state: str, base: int) -> list[tuple[str, int, int]]:
    """a load's rows of ``state`` in one table: past the bound with the other table's (``_BIG`` each)."""
    return [(state, 100 + geo, base + geo) for geo in range(_BIG)]


def _kept_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.getMessage().startswith(_KEPT)]


# --- T3: a commit while the pass reads ------------------------------------------------------------------------------


async def test_a_commit_while_a_pass_reads_keeps_the_finished_stage_and_applies_it(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """T3. Flips if a state past the bound alone waits for its write's commit (order B4's rule), if a slice of it is
    applied before the state is whole, if a finished stage is put back or kept unapplied because the stamp moved or the
    next write holds the state while the pass read ("kept its stages"), or if the running load's rows ever show: Z's
    finished load (25 keys in each table, the bound 40) is staged a slice under the write and kept, nothing applied;
    the next pass stages the rest while the write commits and the next one begins, and applies it whole. The pass
    after applies the load that just committed. No L3 statement."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", _BOUND)
    caplog.set_level(logging.INFO, logger=copy_follower.__name__)
    world = _World(_volume, ("Z",))
    start = await world.started()
    finished = world.stamp.committed(["state:Z"])
    for name in (_A, _B):
        world.write(name, finished, f"done-{name}", _big("Z", 1000))
    running = world.stamp.begin(["state:Z"])
    world.write(_A, running, "running-a", [("Z", 0, 777)])
    await world.follower.catch_up()
    copy = world.copy()
    assert copy == start, "a slice of a state past the bound was applied before the state was whole"
    assert {_A, _B} & world.staged_tables(), "no slice of the finished load was staged under the write"

    async def committed_and_next_began() -> None:
        world.stamp.commit()
        world.stamp.begin(["state:Z"])

    reads = world.stamp.reads

    async def first_read() -> None:
        # the pass's first read sees the write still running; its second, the commit and the next write
        world.stamp.on_read = committed_and_next_began

    world.stamp.on_read = first_read
    caplog.clear()
    await world.follower.catch_up()
    assert world.stamp.reads == reads + 2
    copy = world.copy()
    for name in (_A, _B):
        assert {geo: votes for geo, votes in _of(copy, name, "Z").items() if geo >= 100} == {
            100 + geo: 1000 + geo for geo in range(_BIG)
        }, f"the finished load was not applied whole in {name} under the write"
    assert copy[_A][("Z", 0)] == 0, "a row of the running load showed"
    assert not _kept_lines(caplog), "a finished stage was kept for the next pass because the stamp moved"
    for _ in range(2):
        await world.follower.catch_up()
    assert world.copy()[_A][("Z", 0)] == 777, "the load that committed meanwhile was not applied under the next"
    assert world.l3.statements == 0


# --- T4: a load that fails after it began ---------------------------------------------------------------------------


@pytest.mark.parametrize("withheld", [True, False], ids=["begun_withheld", "abandon_commits"])
async def test_a_load_that_fails_after_it_began_holds_back_only_its_own_changes(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, withheld: bool
) -> None:
    """T4. Flips if a failed load's partial change is applied while its abandon withholds the state, if the finished
    load before it (past the bound alone) is held back by it, or if, once a later load commits, the copy is not equal to
    L3: Z's finished load (25 keys in each table) applies under the failed load's hold, the failed load's one row
    written in table A does not; a load that commits after it brings every change in order. Abandoned without the
    hold (its abandon commits it), its change applies as any commit's. No L3 statement."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", _BOUND)
    world = _World(_volume, ("Z",))
    await world.started()
    finished = world.stamp.committed(["state:Z"])
    for name in (_A, _B):
        world.write(name, finished, f"done-{name}", _big("Z", 1000))
    partial = world.stamp.begin(["state:Z"])
    world.write(_A, partial, "partial-a", [("Z", 0, 555)])
    world.stamp.failed(["state:Z"], withheld=withheld)
    for _ in range(3):
        await world.follower.catch_up()
        copy = world.copy()
        if withheld:
            assert copy[_A][("Z", 0)] == 0, "a failed load's partial change applied while its state was withheld"
    copy = world.copy()
    for name in (_A, _B):
        assert copy[name][("Z", 100 + _BIG - 1)] == 1000 + _BIG - 1, f"the finished load did not apply in {name}"
    assert copy[_A][("Z", 0)] == (0 if withheld else 555)
    later = world.stamp.committed(["state:Z"])
    world.write(_B, later, "later-b", [("Z", 1, 666)])
    for _ in range(2):
        await world.follower.catch_up()
    copy = world.copy()
    for name in (_A, _B):
        assert copy[name] == world.l3.held(name), f"{name} is not L3 once a later load committed"
    assert world.l3.statements == 0


# --- T6: a reset while a finished stage is kept ---------------------------------------------------------------------


async def test_a_reset_forgets_a_kept_finished_stage_and_waits_for_the_full(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T6. Flips if no finished stage is kept under the write to begin with (order B4's rule: a state past the bound
    alone waits for the commit), or if a reset heard while one is kept leaves it, or the changes held of the table, to
    be applied: Z's finished load is staged a slice under the write and kept; table A is reset; the next pass forgets
    A's stage and its changes, A waits for a full past the reset, and nothing of Z's load before the reset is applied
    in either table (one state, one load, in both). No L3 statement."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", _BOUND)
    world = _World(_volume, ("Z",), fulls=True)
    start = await world.started()
    finished = world.stamp.committed(["state:Z"])
    for name in (_A, _B):
        world.write(name, finished, f"done-{name}", _big("Z", 1000))
    world.stamp.begin(["state:Z"])
    await world.follower.catch_up()
    assert _A in world.staged_tables(), "no finished stage was kept under the write"
    assert world.copy() == start
    world.logs.reset(_A)
    for _ in range(2):
        await world.follower.catch_up()
    assert _A in world.follower.status().waiting_for_full, "the reset table does not wait for its full"
    assert _A not in world.staged_tables(), "the reset table's stage from before the reset was kept"
    copy = world.copy()
    assert copy[_A] == start[_A], "a change of the reset table from before the reset was applied"
    assert _of(copy, _B, "Z") == _of(start, _B, "Z"), "the state showed in one table at a load, before it in the other"
    assert world.l3.statements == 0


# --- T9: a table of no scope whose stage the stamp moved under ------------------------------------------------------


async def test_a_table_of_no_scope_moved_under_forgets_its_own_stage_and_the_pass_applies_the_rest(
    _volume: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """T9. Flips if a stage of a table of no scope that the stamp moved under keeps the whole pass from applying
    ("kept its stages for the next pass", today's rule): at a settled stamp the pass reads R's and S's changes and the
    plain table's; a write holding S begins before its second read. R applies; S and the plain table wait, the plain
    table's stage forgotten alone; once the write commits, every change applies. No L3 statement."""
    caplog.set_level(logging.INFO, logger=copy_follower.__name__)
    world = _World(_volume, ("R", "S"), plain=True)
    await world.started()
    version = world.stamp.committed(["state:R", "state:S"])
    world.write(_A, version, "r-a", [("R", 0, 31)])
    world.write(_A, version, "s-a", [("S", 0, 32)])
    world.write(_P, version, "p", [("R", 1, 33)])

    async def second_read() -> None:
        world.stamp.begin(["state:S"])

    async def first_read() -> None:
        world.stamp.on_read = second_read

    world.stamp.on_read = first_read
    caplog.clear()
    await world.follower.catch_up()
    copy = world.copy()
    assert copy[_A][("R", 0)] == 31, "the pass applied nothing: one table's stage held every other table back"
    assert copy[_A][("S", 0)] == 0, "a state a write took while the pass read was applied"
    assert copy[_P][("R", 1)] == 1, "a table of no scope was applied though the write began while it was read"
    assert not _kept_lines(caplog)
    world.stamp.commit()
    await world.follower.catch_up()
    copy = world.copy()
    assert copy[_A][("S", 0)] == 32 and copy[_P][("R", 1)] == 33
    assert world.l3.statements == 0


# --- a table of no scope under a write: its committed bound ----------------------------------------------------------


async def test_a_table_of_no_scope_applies_its_finished_changes_under_a_write(_volume: Path) -> None:
    """Flips if a table of no scope applies nothing while a write is in progress (today's rule: it waits for the
    commit), or applies the running load's change: its change committed before the write began applies under it; the
    running load's change in it waits for the commit. No L3 statement."""
    world = _World(_volume, ("S",), plain=True)
    await world.started()
    finished = world.stamp.committed(["state:S"])
    world.write(_P, finished, "p-done", [("S", 1, 41)])
    running = world.stamp.begin(["state:S"])
    world.write(_P, running, "p-running", [("S", 2, 42)])
    for _ in range(2):
        await world.follower.catch_up()
    copy = world.copy()
    assert copy[_P][("S", 1)] == 41, "a finished change of a table of no scope did not apply under the write"
    assert copy[_P][("S", 2)] == 2, "the running load's change of a table of no scope applied"
    world.stamp.commit()
    await world.follower.catch_up()
    assert world.copy()[_P][("S", 2)] == 42
    assert world.l3.statements == 0


async def test_a_rewritten_file_of_a_table_of_no_scope_waits_for_the_commit(_volume: Path) -> None:
    """Guard (passes on the code before order B5 too, where a table of no scope applies nothing under a write): flips
    if a file of a table of no scope that the writer rewrote from L3 (origin ``l3``: its rows may be the running
    write's) is applied under a write, or lets a later change of the table go ahead of it. Both wait for the commit.
    No L3 statement."""
    world = _World(_volume, ("S",), plain=True)
    await world.started()
    finished = world.stamp.committed(["state:S"])
    world.write(_P, finished, "p-rewritten", [("S", 1, 51)], from_l3=True)
    later = world.stamp.committed(["state:S"])
    world.write(_P, later, "p-later", [("S", 2, 52)])
    world.stamp.begin(["state:S"])
    for _ in range(2):
        await world.follower.catch_up()
    copy = world.copy()
    assert copy[_P][("S", 1)] == 1, "a file rewritten from L3 was applied to a table of no scope under a write"
    assert copy[_P][("S", 2)] == 2, "a later change went ahead of one left in its file"
    world.stamp.commit()
    await world.follower.catch_up()
    copy = world.copy()
    assert copy[_P][("S", 1)] == 51 and copy[_P][("S", 2)] == 52
    assert world.l3.statements == 0


# --- keys heard as keys of a state no write holds -------------------------------------------------------------------


async def test_keys_heard_of_a_state_no_write_holds_do_not_keep_a_held_states_finished_load_out(_volume: Path) -> None:
    """Flips if any key heard as a key, of any state, keeps every held state's finished loads out (order B4's rule:
    such keys may name any state; a backlog of states no write holds then held every finished load back while it
    lasted): R's key is heard with no epoch (a peer's broadcast naming no generation: read from L3, today's rule) while
    a write holds S; S's finished load applies under the write in that same pass. The keys are judged by the states they
    name, in the worker past a few keys. L3 is read exactly as when no write is in progress: R's key alone."""
    counts: dict[str, int] = {}
    for kind in ("under_write", "settled"):
        bus = FakeNatsClient()
        registry = CollectionRegistry()
        world = _World(_volume, ("S", "R"), registry=registry)
        await world.started()
        await registry.start_invalidation_listener(bus)
        try:
            finished = world.stamp.committed(["state:S"])
            world.write(_A, finished, f"s-{kind}", [("S", 0, 71)])
            if kind == "under_write":
                world.stamp.begin(["state:S"])
            world.l3.put(_A, "R", 1, 72)
            await CollectionRegistry().publish_invalidations(
                bus, _A, invalidation_batches([("R", "1")]), generation=None, bump_rows=1
            )
            await asyncio.sleep(0.05)
            # one pass: R's key is heard when it plans, and applies in it
            await world.follower.catch_up()
            copy = world.copy()
            assert copy[_A][("S", 0)] == 71, f"{kind}: S's finished load did not apply in the pass R's key was heard"
            assert copy[_A][("R", 1)] == 72, f"{kind}: R's key was not applied"
            counts[kind] = world.l3.statements
        finally:
            await registry.stop_invalidation_listener()
    assert counts["under_write"] == counts["settled"], f"the finished take read L3 more: {counts}"


# --- a key of a held state heard while the pass takes its finished changes ------------------------------------------


async def test_a_key_heard_while_a_pass_takes_a_states_finished_changes_leaves_them_to_apply(_volume: Path) -> None:
    """Flips if a key of a held state heard while the pass takes the state's finished changes sends those changes
    back behind the write (order B4's fallback: parked, stale for the rest of the write), or if that key, whose row
    only L3 holds, is applied or read under the write: S's finished change applies in the pass; S's key heard meanwhile
    (no epoch: its row is L3's, where the running write's rows are part way) waits for the commit, then applies."""
    bus = FakeNatsClient()
    registry = CollectionRegistry()
    world = _World(_volume, ("S",), registry=registry)
    await world.started()
    await registry.start_invalidation_listener(bus)
    try:
        finished = world.stamp.committed(["state:S"])
        world.write(_A, finished, "s-done", [("S", 0, 81)])
        world.stamp.begin(["state:S"])
        world.l3.put(_A, "S", 1, 82)

        async def heard_meanwhile() -> None:
            # told while the pass reads its stamp; drained once it has planned its take of S's finished changes
            await CollectionRegistry().publish_invalidations(
                bus, _A, invalidation_batches([("S", "1")]), generation=None, bump_rows=1
            )
            await asyncio.sleep(0.05)

        world.stamp.on_read = heard_meanwhile
        await world.follower.catch_up()
        copy = world.copy()
        assert copy[_A][("S", 0)] == 81, "S's finished change went back behind the write"
        assert copy[_A][("S", 1)] == 1, "a key of a held state whose row is L3's applied under the write"
        assert world.l3.statements == 0, "a key of a held state was read from L3 under the write"
        world.stamp.commit()
        await world.follower.catch_up()
        assert world.copy()[_A][("S", 1)] == 82
    finally:
        await registry.stop_invalidation_listener()
