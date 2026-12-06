"""a copy follower's pass bound (``PASS_STAGE_KEYS``) counts every table's keys heard, not only those whose key names
their state.

Why (local start, 2026-12-06): the bound counted only tables whose key names the state, so the reports' tables keyed by
race alone (their state only in their rows) were passed over; one pass took 1,824,868 keys against 250,000 and staged
1.44M rows at once, and the serving process reached 4.96 GiB. The contract this pins, with the bound made small:

- a table whose state is only in its rows is taken a few whole states a pass, each key's state read off its epoch's
  delta file; the rest stay heard for the next passes, every key applied once, and the copy ends equal to L3 with no
  L3 read;
- a state larger than the bound alone is staged a slice a pass and applied once, whole: readers see it wholly old,
  then wholly new;
- the bound is over the sum of every table's keys: a table whose key names its state, one whose state is in its rows,
  and one of no scope (taken whole, its keys counted first); the pass's log line names the states it held back.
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

from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from threetears.core.cache.duckdb import DuckDBBackend  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
import threetears.core.collections.copy_key_work as copy_key_work  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_delta_file_key_scopes,
    write_delta_file,
)
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.published_copy import PublishedCopy  # noqa: E402

#: keyed by state and geo: its key names its state
_VOTES = "tallies"
#: keyed by geo alone: its state only in its rows (as reports' snapshots and results, keyed by race)
_SNAPS = "snapshots"
#: keyed by geo alone, of no scope, read from L3 by key
_NOTES = "notes"
_TABLES = (_VOTES, _SNAPS, _NOTES)
_OPTED = (_VOTES, _SNAPS)
_KEYS = {_VOTES: ("state", "geo_id"), _SNAPS: ("geo_id",), _NOTES: ("geo_id",)}
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_NAMES = tuple(column.name for column in _COLUMNS)
_TYPES = rail_arrow_types(_COLUMNS)

_OPENED: list[Callable[[], None]] = []

Row = tuple[str, int, int]


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    yield
    while _OPENED:
        _OPENED.pop()()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the delta files are saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _followed(name: str) -> FollowedTable:
    return FollowedTable(
        name=name,
        key=_KEYS[name],
        columns=_COLUMNS,
        scope=None if name == _NOTES else ("state", "state:"),
        delta_files=name in _OPTED,
    )


def _metadata() -> MetaData:
    metadata = MetaData()
    for name in _TABLES:
        key = _KEYS[name]
        Table(
            name,
            metadata,
            SaColumn("state", String(8), primary_key="state" in key),
            SaColumn("geo_id", BigInteger, primary_key=True),
            SaColumn("votes", BigInteger),
            info={L1_EVICTION_INFO: TEST_L1_TABLE},
        )
    return metadata


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


class _L3:
    """L3 as a DuckDB answering ``fetch``; counts the statements that read each table."""

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        for name in _TABLES:
            self.db.execute(
                f"CREATE TABLE {name} (state VARCHAR, geo_id BIGINT, votes BIGINT, "
                f"PRIMARY KEY ({', '.join(_KEYS[name])}))"
            )
        self.statements: dict[str, int] = dict.fromkeys(_TABLES, 0)

    def put(self, table: str, rows: Sequence[Row]) -> None:
        put = pa.table(
            {
                "state": pa.array([r[0] for r in rows], pa.string()),
                "geo_id": pa.array([r[1] for r in rows], pa.int64()),
                "votes": pa.array([r[2] for r in rows], pa.int64()),
            }
        )
        self.db.register("_put", put)
        try:
            self.db.execute(f"INSERT OR REPLACE INTO {table} SELECT state, geo_id, votes FROM _put")  # noqa: S608
        finally:
            self.db.unregister("_put")

    def held(self, table: str) -> list[tuple[Any, ...]]:
        return sorted(self.db.execute(f"SELECT {', '.join(_NAMES)} FROM {table}").fetchall())  # noqa: S608

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        rows = run_bound(self.db.cursor(), sql, params, _dict_rows)
        for name in self.statements:
            if f'"{name}"' in sql or f" {name} " in sql or f" {name}\n" in sql or sql.rstrip().endswith(name):
                self.statements[name] += 1
        return rows


class _Log:
    """each table's write generation and its change records, as the broker's change reader answers them."""

    def __init__(self) -> None:
        self.count: dict[str, int] = dict.fromkeys(_TABLES, 1)
        self.records: dict[tuple[str, str], EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count[table]}"

    def commit(self, table: str, keys: Sequence[Sequence[Any]], delta_file: str | None = None) -> str:
        self.count[table] += 1
        token = f"inc:{self.count[table]}"
        self.records[(table, token)] = EpochChange(
            table=table, token=token, rows=[ChangedRow(ids=[str(v) for v in k]) for k in keys], delta_file=delta_file
        )
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get((table_name, token))

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record, settled: each scope's epoch."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs: dict[str, int] = {}

    async def settled(self) -> Any:
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self, *scopes: str) -> None:
        self.version += 1
        for scope in scopes:
            self.epochs[scope] = self.version


class _HereWorkers(ProcessWorkers):
    """the copy's worker, but every job run here, on the caller's thread: a test then sees a job's file reads."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="test copy follower, here")

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        return await super().run(job, *args, inline=True)


class _World:
    def __init__(self, volume: Path, workers: ProcessWorkers = COPY_WORKERS) -> None:
        self.volume = volume
        self.l3, self.log, self.lock = _L3(), _Log(), _Scopes()
        self.backend = DuckDBBackend()
        _OPENED.append(self.backend.reset)
        self.backend.initialize(_metadata())
        self.published = PublishedCopy(self.backend)
        self.registry = CollectionRegistry()
        for name in _TABLES:
            self.registry.follow_generation(name)
        self.follower = CopyFollower(
            self.registry,
            [_followed(name) for name in _TABLES],
            self.published,
            self.l3,
            settled=self.lock.settled,
            generation=self.log.current,
            changes=self.log,
            page_size=50,
            stamp_table="scope_epochs",
            drift_workers=workers,
            queries=self.published.queries,
        )
        self.follower.register()
        self.writes = 0
        #: rows this pass staged, the most one pass staged, and every row staged by table
        self.staged_now = 0
        self.peak = 0
        self.staged: dict[str, int] = dict.fromkeys(_TABLES, 0)

    async def started(self, rows: Sequence[Row]) -> None:
        """L3 holds ``rows`` in every table; the copy starts (a cold start, every table read whole)."""
        for name in _TABLES:
            self.l3.put(name, rows)
        await self.follower.warm()
        assert await self.follower.catch_up()
        assert self.same()
        self.l3.statements = dict.fromkeys(_TABLES, 0)

    def counted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """count every row each pass stages (a slice kept beside the copy for a later pass's apply is the pass's that
        staged it, as the bound counts keys newly heard)."""
        stage_rows = self.published.stage_rows

        def counted_stage(stage: str, table: str, rows: Any, key: Sequence[str], **kwargs: Any) -> int:
            self.staged_now += rows.num_rows
            self.staged[table] += rows.num_rows
            return int(stage_rows(stage, table, rows, key, **kwargs))

        monkeypatch.setattr(self.published, "stage_rows", counted_stage)

    def write(self, table: str, rows: Sequence[Row]) -> None:
        """a commit of ``rows`` to ``table``: L3 changed, and for an opted-in table its delta file saved before the
        record names it."""
        self.l3.put(table, rows)
        delta_file = None
        key = _KEYS[table]
        if table in _OPTED:
            self.writes += 1
            delta = TableDelta(name=table, types=_TYPES, key=key)
            delta.rows([dict(zip(_NAMES, row, strict=True)) for row in rows], list(_NAMES))
            delta_file = write_delta_file(self.volume, delta, f"w{self.writes}")
        at = [_NAMES.index(column) for column in key]
        self.log.commit(table, [[row[i] for i in at] for row in rows], delta_file=delta_file)
        self.lock.commit(*({f"state:{r[0]}" for r in rows} if table != _NOTES else ()))

    def copy(self, table: str) -> list[tuple[Any, ...]]:
        with self.backend.read_snapshot() as cursor:
            return sorted(cursor.execute(f"SELECT {', '.join(_NAMES)} FROM {table}").fetchall())  # noqa: S608

    def same(self, *tables: str) -> bool:
        return all(self.copy(name) == self.l3.held(name) for name in tables or _TABLES)

    async def passes(self, most: int = 12, between: Callable[[], None] | None = None) -> int:
        """catch up pass after pass until the copy equals L3; how many passes it took. A pass that staged a slice of a
        state past the bound and applied nothing answers False; none may fail."""
        for done in range(1, most + 1):
            self.staged_now = 0
            await self.follower.catch_up()
            self.peak = max(self.peak, self.staged_now)
            assert self.follower.status().failures == 0, self.follower.status()
            if between is not None:
                between()
            if self.same():
                return done
        raise AssertionError(f"the copy is not equal to L3 after {most} passes: {self.follower.status()}")


def _geos(state: str, first: int, count: int, votes: int) -> list[Row]:
    return [(state, first + at, votes + at) for at in range(count)]


async def test_a_table_whose_state_is_only_in_its_rows_is_taken_a_few_states_a_pass(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass takes every key heard of a table whose key does not name its state, past the bound: 12 keys of
    three states against a bound of 5 were one pass. Each pass takes whole states up to the bound (a state of 4 keys a
    pass), the others stay heard for the next; every key is staged once, and the copy ends equal to L3 with no L3
    read of the table."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    world = _World(_volume)
    await world.started([])
    world.counted(monkeypatch)
    for at, state in enumerate(("IL", "TX", "VA")):
        world.write(_SNAPS, _geos(state, 100 * (at + 1), 4, 10))

    passes = await world.passes()

    assert world.peak <= 5, f"{world.peak} rows staged in one pass; the bound is 5"
    assert passes >= 3, f"a state a pass: {passes} passes"
    assert world.staged[_SNAPS] == 12, f"each key staged once: {world.staged}"
    assert world.l3.statements[_SNAPS] == 0


async def test_a_state_past_the_bound_alone_is_staged_in_slices_and_applied_once_whole(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if one state of a table whose key does not name it, larger than the bound alone, is staged in one pass
    (12 keys against 5), or if readers see it partly applied. The rule, as for a table whose key names its state: the
    first state is staged a slice of the bound a pass, kept beside the copy, and applied in one change once every key
    of it is staged."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    world = _World(_volume)
    old = _geos("VA", 100, 12, 10)
    await world.started(old)
    world.counted(monkeypatch)
    new = _geos("VA", 100, 12, 500)
    world.write(_SNAPS, new)
    seen: list[str] = []

    def judged() -> None:
        rows = world.copy(_SNAPS)
        seen.append("old" if rows == sorted(old) else "new" if rows == sorted(new) else f"mixed: {rows}")

    passes = await world.passes(between=judged)

    assert world.peak <= 5, f"{world.peak} rows staged in one pass; the bound is 5"
    assert passes >= 3, f"a slice a pass: {passes} passes"
    assert all(view in ("old", "new") for view in seen), f"a reader saw the state partly applied: {seen}"
    assert world.staged[_SNAPS] == 12, f"each key staged once: {world.staged}"
    assert world.l3.statements[_SNAPS] == 0


async def test_the_bound_is_over_every_tables_keys_together(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if the bound counts only the tables whose key names their state: here they hold 6 of the 16 keys heard
    against a bound of 10, and the whole 16 were one pass. Counted together, the table of no scope's 4 keys first
    (always taken whole), IL's 6 keys over two tables fill the rest; TX (its key) and VA (its rows only) wait for the
    next pass, and the pass's line says two states were held back."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 10)
    world = _World(_volume)
    await world.started([])
    world.counted(monkeypatch)
    world.write(_VOTES, _geos("IL", 100, 3, 10))
    world.write(_VOTES, _geos("TX", 200, 3, 10))
    world.write(_SNAPS, _geos("VA", 300, 3, 10))
    world.write(_SNAPS, _geos("IL", 400, 3, 10))
    world.write(_NOTES, _geos("CA", 500, 4, 10))

    with caplog.at_level(logging.INFO, logger=copy_follower.__name__):
        passes = await world.passes()

    assert world.peak <= 10, f"{world.peak} rows staged in one pass; the bound is 10"
    assert passes == 2, f"{passes} passes"
    assert world.staged == {_VOTES: 6, _SNAPS: 6, _NOTES: 4}, f"each key staged once: {world.staged}"
    held_back = [
        record.extra_data["deferred"]  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage().startswith("copy follower pass took part of a backlog past its bound")
    ]
    assert held_back == [2], held_back
    assert world.l3.statements[_VOTES] == world.l3.statements[_SNAPS] == 0


async def test_a_delta_file_is_read_for_its_keys_states_once_however_many_passes_the_backlog_takes(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if each pass reads the named delta files' key and state columns again for keys already resolved: a
    backlog of three states of a table whose key does not name its state, against a bound of 5, takes a state a pass,
    and the pass before kept each batch's states with it. Each file is read for its keys' states at most once in all,
    and the passes cut as before: a state a pass, each key staged once, the copy equal to L3."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    world = _World(_volume, workers=_HereWorkers())
    await world.started([])
    world.counted(monkeypatch)
    reads: list[str] = []

    def counted_read(path: Path, **kwargs: Any) -> Any:
        reads.append(Path(path).name)
        return read_delta_file_key_scopes(path, **kwargs)

    monkeypatch.setattr(copy_key_work, "read_delta_file_key_scopes", counted_read)
    # one commit of two states (a batch the bound splits), then a third state's
    world.write(_SNAPS, [*_geos("IL", 100, 4, 10), *_geos("TX", 200, 4, 10)])
    world.write(_SNAPS, _geos("VA", 300, 4, 10))

    passes = await world.passes()

    assert world.peak <= 5, f"{world.peak} rows staged in one pass; the bound is 5"
    assert passes >= 3, f"a state a pass: {passes} passes"
    assert world.staged[_SNAPS] == 12, f"each key staged once: {world.staged}"
    assert reads, "the states were never looked up"
    assert len(reads) == len(set(reads)), f"a file read again for keys already resolved: {reads}"
    assert world.l3.statements[_SNAPS] == 0
