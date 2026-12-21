"""a copy applies a state's finished loads while a later load writes it (order B4 of design "the copy applies finished
loads under a write", 14-eng-ai-bot-agent-reports ``.prawduct/artifacts``).

The registry, the follower, the delta files and ``complete_copy.committed_bounds`` are the real ones; the writer's
stamp is a fake that answers as ScopeEpochs does (each state's epoch, the rows holding a state pending, each lane's own
commit epochs, the writes in progress); L3 is a DuckDB of two tables that counts every statement it answers. The
contract this pins:

- under back-to-back loads, every finished load of a state applies within a few passes while the next load writes it,
  never a row of the running load (T1, scaled down: the real size is reports' change-cost test and the speed bar);
- one state's finished changes go in across both tables at once, oldest first; a change of it that is not finished
  (no version known) holds every later change of it, in either table, and the state stays as it was in both;
- a file rewritten from L3 (origin ``l3``) or of an older writer (no origin) is never applied to a state a write holds
  (T5); other states go on;
- a commit that withheld one state of a multi-state file: its other states apply under the next write, the withheld
  one stays (T10);
- a state one lane writes while another lane committed it is judged by the writing lane's own commit epoch;
- a change heard after the pass's stamp was read waits for a later pass;
- a pass takes at most ``PASS_STAGE_KEYS`` keys of finished loads, whole states; a state past it alone waits for the
  commit;
- none of it reads L3, and the log is read exactly as often as when the same changes apply at a settled stamp.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import BigInteger, Column as SaColumn, MetaData, String, Table
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

import pyarrow.ipc as pa_ipc  # noqa: E402
from threetears.core.cache.duckdb import DuckDBBackend  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
from threetears.core.collections.complete_copy import Unsettled  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_volume_file,
    versioned_write_id,
    write_delta_file,
    write_volume_file,
)
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.invalidation_rows import invalidation_batches  # noqa: E402
from threetears.core.collections.moved_rows import CopyAt  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.collections.scope_standing import scope_standings  # noqa: E402
from threetears.core.collections.writer_drops import WriterCopy  # noqa: E402
from threetears.core.ddl.row_epoch import LANE_MARK_SEPARATOR, LANE_PREFIX  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402
from threetears.core.testing.published_copy import PublishedCopy  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS as _WORKERS  # noqa: E402

_A, _B = "results", "tallies"
_TABLES = (_A, _B)
_KEY = ("state", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_NAMES = tuple(column.name for column in _COLUMNS)
_TYPES = rail_arrow_types(_COLUMNS)
_EVERY = list(_NAMES)
#: the keys a state holds in each table at the warm
_KEYS_A_STATE = 6

_OPENED: list[Callable[[], Any]] = []


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    yield
    while _OPENED:
        _OPENED.pop()()
    _WORKERS.jobs.clear()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the delta files are saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _metadata() -> MetaData:
    metadata = MetaData()
    for name in _TABLES:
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


def _rows_table(rows: Sequence[tuple[str, int, int]]) -> Any:
    """(state, geo_id, votes) rows as an Arrow table of the tables' columns."""
    states, geos, votes = (list(column) for column in zip(*rows, strict=True)) if rows else ([], [], [])
    return pa.table(
        {
            "state": pa.array(states, pa.string()),
            "geo_id": pa.array(geos, pa.int64()),
            "votes": pa.array(votes, pa.int64()),
        }
    )


class _L3:
    """L3 as a DuckDB of both tables answering ``fetch``; counts every statement that reads a table."""

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        for name in _TABLES:
            self.db.execute(
                f"CREATE TABLE {name} (state VARCHAR, geo_id BIGINT, votes BIGINT, PRIMARY KEY (state, geo_id))"
            )
        self.statements = 0

    async def put(self, table: str, rows: Sequence[tuple[str, int, int]]) -> None:
        """``rows`` (state, geo_id, votes) inserted or replaced in ``table``: one statement, off the loop. A statement a
        row on the loop held it 0.227 s of a 0.257 s turn on the pool (CI 2026-12-08, the bound test's 140 rows)."""
        await asyncio.to_thread(self._put, table, rows)

    async def delete(self, table: str, keys: Sequence[tuple[str, int]]) -> None:
        """``keys`` (state, geo_id) deleted from ``table``: one statement, off the loop."""
        await asyncio.to_thread(self._delete, table, keys)

    def _put(self, table: str, rows: Sequence[tuple[str, int, int]]) -> None:
        cursor = self.db.cursor()
        try:
            cursor.register("incoming", _rows_table(rows))
            cursor.execute(f"INSERT OR REPLACE INTO {table} SELECT state, geo_id, votes FROM incoming")  # noqa: S608
        finally:
            cursor.close()

    def _delete(self, table: str, keys: Sequence[tuple[str, int]]) -> None:
        cursor = self.db.cursor()
        try:
            cursor.register("gone", _rows_table([(state, geo, 0) for state, geo in keys]))
            cursor.execute(
                f"DELETE FROM {table} USING gone WHERE {table}.state = gone.state AND {table}.geo_id = gone.geo_id"  # noqa: S608
            )
        finally:
            cursor.close()

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        rows = await asyncio.to_thread(run_bound, self.db.cursor(), sql, params, _dict_rows)
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return rows


class _Logs:
    """each table's write generation and change records, each naming its commit's delta file; counts the reads."""

    def __init__(self) -> None:
        self.count: dict[str, int] = dict.fromkeys(_TABLES, 0)
        self.records: dict[tuple[str, str], EpochChange] = {}
        self.change_reads = 0
        self.walks = 0

    async def current(self, table: str) -> str:
        return f"inc:{self.count[table]}"

    def commit(self, table: str, keys: Sequence[tuple[str, int]], delta_file: str | None = None) -> str:
        self.count[table] += 1
        token = f"inc:{self.count[table]}"
        self.records[(table, token)] = EpochChange(
            table=table, token=token, rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys], delta_file=delta_file
        )
        return token

    async def advance(self, table_name: str) -> str:
        self.count[table_name] += 1
        return f"inc:{self.count[table_name]}"

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        self.change_reads += 1
        return self.records.get((table_name, token))

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks += 1
        return await walk_by_count(self, table_name, after, upto)


class _Stamp:
    """the writer's record as ScopeEpochs answers it: each state's epoch, and while a write is in progress the rows
    holding states pending, each lane's own commit epochs and the writes in progress (what ``committed_bounds`` reads).
    One counter for versions and epochs, as ScopeEpochs keeps. With no write in progress, ``withheld`` names the states
    a dead write left only withheld: pending at a settled stamp, each at its committed epoch (``EpochSnapshot.withheld``)."""

    def __init__(self, states: Sequence[str]) -> None:
        self.version = 1
        self.epochs: dict[str, int] = dict.fromkeys(states, 1)
        self.holders: dict[str, int] = {}
        self.lane_epochs: dict[str, int] = {}
        self.writes: dict[str | None, int] = {}
        #: the states a dead write left only withheld, answered while no write is in progress
        self.withheld: frozenset[str] = frozenset()
        self.laned = False
        self.reads = 0
        self.on_read: Callable[[], Any] | None = None

    async def settled(self) -> Any:
        self.reads += 1
        if self.on_read is not None:
            hook, self.on_read = self.on_read, None
            await hook()
        if not self.holders:
            return SimpleNamespace(
                version=self.version, epochs=dict(self.epochs), pending=self.withheld, withheld=self.withheld
            )
        pending = frozenset(key.rpartition(LANE_MARK_SEPARATOR)[2] for key in self.holders)
        return Unsettled(
            "a load",
            epochs=dict(self.epochs),
            pending=pending,
            version=self.version,
            holders=dict(self.holders),
            lane_epochs=dict(self.lane_epochs),
            writes=dict(self.writes),
            laned=self.laned,
        )

    def begin(self, states: Sequence[str]) -> int:
        """a default-lane write begins on ``states``: its version, the next the counter gives."""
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
        """a write begun and committed at once (no write in progress after it): its version."""
        self.begin(states)
        return self.commit()


_World = tuple[_L3, _Logs, _Stamp, DuckDBBackend, CopyFollower]


def _world(states: Sequence[str], registry: CollectionRegistry | None = None) -> _World:
    l3, logs, stamp = _L3(), _Logs(), _Stamp([f"state:{state}" for state in states])
    backend = DuckDBBackend()
    _OPENED.append(backend.reset)
    backend.initialize(_metadata())
    registry = CollectionRegistry() if registry is None else registry
    for name in _TABLES:
        registry.follow_generation(name)
    published = PublishedCopy(backend)
    follower = CopyFollower(
        registry,
        [
            FollowedTable(name=name, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)
            for name in _TABLES
        ],
        published,
        l3,
        settled=stamp.settled,
        generation=logs.current,
        changes=logs,
        stamp_table="scope_epochs",
        drift_workers=_WORKERS,
        queries=published.queries,
    )
    follower.register()
    return l3, logs, stamp, backend, follower


async def _warmed(world: _World, states: Sequence[str]) -> dict[str, dict[tuple[str, int], int]]:
    """every state's keys in both tables, the copy warmed from L3: what each table holds, by key."""
    l3, logs, _stamp, backend, follower = world
    held: dict[str, dict[tuple[str, int], int]] = {}
    for name in _TABLES:
        rows = [(state, geo, geo) for state in states for geo in range(_KEYS_A_STATE)]
        await l3.put(name, rows)
        held[name] = {(state, geo): votes for state, geo, votes in rows}
        logs.commit(name, list(held[name]))
    await follower.warm()
    assert await follower.catch_up()
    assert _copy(backend) == held
    l3.statements = 0
    return held


def _copy(backend: DuckDBBackend) -> dict[str, dict[tuple[str, int], int]]:
    with backend.read_snapshot() as cursor:
        return {
            name: {
                (state, int(geo)): int(votes)
                for state, geo, votes in cursor.execute(f"SELECT state, geo_id, votes FROM {name}").fetchall()  # noqa: S608
            }
            for name in _TABLES
        }


def _file(
    volume: Path,
    table: str,
    write: str,
    rows: Sequence[tuple[str, int, int]],
    deletes: Sequence[tuple[str, int]] = (),
    *,
    from_l3: bool = False,
) -> str:
    """a delta file of ``table`` as a write saves it (or as the writer rewrites one from L3)."""
    delta = TableDelta(name=table, types=_TYPES, key=_KEY, from_l3=from_l3)
    delta.rows([{"state": s, "geo_id": g, "votes": v} for s, g, v in rows], _EVERY)
    if deletes:
        delta.deletes([list(key) for key in deletes])
    return write_delta_file(volume, delta, write)


def _older_writers(volume: Path, name: str) -> None:
    """``name`` as an older writer saved it: no origin key in its metadata (written before order B2)."""
    path = volume / name
    table = read_volume_file(path)
    metadata = {k: v for k, v in (table.schema.metadata or {}).items() if k != b"threetears.delta.origin"}
    # a new name renamed over ``name``, as every production writer saves: ``table`` is mapped over ``name``'s pages,
    # so opening ``name`` itself with "wb" would cut them while they are read (a bus error on Linux, CI 2026-12-08)
    written = path.with_name(f".{path.name}.older.partial")
    with written.open("wb") as sink:
        write_volume_file(sink, table.replace_schema_metadata(metadata))
    os.replace(written, path)


async def _write(
    world: _World,
    volume: Path,
    table: str,
    version: int | None,
    label: str,
    rows: Sequence[tuple[str, int, int]],
    deletes: Sequence[tuple[str, int]] = (),
    *,
    from_l3: bool = False,
) -> str:
    """a write's change of ``table``: its file saved, its rows in L3 at once (committed part way, as a load's pages
    are), its record in the log. ``version`` None names the file the older way, with no version. The file and the
    rows are written off the loop (the event-loop stall guard); the log's record is the loop's."""
    l3, logs, *_ = world
    write = versioned_write_id(version, label) if version is not None else label
    file = await asyncio.to_thread(_file, volume, table, write, rows, deletes, from_l3=from_l3)
    await l3.put(table, rows)
    if deletes:
        await l3.delete(table, deletes)
    logs.commit(table, [(s, g) for s, g, _ in rows] + list(deletes), delta_file=file)
    return file


def _states_of(copy: Mapping[str, Mapping[tuple[str, int], int]], table: str, state: str) -> dict[int, int]:
    return {geo: votes for (s, geo), votes in copy[table].items() if s == state}


# --- T1: back-to-back loads -----------------------------------------------------------------------------------------


_T1_STATES = ("S0", "S1", "S2", "S3", "S4")
_T1_LOADS = 10


def _load_rows(load: int, state: str) -> list[tuple[str, int, int]]:
    """load ``load``'s rows of ``state``: every key a new value, and one new key."""
    return [(state, geo, 1000 * load + geo) for geo in range(_KEYS_A_STATE)] + [(state, 100 + load, load)]


async def test_back_to_back_loads_apply_each_finished_load_under_the_next_and_never_a_running_one(
    _volume: Path,
) -> None:
    """T1, the diagnosis test (scaled: 10 loads of 5 states and two tables, each load's commit followed at once by the
    next load holding every state). Flips if a pass under a write applies nothing of the states it holds (run 16: the
    copy fell further behind every load), or if any row of the running load is ever visible, or a state shows one
    table at a load and the other before it: within 3 passes of each commit the copy equals that commit's rows in both
    tables, though the next load already holds every state and its rows are in L3; at every pass each state is at one
    finished load in both tables. One key is deleted by each load: the delete applies with its file. No L3 statement."""
    world = _world(_T1_STATES)
    l3, logs, stamp, backend, follower = world
    expected = await _warmed(world, _T1_STATES)
    scopes = [f"state:{state}" for state in _T1_STATES]
    version = stamp.begin(scopes)

    def at_one_load(copy: Mapping[str, Mapping[tuple[str, int], int]], upto: int) -> None:
        # each state's key 0 says which load it holds, in each table: the same in both, never past ``upto``
        for state in _T1_STATES:
            loads = {copy[name].get((state, 0), 0) // 1000 for name in _TABLES}
            assert len(loads) == 1, f"{state} shows two loads across its tables: {loads}"
            assert loads.pop() <= upto, f"{state} shows a row of a load still running"

    for load in range(1, _T1_LOADS + 1):
        for name in _TABLES:
            rows = [row for state in _T1_STATES for row in _load_rows(load, state)]
            deletes = [(state, 100 + load - 1) for state in _T1_STATES] if load > 1 else []
            await _write(world, _volume, name, version, f"t1-{load}-{name}", rows, deletes)
        # the load writes: its rows are in L3 and its records heard, and nothing of it is visible
        await follower.catch_up()
        at_one_load(_copy(backend), load - 1)
        assert stamp.commit() == version
        for name in _TABLES:
            for state in _T1_STATES:
                for _, geo, votes in _load_rows(load, state):
                    expected[name][(state, geo)] = votes
                if load > 1:
                    expected[name].pop((state, 100 + load - 1), None)
        # the next load holds every state at once
        version = stamp.begin(scopes)
        for _ in range(3):
            await follower.catch_up()
            copy = _copy(backend)
            at_one_load(copy, load)
            if copy == expected:
                break
        assert _copy(backend) == expected, f"load {load} was not applied under the next load"
    assert l3.statements == 0, "a finished load was read from L3"


# --- one state across both tables, in order ------------------------------------------------------------------------


async def test_a_change_not_finished_holds_every_later_change_of_its_state_in_every_table(_volume: Path) -> None:
    """Flips if a state shows one table at a load and the other before it, or a later change of a state goes in ahead
    of an older one: S's older change in table A names no version (an older writer's file name: today's rule, never
    applied under a write), its later finished change is in table B: S stays as it was in BOTH tables while the write
    holds it. R, a state whose finished changes are all known, applies in both tables at once. Once the write commits,
    everything applies in order."""
    world = _world(("S", "R"))
    l3, logs, stamp, backend, follower = world
    warm = await _warmed(world, ("S", "R"))
    older = stamp.committed(["state:S"])  # noqa: F841 -- S's older change, its file named the older way
    await _write(world, _volume, _A, None, "older-s", [("S", 0, 500)])
    finished = stamp.committed(["state:S", "state:R"])
    await _write(world, _volume, _B, finished, "s-b", [("S", 0, 600)])
    await _write(world, _volume, _A, finished, "r-a", [("R", 0, 700)])
    await _write(world, _volume, _B, finished, "r-b", [("R", 0, 800)])
    stamp.begin(["state:S", "state:R"])
    await follower.catch_up()
    await follower.catch_up()
    copy = _copy(backend)
    assert _states_of(copy, _A, "S") == _states_of(warm, _A, "S")
    assert _states_of(copy, _B, "S") == _states_of(warm, _B, "S"), "S's later change went in ahead of its older one"
    assert copy[_A][("R", 0)] == 700 and copy[_B][("R", 0)] == 800, "R's finished changes did not apply under the write"
    stamp.commit()
    await follower.catch_up()
    copy = _copy(backend)
    assert copy[_A][("S", 0)] == 500 and copy[_B][("S", 0)] == 600
    assert l3.statements == 0


# --- T5: files rewritten from L3, and an older writer's -------------------------------------------------------------


@pytest.mark.parametrize("kind", ["l3", "older_writer"])
async def test_a_file_not_saved_by_its_write_is_never_applied_to_a_state_a_write_holds(
    _volume: Path, kind: str
) -> None:
    """T5. Flips if a file rewritten from L3 (origin ``l3``: recreate-by-key, confirm, the fold's recovery file; its
    rows are L3's now, which can hold the running write's half-written rows) or an older writer's (no origin) is
    applied to a state a write holds, or if it stops another state from applying: S's finished change is such a file,
    holding the running load's value for a key; S stays as it was in both tables, R's finished change applies. Once
    the write commits, S applies."""
    world = _world(("S", "R"))
    l3, logs, stamp, backend, follower = world
    warm = await _warmed(world, ("S", "R"))
    finished = stamp.committed(["state:S", "state:R"])
    if kind == "older_writer":
        # saved before its record is told, as a writer saves it
        name = await asyncio.to_thread(_file, _volume, _A, versioned_write_id(finished, "s-a"), [("S", 0, 900)])
        await asyncio.to_thread(_older_writers, _volume, name)
        await world[0].put(_A, [("S", 0, 900)])
        logs.commit(_A, [("S", 0)], delta_file=name)
    else:
        await _write(world, _volume, _A, finished, "s-a", [("S", 0, 900)], from_l3=True)
    await _write(world, _volume, _B, finished, "s-b", [("S", 0, 901)])
    await _write(world, _volume, _A, finished, "r-a", [("R", 0, 902)])
    stamp.begin(["state:S", "state:R"])
    for _ in range(3):
        await follower.catch_up()
        copy = _copy(backend)
        assert _states_of(copy, _A, "S") == _states_of(warm, _A, "S"), f"a file of origin {kind} applied under a write"
        assert _states_of(copy, _B, "S") == _states_of(warm, _B, "S"), "S applied in one table and not the other"
    assert copy[_A][("R", 0)] == 902, "another state's finished change did not apply"
    stamp.commit()
    await follower.catch_up()
    copy = _copy(backend)
    assert copy[_A][("S", 0)] == 900 and copy[_B][("S", 0)] == 901
    assert l3.statements == 0


# --- T10: a commit that withheld one state of a multi-state file ----------------------------------------------------


async def test_a_withheld_state_in_a_multi_state_file_stays_while_its_other_states_apply(_volume: Path) -> None:
    """T10. Flips if a state an AP commit withheld (decision 55: its rows part way) is applied, or if its file's other
    states wait for it: one file names X and W, its commit withheld W (W's row holds it, the version negated); the next
    write holds X and W. X applies, W stays as it was; the file is read once."""
    world = _world(("X", "W"))
    l3, logs, stamp, backend, follower = world
    warm = await _warmed(world, ("X", "W"))
    commit = stamp.version + 1
    stamp.writes = {None: commit}
    stamp.holders = {"state:X": commit}
    stamp.commit()
    stamp.holders = {"state:W": -commit}  # the commit withheld W
    for name in _TABLES:
        await _write(world, _volume, name, commit, f"xw-{name}", [("X", 0, 300), ("W", 0, 301)])
    running = stamp.version + 1
    stamp.writes = {None: running}
    stamp.holders = {"state:X": running, "state:W": -commit}
    jobs = len(_WORKERS.jobs)
    await follower.catch_up()
    await follower.catch_up()
    copy = _copy(backend)
    for name in _TABLES:
        assert copy[name][("X", 0)] == 300, "a finished state of the file did not apply"
        assert _states_of(copy, name, "W") == _states_of(warm, name, "W"), "a withheld state applied"
    assert _WORKERS.jobs[jobs:].count("held_files_job") == len(_TABLES), "the file was read more than once a table"
    assert l3.statements == 0


# --- both sides: a state one lane writes while another lane committed it --------------------------------------------


async def test_a_state_written_by_one_lane_is_judged_by_that_lanes_own_commit_not_the_states_epoch(
    _volume: Path,
) -> None:
    """Flips if a held state's finished changes are judged by the state's newest epoch rather than by the writing
    lane's own last commit of it (``committed_bounds``): the LSF lane committed S at C1 and its next load (V) writes
    S; the AP lane's write that began after V committed S at C3, past V. The LSF change at C1 applies; the AP change
    waits (its version is past the LSF lane's commit, so a change of S older than it may still be V's) until the LSF
    lane commits."""
    world = _world(("S",))
    l3, logs, stamp, backend, follower = world
    await _warmed(world, ("S",))
    stamp.laned = True
    mark = f"{LANE_PREFIX}lsf{LANE_MARK_SEPARATOR}state:S"
    c1 = stamp.committed(["state:S"])
    await _write(world, _volume, _A, c1, "lsf-1", [("S", 0, 41)])
    lsf = stamp.version + 1
    ap = lsf + 1
    stamp.version = ap
    stamp.epochs["state:S"] = ap  # the AP lane committed S at its own version, past the LSF load still running
    await _write(world, _volume, _B, ap, "ap-1", [("S", 1, 42)])
    stamp.writes = {"lsf": lsf}
    stamp.holders = {mark: lsf}
    stamp.lane_epochs = {mark: c1, f"{LANE_PREFIX}lsf": c1, f"{LANE_PREFIX}ap": ap}
    await follower.catch_up()
    await follower.catch_up()
    copy = _copy(backend)
    assert copy[_A][("S", 0)] == 41, "the LSF lane's finished load did not apply under its next load"
    assert copy[_B][("S", 1)] == 1, "a change past the writing lane's own commit applied (judged by the state's epoch)"
    stamp.holders, stamp.writes = {}, {}
    stamp.version = lsf + 2
    stamp.epochs["state:S"] = stamp.version
    await follower.catch_up()
    assert _copy(backend)[_B][("S", 1)] == 42
    assert l3.statements == 0


# --- soundness: only changes heard before the stamp was read ---------------------------------------------------------


async def test_a_change_heard_after_the_passs_stamp_waits_for_a_later_pass(_volume: Path) -> None:
    """Flips if a pass applies, under a write, a change heard after it read the stamp (B1's correction: the stamp may
    not hold the write that made it), or if it applies nothing under the write at all: S's change held before the
    stamp applies; a change of S heard while the stamp is read (a peer's broadcast) stays held that pass."""
    bus = FakeNatsClient()
    registry = CollectionRegistry()
    world = _world(("S",), registry)
    l3, logs, stamp, backend, follower = world
    await _warmed(world, ("S",))
    await registry.start_invalidation_listener(bus)
    try:
        finished = stamp.committed(["state:S"])
        await _write(world, _volume, _A, finished, "s-1", [("S", 0, 51)])
        late = stamp.committed(["state:S"])
        late_file = await asyncio.to_thread(_file, _volume, _A, versioned_write_id(late, "s-late"), [("S", 1, 52)])
        stamp.begin(["state:S"])

        async def heard_late() -> None:
            # its record is in the log past the generation the pass read, and a peer broadcasts its keys meanwhile
            token = logs.commit(_A, [("S", 1)], delta_file=late_file)
            sender = CollectionRegistry()
            await sender.publish_invalidations(
                bus, _A, invalidation_batches([("S", "1")]), generation=token, bump_rows=1
            )
            await asyncio.sleep(0.05)

        stamp.on_read = heard_late
        await follower.catch_up()
        copy = _copy(backend)
        assert copy[_A][("S", 0)] == 51, "a finished change held before the stamp did not apply under the write"
        assert copy[_A][("S", 1)] == 1, "a change heard after the stamp was read applied in that pass"
        assert l3.statements == 0
    finally:
        await registry.stop_invalidation_listener()


# --- the bound: whole states, at most PASS_STAGE_KEYS a pass ----------------------------------------------------------


async def test_a_pass_takes_whole_states_within_its_bound_and_a_state_past_it_alone_waits_for_the_commit(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass takes past ``PASS_STAGE_KEYS`` keys of finished loads, cuts a held state, or applies nothing
    under a write: the bound set to 40, three states of 30 finished keys each (two tables of 15) apply one a pass,
    each pass handing back at most 40 keys; a state of 50 keys waits for the commit. Nothing is read from L3."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 40)
    world = _world(("P", "Q", "T", "Z"))
    l3, logs, stamp, backend, follower = world
    await _warmed(world, ("P", "Q", "T", "Z"))
    finished = stamp.committed([f"state:{s}" for s in ("P", "Q", "T", "Z")])
    # one file a state and table: each state's keys exactly as its changes name them
    for name in _TABLES:
        for state, count in (("P", 15), ("Q", 15), ("T", 15), ("Z", 25)):
            rows = [(state, 200 + geo, geo) for geo in range(count)]
            await _write(world, _volume, name, finished, f"big-{state}-{name}", rows)
    stamp.begin([f"state:{s}" for s in ("P", "Q", "T", "Z")])
    handed: list[int] = []
    real = _WORKERS.run

    async def run(job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        answer = await real(job, *args, inline=inline)
        if job.__name__ == "held_files_job":
            handed.append(pa_ipc.open_stream(answer[0]).read_all().num_rows)
        return answer

    monkeypatch.setattr(_WORKERS, "run", run)
    applied: list[int] = []
    for _ in range(4):
        before = len(handed)
        await follower.catch_up()
        assert sum(handed[before:]) <= 40, f"a pass took past its bound: {handed[before:]}"
        copy = _copy(backend)
        applied.append(sum(1 for s in ("P", "Q", "T") if copy[_A].get((s, 200)) == 0 and copy[_B].get((s, 200)) == 0))
    assert applied[-1] == 3 and applied[0] == 1, f"whole states were not taken one a pass: {applied}"
    assert ("Z", 200) not in _copy(backend)[_A], "a state past the bound alone applied under the write"
    stamp.commit()
    for _ in range(3):
        await follower.catch_up()
    assert _copy(backend)[_A][("Z", 224)] == 24
    assert l3.statements == 0


# --- cost: no L3 read, no log read beyond the settled path's ----------------------------------------------------------


async def test_finished_loads_under_a_write_cost_the_same_reads_as_at_a_settled_stamp(_volume: Path) -> None:
    """Flips if applying a finished load under a write costs an L3 statement or a read of the log beyond what the same
    load costs at a settled stamp (option A's one record read a change taken, the registry's walk), or applies nothing:
    three finished loads of S, two tables, applied once under the next load and once with no write in progress."""
    counts: dict[str, tuple[int, int]] = {}
    for kind in ("under_write", "settled"):
        world = _world(("S",))
        l3, logs, stamp, backend, follower = world
        await _warmed(world, ("S",))
        logs.change_reads, logs.walks = 0, 0
        for load in range(1, 4):
            version = stamp.committed(["state:S"])
            for name in _TABLES:
                await _write(world, _volume, name, version, f"{kind}-{load}-{name}", [("S", 0, 10 * load)])
        if kind == "under_write":
            stamp.begin(["state:S"])
        await follower.catch_up()
        await follower.catch_up()
        copy = _copy(backend)
        assert copy[_A][("S", 0)] == 30 and copy[_B][("S", 0)] == 30, f"{kind}: the finished loads did not apply"
        counts[kind] = (logs.change_reads, logs.walks)
        assert l3.statements == 0
    assert counts["under_write"] == counts["settled"], f"the finished take read the log more: {counts}"


# --- the label's position: a table whose only leftovers are held files naming held states ----------------------------


#: table A's mark after the warm: its one record
_WARM_MARK = "inc:1"


def _dead_world(states: int) -> tuple[_World, list[str], list[str]]:
    """a world of ``states`` states, the first half (at least one) the ones a dead write will hold."""
    names = [f"S{at:02d}" for at in range(states)]
    return _world(names), names, names[: max(1, states // 2)]


async def _a_dead_write(world: _World, volume: Path, dead: Sequence[str]) -> None:
    """a write lands one file of table A naming only ``dead``'s states, then dies: no write in progress, its states
    only withheld at their committed epochs, its file held by file name (its version above every bound)."""
    stamp, follower = world[2], world[4]
    version = stamp.begin([f"state:{state}" for state in dead])
    await _write(world, volume, _A, version, "dead", [(state, 0, 900) for state in dead])
    await follower.catch_up()
    stamp.holders, stamp.writes = {}, {}
    stamp.version = version
    stamp.withheld = frozenset(f"state:{state}" for state in dead)


async def _label_and_marks(follower: CopyFollower) -> tuple[Any, WriterCopy]:
    at = CopyAt(root="", version="", rules={}, schemas={})
    async with follower.current() as (_state, label, marks):
        return label, WriterCopy.of(at, _A, label, marks)


@pytest.mark.parametrize("states", [3, 20])
async def test_a_table_left_only_held_files_naming_held_states_is_labelled_at_its_head(
    _volume: Path, states: int
) -> None:
    """Prod's form of the per-scope rule (reports' prod, 2026-12-20: ``files_heard`` naming the dead write's states).
    ``_marks_labelled`` gives a table the pass's mark when nothing of it is left but changes of the label's held scopes;
    the parked-key form is tested in ``test_copy_follower``, this is the held-by-file-name one. Flips if a table whose
    only leftover is a held file naming only the dead write's (only withheld) states is not labelled at its head
    (``WriterCopy.label_at``) while its own mark stays short of it, or if the dead write's rows show. Two sizes: 3 states
    (1 dead) and 20 (10 dead). No L3 statement."""
    world, names, dead = _dead_world(states)
    l3, logs, _stamp, backend, follower = world
    warm = await _warmed(world, names)
    await _a_dead_write(world, _volume, dead)
    for _ in range(2):
        await follower.catch_up()
    head = await logs.current(_A)
    label, copy = await _label_and_marks(follower)
    assert isinstance(label, PartialStamp), label
    assert label.withheld == {f"state:{state}" for state in dead}, label
    assert copy.applied != head, "the table's own mark passed a dead write's change still held"
    assert copy.label_at == head, "a table left only held files naming held states was not labelled at its head"
    assert _copy(backend) == warm, "a dead write's rows showed"
    assert l3.statements == 0


@pytest.mark.parametrize("states", [3, 20])
async def test_a_held_file_naming_a_state_beside_the_dead_writes_holds_that_state_and_never_passes_its_record(
    _volume: Path, states: int
) -> None:
    """The other side of the rule above. ``_held_only_by`` lets a table pass its own mark only when every held file
    names held states alone; a file naming any other state keeps the old mark. The copy never leaves such a file: a
    state a held file names is held by the label too (``_waiting_scopes``), so it is never judged caught up while its
    change waits. Flips if a table holding, beside the dead write's file, a finished change of another state heard
    after the pass read its stamp (taken by a later pass) labels that state not held, or only withheld, or the writer's
    rule (``scope_standings``) judges it anything but held against the head; or if a later pass does not apply it and leave the label held only for the
    dead write. Two sizes: 3 states and 20. No L3 statement. (A held file naming no state, a table whose key names
    none, keeps the old mark too: ``_held_only_by``'s ``entry.states is not None``; this world's tables name theirs.)"""
    bus = FakeNatsClient()
    registry = CollectionRegistry()
    names = [f"S{at:02d}" for at in range(states)]
    dead = names[: max(1, states // 2)]
    free = names[-1]
    world = _world(names, registry)
    l3, logs, stamp, backend, follower = world
    await _warmed(world, names)
    await registry.start_invalidation_listener(bus)
    try:
        await _a_dead_write(world, _volume, dead)
        await follower.catch_up()
        before = await logs.current(_A)
        late_file = await asyncio.to_thread(
            _file, _volume, _A, versioned_write_id(stamp.version, "free-late"), [(free, 1, 52)]
        )

        async def heard_late() -> None:
            # a change of a state no write holds, its record past the generation the pass read, a peer broadcasting it
            token = logs.commit(_A, [(free, 1)], delta_file=late_file)
            sender = CollectionRegistry()
            await sender.publish_invalidations(
                bus, _A, invalidation_batches([(free, "1")]), generation=token, bump_rows=1
            )
            await asyncio.sleep(0.05)

        stamp.on_read = heard_late
        await follower.catch_up()
        late = await logs.current(_A)
        label, copy = await _label_and_marks(follower)
        assert isinstance(label, PartialStamp), label
        assert f"state:{free}" in label.held and f"state:{free}" not in label.withheld, (
            f"{free}, named by a held file, was labelled caught up: {label}"
        )
        # every record up to the label's position is applied or held back for a state the label holds, the late one
        # among them: so the rule (the writer's) calls that state held, never caught up, against the head
        standing = scope_standings(
            [f"state:{free}"], held=copy.held, withheld=copy.withheld, label_at=copy.label_at, head=late
        )
        assert standing.held == {f"state:{free}"}, f"{free}, its change still held, was judged {standing}: {copy}"
        assert copy.applied == _WARM_MARK and before != late
        for _ in range(2):
            await follower.catch_up()
        label, copy = await _label_and_marks(follower)
        assert _copy(backend)[_A][(free, 1)] == 52, "the late change did not apply"
        assert isinstance(label, PartialStamp) and label.held == {f"state:{state}" for state in dead}, label
        assert copy.label_at == late, "with only the dead write's file left, the table was not labelled at its head"
        assert l3.statements == 0
    finally:
        await registry.stop_invalidation_listener()
