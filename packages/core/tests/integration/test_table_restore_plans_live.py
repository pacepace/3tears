"""Integration: a restore from the tables finds its scopes through the scope epochs table's last_epoch index, and the
keys its keys-unknown record names are read back a scope at a time through the (scope, epoch) index; never a whole read
of either.

A stamped table (``ROW_STAMPED``) is probed by the restore, and read back, a bucket at a time through its ``(bucket,
epoch)`` index: 16 statements each, each planned through it, and on YugabyteDB the index split a tablet a bucket.

The plan tests the three indexes name (``TableSchema(row_epoch=row_versions(...))``'s ``<table>_scope_epoch``, and
``scope_epochs_schema``'s ``<name>_last_epoch``). A versioned table and its scope epochs table are seeded past where the
planner would rather scan (56 states of versions, most of them older than X; thousands of race scopes beside the
states), and the restore's own stream (:class:`~threetears.core.collections.table_restore.ChangedTableRecords`) and the
epoch-range read a follower resolves its records by (:func:`~threetears.core.collections.epoch_reads.range_rows`) run
against them: every statement each sends is planned, counted and timed.

Against the session ``db_container``; set ``THREETEARS_TEST_POSTGRES_URL`` to a YugabyteDB URL to run them there.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest
from threetears.core.collections.epoch_reads import range_rows
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.collections.scope_epochs import scope_epochs_schema
from threetears.core.collections.table_restore import ChangedTableRecords, StampedTable, VersionedTable, restored_tables
from threetears.core.ddl.row_epoch import (
    BUCKET_COLUMN,
    RESTORE_BUCKETS,
    ROW_STAMPED,
    bucket_epoch_index_name,
    restore_floor,
    row_versions,
    scope_epoch_index_name,
)
from threetears.core.eviction import Declared, Policy
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.core.testing.plans import StatementPlan, explain_statement, on_yugabyte, plan_uses_index

pytestmark = pytest.mark.integration

_TABLE = "plan_restore_results"
_EPOCHS = "plan_restore_epochs"
_SCOPE = "join_state_code"
_STATES = 56
_VERSIONS_PER_STATE = 2000
_RACES = 3000
#: the states a stamped write touched since X
_CHANGED = 10
#: of each changed state's versions, how many are stamped at X or later
_RECENT = 200
#: the most rows one statement of the read back takes: above a scope's or a bucket's rows since X, so each is one page
_PAGE = 1000

_RESULTS = TableSchema(
    name=_TABLE,
    primary_key=(_SCOPE, "run_id", "candidate"),
    columns=[
        Column(_SCOPE, STRING_TYPE),
        Column("run_id", STRING_TYPE),
        Column("candidate", STRING_TYPE),
        Column("votes", BIGINT_TYPE),
    ],
    tenancy=TENANT_BY_SCHEMA,
    row_epoch=row_versions(_SCOPE, epochs=_EPOCHS, scope_prefix="state:"),
    l1_eviction=Declared(Policy.EVICTABLE, "a plan test's versioned table"),
)


_STAMPED_TABLE = "plan_restore_runs"
#: a stamped table's rows (one a key), and of them how many were stamped at X or later
_STAMPED_ROWS = 20_000
_STAMPED_RECENT = 300

_RUNS = TableSchema(
    name=_STAMPED_TABLE,
    primary_key=(_SCOPE, "run_id"),
    columns=[Column(_SCOPE, STRING_TYPE), Column("run_id", STRING_TYPE), Column("rows", BIGINT_TYPE)],
    tenancy=TENANT_BY_SCHEMA,
    row_epoch=ROW_STAMPED,
    l1_eviction=Declared(Policy.EVICTABLE, "a plan test's stamped table"),
)


@dataclass
class _Seeded:
    conn: asyncpg.Connection
    schema: str
    floor: int
    yugabyte: bool = False


@dataclass
class _Recorder:
    """a reader's pool over one connection: every statement recorded with its arguments, then run."""

    conn: asyncpg.Connection
    sent: list[tuple[str, str, tuple[Any, ...]]] = field(default_factory=list)
    #: the seconds the database took, all statements
    seconds: float = 0.0

    async def fetch(self, query: str, *args: Any) -> Any:
        self.sent.append(("fetch", query, args))
        began = time.perf_counter()
        try:
            return await self.conn.fetch(query, *args)
        finally:
            self.seconds += time.perf_counter() - began


def _state(index: int) -> str:
    return f"S{index:02d}"


@pytest.fixture
async def seeded(db_container: str) -> AsyncIterator[_Seeded]:
    """a versioned table of 56 states' versions, its scope epochs table with every state and thousands of races."""
    schema = f"tablerestore_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(db_container, command_timeout=600)
    try:
        yugabyte = await on_yugabyte(conn)
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(f"SET search_path TO {schema}")
        for declared in (_RESULTS, scope_epochs_schema(_EPOCHS), RUN_MARKERS_SCHEMA):
            for statement in declared.create_statements(yugabyte=yugabyte):
                await conn.execute(statement)
        floor = restore_floor(int(time.time() * 1000) - 60_000)
        # every state's versions, the oldest far below X; each changed state's last _RECENT at X or later
        await conn.execute(
            f"INSERT INTO {_TABLE} ({_SCOPE}, run_id, candidate, votes, epoch, gone) "  # noqa: S608 - test identifiers
            "SELECT 'S' || lpad(s::text, 2, '0'), 'r1', 'c' || v, v, "
            "CASE WHEN s < $2 AND v > $3 - $4 THEN $1::bigint + v ELSE $1::bigint - (1000000 + v) END, v % 97 = 0 "
            "FROM generate_series(0, $5 - 1) s, generate_series(1, $3) v",
            floor,
            _CHANGED,
            _VERSIONS_PER_STATE,
            _RECENT,
            _STATES,
        )
        await conn.execute(
            f"INSERT INTO {_EPOCHS} (scope, epoch, last_epoch, date_created, date_updated) "  # noqa: S608
            "SELECT 'state:S' || lpad(s::text, 2, '0'), 1, CASE WHEN s < $2 THEN $1::bigint + 1 ELSE $1::bigint - 1000000 END, now(), now() "
            "FROM generate_series(0, $3 - 1) s",
            floor,
            _CHANGED,
            _STATES,
        )
        await conn.execute(
            f"INSERT INTO {_EPOCHS} (scope, epoch, last_epoch, date_created, date_updated) "  # noqa: S608
            "SELECT 'race:r' || g, 1, CASE WHEN g % 30 = 0 THEN $1::bigint + 5 ELSE $1::bigint - 1000000 - g END, now(), now() "
            "FROM generate_series(1, $2) g",
            floor,
            _RACES,
        )
        await conn.execute(
            "INSERT INTO threetears_run_markers (table_name, scope, prefix, epoch) VALUES "
            "($1, 'S00', 'S00' || chr(31) || 'r0', $2), ($1, 'S01', 'S01' || chr(31) || 'r0', $3)",
            _TABLE,
            floor + 7,
            floor - 7,
        )
        for statement in _RUNS.create_statements(yugabyte=yugabyte):
            await conn.execute(statement)
        # one row a key, most stamped far below X, the last _STAMPED_RECENT at X or later; the bucket the database's
        await conn.execute(
            f"INSERT INTO {_STAMPED_TABLE} ({_SCOPE}, run_id, rows, epoch) "  # noqa: S608 - test identifiers
            "SELECT 'S' || lpad((g % 56)::text, 2, '0'), 'run' || g, g, "
            "CASE WHEN g > $2 - $3 THEN $1::bigint + g ELSE $1::bigint - (1000000 + g) END "
            "FROM generate_series(1, $2) g",
            floor,
            _STAMPED_ROWS,
            _STAMPED_RECENT,
        )
        await conn.execute(f"ANALYZE {_TABLE}")
        await conn.execute(f"ANALYZE {_EPOCHS}")
        await conn.execute(f"ANALYZE {_STAMPED_TABLE}")
        yield _Seeded(conn=conn, schema=schema, floor=floor, yugabyte=yugabyte)
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()


async def _restored(seeded: _Seeded) -> tuple[_Recorder, _Recorder, int, float, int]:
    """the restore's stream run whole, then the read back of what it names: each one's recorder, the rows read back,
    the seconds, the restore's changes."""
    tables = [
        table
        for table in await restored_tables(seeded.conn)
        if isinstance(table, VersionedTable) and table.schema == seeded.schema
    ]
    assert [table.table for table in tables] == [_TABLE], tables
    return await _streamed(seeded, tables)


async def _streamed(seeded: _Seeded, tables: Any) -> tuple[_Recorder, _Recorder, int, float, int]:
    """the restore's stream of ``tables`` run whole (one keys-unknown record a table), then each table's rows since X
    read back as a follower resolves that record: the restore's recorder, the read back's, the rows read back, the
    seconds of both, the restore's changes."""
    restore = _Recorder(seeded.conn)
    read_back = _Recorder(seeded.conn)
    rows = 0
    began = time.perf_counter()
    changes = len(
        [change async for change in ChangedTableRecords(restore, tables, seeded.floor, datetime.now(UTC), None)]
    )
    for table in tables:
        async for page in range_rows(read_back, table, seeded.floor, 1 << 62, page=_PAGE):
            rows += len(page)
    took = time.perf_counter() - began
    return restore, read_back, rows, took, changes


def _relation(table: str) -> str:
    """how a keyed read names ``table`` in its statement, so another table's read naming it in a parameter is apart."""
    return f'"{table}" AS t'


async def _plans(seeded: _Seeded, recorder: _Recorder, kind: str, relation: str) -> list[StatementPlan]:
    return [
        await explain_statement(seeded.conn, query, *args)
        for sent, query, args in recorder.sent
        if sent == kind and relation in query
    ]


async def test_a_restore_reads_a_scope_through_the_scope_epoch_index(seeded: _Seeded) -> None:
    """Flips if the read back of one scope's versions since X (what a restore's keys-unknown record names) stops
    planning through the (scope, epoch) index, reads any scope no stamped write touched since X, or misses a version
    stamped at X or later; or if the restore itself reads a version."""
    restore, read_back, rows, took, changes = await _restored(seeded)
    assert not [query for _, query, _ in restore.sent if _relation(_TABLE) in query], "the restore reads no version"
    reads = [query for sent, query, _ in read_back.sent if sent == "fetch" and _relation(_TABLE) in query]
    assert len(reads) == _CHANGED, "one statement a scope a stamped write touched since X"
    assert rows == _CHANGED * _RECENT, "every version stamped at X or later, gone markers included"
    plans = await _plans(seeded, read_back, "fetch", _relation(_TABLE))
    index = scope_epoch_index_name(_TABLE)
    assert plans and all(plan_uses_index(plan, index) for plan in plans), [plan.plan for plan in plans]
    print(  # noqa: T201 -- the measure the brief asks for, read in the run's output
        f"restore from the tables: {len(restore.sent)} statements, {changes} changes; read back: {len(reads)} scope "
        f"reads, {rows} rows; {took * 1000:.1f} ms, of it the database "
        f"{(restore.seconds + read_back.seconds) * 1000:.1f} ms"
    )


async def test_a_restore_finds_its_scopes_through_the_last_epoch_index(seeded: _Seeded) -> None:
    """Flips if a restore's read of the scopes a stamped write touched since X stops planning through the scope epochs
    table's last_epoch index (a read of every scope's row for the few that changed)."""
    recorder, _read_back, _rows, _took, _changes = await _restored(seeded)
    plans = await _plans(seeded, recorder, "fetch", _EPOCHS)
    assert plans and all(plan_uses_index(plan, f"{_EPOCHS}_last_epoch") for plan in plans), [p.plan for p in plans]
    markers = await _plans(seeded, recorder, "fetch", "threetears_run_markers")
    assert markers, "the run markers of the changed scopes are read by their key"


async def test_a_restore_reads_a_stamped_table_a_bucket_at_a_time_on_its_own_tablet(seeded: _Seeded) -> None:
    """Flips if a restore's probe of a stamped table, or the read back of its rows since X, stops being 16 statements,
    one a bucket, each planned through the (bucket, epoch) index; the read back misses a row stamped at X or later; or,
    on YugabyteDB, the index's 16 buckets stop landing on 16 tablets of their own (range-sharded, split at every
    bucket)."""
    tables = [
        table
        for table in await restored_tables(seeded.conn)
        if table.schema == seeded.schema and isinstance(table, StampedTable)
    ]
    assert [table.table for table in tables] == [_STAMPED_TABLE], tables
    restore, read_back, rows, took, changes = await _streamed(seeded, tables)
    relation = _relation(_STAMPED_TABLE)
    index = bucket_epoch_index_name(_STAMPED_TABLE)
    for recorder in (restore, read_back):
        copies = [args for sent, query, args in recorder.sent if sent == "fetch" and relation in query]
        assert len(copies) == RESTORE_BUCKETS == 16, "one statement a bucket"
        assert sorted(args[0] for args in copies) == list(range(RESTORE_BUCKETS)), copies
        plans = await _plans(seeded, recorder, "fetch", relation)
        assert len(plans) == 16 and all(plan_uses_index(plan, index) for plan in plans), [plan.plan for plan in plans]
    assert rows == _STAMPED_RECENT, "every row stamped at X or later"
    held = await seeded.conn.fetchval(f"SELECT count(DISTINCT {BUCKET_COLUMN}) FROM {_STAMPED_TABLE}")  # noqa: S608
    assert held == RESTORE_BUCKETS, "the key's hash spreads the rows over every bucket"
    tablets = "not YugabyteDB"
    if seeded.yugabyte:
        properties = await seeded.conn.fetchrow(
            "SELECT num_tablets, num_hash_key_columns FROM yb_table_properties($1::regclass)",
            f"{seeded.schema}.{index}",
        )
        assert properties is not None
        assert properties["num_tablets"] == RESTORE_BUCKETS and properties["num_hash_key_columns"] == 0, properties
        # every bucket's rows in a tablet of their own: the tablets' bounds, read from the node that holds them
        bounds = await seeded.conn.fetch(
            "SELECT partition_key_start, partition_key_end FROM yb_local_tablets "
            "WHERE namespace_name = current_database() AND table_name = $1 ORDER BY partition_key_start NULLS FIRST",
            index,
        )
        assert len(bounds) == RESTORE_BUCKETS, bounds
        tablets = f"{properties['num_tablets']} tablets, range-sharded, bounds {[row[0] for row in bounds]}"
    print(  # noqa: T201 -- the measure the brief asks for, read in the run's output
        f"stamped restore: {len(copies)} bucket probes and reads back each, {rows} rows, {changes} changes, "
        f"{took * 1000:.1f} ms, of it the database {(restore.seconds + read_back.seconds) * 1000:.1f} ms; index "
        f"{index}: {tablets}; plans: "
        f"{[(plan.plan.get('Node Type'), plan.plan.get('Index Name'), plan.rows_scanned) for plan in plans]}"
    )
