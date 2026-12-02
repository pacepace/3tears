"""Integration: the empty probe of a versioned table (``keyed.empty_tables`` through ``counts._newest_exists``) stops
at the first live version on a real database, and never sorts or hashes the table.

WHY (reports, prod 2026-12-02): the probe read the table through ``newest_relation``'s ``DISTINCT ON (key) ... ORDER
BY key, epoch DESC`` with nothing pinned, a sort of every version before its ``LIMIT 1``: past the 5 s read deadline on
a 1.08M-row table, ten loads. The plan expected: the outer side reads versions in storage order, and each version read
names a key whose newest live version is sought by a ``LATERAL`` seek of the primary key ``(key..., epoch)`` (the key
pinned, ``NOT EXISTS`` a newer version, ``LIMIT 1``), the run markers judged by a ``LATERAL`` seek of their own key;
the outer ``LIMIT 1`` stops at the first key whose newest version is live. A sort or a hash of the table fails here.

WHY a seek from any version, not each version asked whether it is its key's newest (the anti-join this test first
held): a versioned table is appended to, so in storage order a key's older versions come first, and asked of each
version PostgreSQL's planner read every superseded version before the first newest one (160,002 rows for 20,000 keys
of 5 versions, 2026-12-02). Sought from the first version read, the probe read 11 rows on PostgreSQL and 7 on
YugabyteDB.

This test is the proof of the probe's declaration (``kind="probe"`` in ``_newest_exists``, Pace 2026-12-02, "declare
it"): the no-whole-reads gate cannot bound a read that steps past gone rows, so this plan, on both engines, is its bound.

Against the session ``db_container``: Postgres in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any

import asyncpg
import pytest

from threetears.core.collections.asyncpg_init import init_connection
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.keyed import empty_tables
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.testing.plans import PlanRecorder, on_yugabyte

pytestmark = pytest.mark.integration

_RESULTS = TableSchema(
    name="ep_plan_results",
    primary_key=("state", "id"),
    columns=[Column("state", STRING_TYPE), Column("id", INT_TYPE), Column("v", INT_TYPE)],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

#: keys, and versions a key: 100,000 versions, enough that a sort or a hash of the table shows in the plan
_KEYS = 20_000
_VERSIONS = 5

#: the most rows the probe may read: the first versions in storage order and a seek of each one's newer versions
_PROBE_ROWS = 1_000


@pytest.fixture
async def pool(db_container: str) -> AsyncIterator[asyncpg.Pool]:
    schema = f"empty_probe_{uuid.uuid4().hex[:8]}"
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
        for table in (_RESULTS, RUN_MARKERS_SCHEMA):
            for statement in table.create_statements(yugabyte=yugabyte):
                await made.execute(statement)
        # every key's versions, the newest live: a probe that stops at the first live version reads a handful
        await made.execute(
            f'INSERT INTO "{_RESULTS.name}" (state, id, v, epoch, gone) '
            f"SELECT 'CA', k, k * 10 + e, e, false FROM generate_series(1, {_KEYS}) AS k, "
            f"generate_series(1, {_VERSIONS}) AS e"
        )
        await made.execute(f'ANALYZE "{_RESULTS.name}"')
        yield made
    finally:
        await made.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await made.close()


def _nodes(plan: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)


async def test_the_empty_probe_stops_at_the_first_live_version_and_never_sorts_or_hashes_the_table(
    pool: asyncpg.Pool,
) -> None:
    """Flips if the probe's plan (``_newest_exists``, through ``empty_tables``) sorts the table (``Sort``, the old
    ``DISTINCT ON``), hashes it (a hash anti-join over every version), or reads more than a handful of rows to answer."""
    async with pool.acquire() as conn:
        checked = PlanRecorder(conn)
        assert await empty_tables(checked, [_RESULTS.name]) == []
    [statement] = checked.plans
    kinds = [str(node.get("Node Type")) for node in _nodes(statement.plan)]
    assert "Sort" not in kinds and "Incremental Sort" not in kinds, (kinds, statement.sql)
    assert "Hash" not in kinds and "Hash Join" not in kinds, (kinds, statement.sql)
    assert statement.rows_scanned <= _PROBE_ROWS, (statement.rows_scanned, kinds)
