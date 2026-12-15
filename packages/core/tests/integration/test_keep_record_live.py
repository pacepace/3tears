"""Integration: a state's read of the keep decisions record touches only its own ``(state, tbl)`` prefix at night
size, on a real database.

Run 18 held 538,566 decisions at rest for the six feeds. This seeds 540,000 (6 tables, 50 states, 30 groups, 60 runs
a group), reads one state's decisions of one table (1,800 rows) through :func:`~threetears.core.collections.
keep_record.read_decisions`, and counts the rows each of its statements read (``EXPLAIN ANALYZE``, both engines'
counts, :mod:`threetears.core.testing.plans`). A read that scanned the table, or another state's or table's rows,
reads hundreds of times more.

Against the session ``db_container``: Postgres in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest

from threetears.core.collections.asyncpg_init import init_connection
from threetears.core.collections.keep_record import KeepRecord, keep_cover_schema, keep_decisions_schema, read_decisions
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.testing.plans import PlanRecorder, on_yugabyte

pytestmark = pytest.mark.integration

_DECISIONS = keep_decisions_schema("krl_keep_decisions", epochs="krl_scope_epochs", scope_prefix="lsf:")
_COVER = keep_cover_schema("krl_keep_cover", epochs="krl_scope_epochs")

_RECORD = KeepRecord(decisions=_DECISIONS.name, cover=_COVER.name, fill_command="fill {table} {state}")

#: the seeded record: 6 x 50 x 30 x 60 = 540,000 decisions, run 18's 538,566 rounded up
_TABLES = 6
_STATES = 50
_GROUPS = 30
_RUNS = 60

#: one (state, tbl) prefix's decisions
_PREFIX_ROWS = _GROUPS * _RUNS

#: the most rows the read may touch: its prefix's versions, with room for the pages' overlap at their edges and the
#: run markers' probes; a scan of the table reads 540,000
_MOST_READ = int(_PREFIX_ROWS * 1.2) + 200


@pytest.fixture
async def pool(db_container: str) -> AsyncIterator[asyncpg.Pool]:
    schema = f"keep_record_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(db_container)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
    finally:
        await admin.close()
    made = await asyncpg.create_pool(
        db_container, min_size=1, max_size=2, init=init_connection, server_settings={"search_path": schema}
    )
    assert made is not None
    try:
        async with made.acquire() as conn:
            yugabyte = await on_yugabyte(conn)
        for table in (_DECISIONS, _COVER, RUN_MARKERS_SCHEMA):
            for statement in table.create_statements(yugabyte=yugabyte):
                await made.execute(statement)
        await made.execute(
            f'INSERT INTO "{_DECISIONS.name}" (state, tbl, grp, model, rule, instant, run_id, kept, rule_version, '
            "decided_by, epoch, gone) "
            "SELECT 's' || lpad(s::text, 2, '0'), 't' || t, 'g' || lpad(g::text, 2, '0'), 'm1', 1, "
            "1762300800000000 + r::bigint * 60000000, r, r % 4 = 0, 1, 'load:1', 1, false "
            f"FROM generate_series(1, {_STATES}) AS s, generate_series(1, {_TABLES}) AS t, "
            f"generate_series(1, {_GROUPS}) AS g, generate_series(1, {_RUNS}) AS r"
        )
        await made.execute(f'ANALYZE "{_DECISIONS.name}"')
        yield made
    finally:
        await made.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await made.close()


async def test_reads_by_key_at_night_size(pool: asyncpg.Pool) -> None:
    """Flips if one state's read of one table's decisions answers any row outside its ``(state, tbl)`` prefix, or its
    statements read more than that prefix's rows (a scan of the 540,000)."""
    async with pool.acquire() as conn:
        checked = PlanRecorder(conn)
        read = await read_decisions(checked, _RECORD, "t3", "s07")
    assert read.num_rows == _PREFIX_ROWS
    assert set(read.column("state").to_pylist()) == {"s07"}
    assert set(read.column("tbl").to_pylist()) == {"t3"}
    plans = [plan for plan in checked.plans if _DECISIONS.name in plan.sql]
    assert plans
    touched = sum(plan.rows_scanned for plan in plans)
    assert touched <= _MOST_READ, (touched, [plan.sql for plan in plans])
