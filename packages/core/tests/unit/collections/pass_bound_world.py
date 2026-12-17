"""the world the copy follower's pass-bound tests share: a copy over three tables (one keyed by state, one whose state
is only in its rows, one of no scope), L3, its change log and the writer's record as doubles, and the copy's worker run
on the caller's thread. Its tables, those on delta files and their keys are constructor arguments of :class:`World`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pyarrow as pa
import pytest
from sqlalchemy import BigInteger, Column as SaColumn, MetaData, String, Table
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

from packages.core.tests.copy_workers_support import COPY_WORKERS
from threetears.core.cache.duckdb import DuckDBBackend
from threetears.core.cache.duckdb_binds import run_bound
from threetears.core.collections import CollectionRegistry
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable
from threetears.core.collections.delta_files import TableDelta, write_delta_file
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.process_workers import ProcessWorkers
from threetears.core.testing.published_copy import PublishedCopy

#: keyed by state and geo: its key names its state
VOTES = "tallies"
#: keyed by geo alone: its state only in its rows (as reports' snapshots and results, keyed by race)
SNAPS = "snapshots"
#: keyed by geo alone, of no scope, read from L3 by key
NOTES = "notes"
TABLES = (VOTES, SNAPS, NOTES)
OPTED = (VOTES, SNAPS)
KEYS = {VOTES: ("state", "geo_id"), SNAPS: ("geo_id",), NOTES: ("geo_id",)}
COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
NAMES = tuple(column.name for column in COLUMNS)
TYPES = rail_arrow_types(COLUMNS)

OPENED: list[Callable[[], None]] = []

Row = tuple[str, int, int]


def followed(name: str, *, opted: Sequence[str] = OPTED, keys: Mapping[str, tuple[str, ...]] = KEYS) -> FollowedTable:
    """one of the world's tables as the copy follows it: the notes of no scope, every other scoped by state."""
    return FollowedTable(
        name=name,
        key=keys[name],
        columns=COLUMNS,
        scope=None if name == NOTES else ("state", "state:"),
        delta_files=name in opted,
    )


def metadata(tables: Sequence[str] = TABLES, keys: Mapping[str, tuple[str, ...]] = KEYS) -> MetaData:
    """the copy's tables, keyed as ``keys`` says."""
    metadata = MetaData()
    for name in tables:
        key = keys[name]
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


class L3:
    """L3 as a DuckDB answering ``fetch``; counts the statements that read each table."""

    def __init__(self, tables: Sequence[str] = TABLES, keys: Mapping[str, tuple[str, ...]] = KEYS) -> None:
        self.db = duckdb.connect(":memory:")
        OPENED.append(self.db.close)
        for name in tables:
            self.db.execute(
                f"CREATE TABLE {name} (state VARCHAR, geo_id BIGINT, votes BIGINT, "
                f"PRIMARY KEY ({', '.join(keys[name])}))"
            )
        self.statements: dict[str, int] = dict.fromkeys(tables, 0)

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
        return sorted(self.db.execute(f"SELECT {', '.join(NAMES)} FROM {table}").fetchall())  # noqa: S608

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        rows = run_bound(self.db.cursor(), sql, params, _dict_rows)
        for name in self.statements:
            if f'"{name}"' in sql or f" {name} " in sql or f" {name}\n" in sql or sql.rstrip().endswith(name):
                self.statements[name] += 1
        return rows


class Log:
    """each table's write generation and its change records, as the broker's change reader answers them."""

    def __init__(self, tables: Sequence[str] = TABLES) -> None:
        self.count: dict[str, int] = dict.fromkeys(tables, 1)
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


class Scopes:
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


class HereWorkers(ProcessWorkers):
    """the copy's worker, but every job run here, on the caller's thread: a test then sees a job's file reads."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="test copy follower, here")

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        return await super().run(job, *args, inline=True)


class World:
    """a copy follower over ``tables`` (keyed as ``keys`` says, those in ``opted`` on delta files), L3, its log and
    the writer's record as doubles."""

    def __init__(
        self,
        volume: Path,
        workers: ProcessWorkers = COPY_WORKERS,
        *,
        tables: Sequence[str] = TABLES,
        opted: Sequence[str] = OPTED,
        keys: Mapping[str, tuple[str, ...]] = KEYS,
    ) -> None:
        self.volume = volume
        self.tables, self.opted, self.keys = tuple(tables), tuple(opted), dict(keys)
        self.l3, self.log, self.lock = L3(self.tables, self.keys), Log(self.tables), Scopes()
        self.backend = DuckDBBackend()
        OPENED.append(self.backend.reset)
        self.backend.initialize(metadata(self.tables, self.keys))
        self.published = PublishedCopy(self.backend)
        self.registry = CollectionRegistry()
        for name in self.tables:
            self.registry.follow_generation(name)
        self.follower = CopyFollower(
            self.registry,
            [followed(name, opted=self.opted, keys=self.keys) for name in self.tables],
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
        self.staged: dict[str, int] = dict.fromkeys(self.tables, 0)

    async def started(self, rows: Sequence[Row]) -> None:
        """L3 holds ``rows`` in every table; the copy starts (a cold start, every table read whole)."""
        for name in self.tables:
            self.l3.put(name, rows)
        await self.follower.warm()
        assert await self.follower.catch_up()
        assert self.same()
        self.l3.statements = dict.fromkeys(self.tables, 0)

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
        key = self.keys[table]
        if table in self.opted:
            self.writes += 1
            delta = TableDelta(name=table, types=TYPES, key=key)
            delta.rows([dict(zip(NAMES, row, strict=True)) for row in rows], list(NAMES))
            delta_file = write_delta_file(self.volume, delta, f"w{self.writes}")
        at = [NAMES.index(column) for column in key]
        self.log.commit(table, [[row[i] for i in at] for row in rows], delta_file=delta_file)
        self.lock.commit(*({f"state:{r[0]}" for r in rows} if table != NOTES else ()))

    def copy(self, table: str) -> list[tuple[Any, ...]]:
        with self.backend.read_snapshot() as cursor:
            return sorted(cursor.execute(f"SELECT {', '.join(NAMES)} FROM {table}").fetchall())  # noqa: S608

    def same(self, *tables: str) -> bool:
        return all(self.copy(name) == self.l3.held(name) for name in tables or self.tables)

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


def geos(state: str, first: int, count: int, votes: int) -> list[Row]:
    """``count`` rows of ``state``, geos from ``first``, votes from ``votes``."""
    return [(state, first + at, votes + at) for at in range(count)]
