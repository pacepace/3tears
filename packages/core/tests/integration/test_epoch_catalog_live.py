"""Integration: the catalog counts a table as carrying an epoch only when its restore index carries the restore
declaration (``threetears.core.ddl.epoch_catalog.tables_carrying_epoch``).

What the unit tests cannot prove: that the one catalog statement runs on the engine and tells a restore-declared table
from bookkeeping tables that merely hold an ``epoch BIGINT NOT NULL`` column. ``scope_epochs`` and the run-marker table
carry such a column but no restore declaration; counted, the hub's broker wrote a change-log record per commit to them
that no reader reads, and the keeper logged each as a record a restore could not put back (H-8).

Against the session ``db_container``: Postgres in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import asyncpg
import pytest
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.collections.schema_backed import STRING_TYPE, Column, TableSchema
from threetears.core.collections.scope_epochs import SCOPE_EPOCHS_TABLE, scope_epochs_schema
from threetears.core.ddl.epoch_catalog import tables_carrying_epoch
from threetears.core.ddl.row_epoch import ROW_STAMPED
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.testing.plans import on_yugabyte

pytestmark = pytest.mark.integration

_TABLE = "ec_widgets"

#: a stamped table: its (bucket, epoch) restore index carries the restore declaration
_WIDGETS = TableSchema(
    name=_TABLE,
    primary_key="id",
    columns=[Column("id", STRING_TYPE), Column("office", STRING_TYPE)],
    row_epoch=ROW_STAMPED,
    l1_eviction=TEST_L1_TABLE,
)


@dataclass
class _Held:
    pool: asyncpg.Pool
    schema: str


@pytest.fixture
async def held(db_container: str) -> AsyncIterator[_Held]:
    schema = f"epoch_catalog_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(db_container)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
    finally:
        await admin.close()
    pool = await asyncpg.create_pool(db_container, min_size=1, max_size=2, server_settings={"search_path": schema})
    assert pool is not None
    try:
        async with pool.acquire() as conn:
            yugabyte = await on_yugabyte(conn)
        for table in (_WIDGETS, scope_epochs_schema(), RUN_MARKERS_SCHEMA):
            for statement in table.create_statements(yugabyte=yugabyte):
                await pool.execute(statement)
        yield _Held(pool=pool, schema=schema)
    finally:
        await pool.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await pool.close()


async def test_only_a_restore_declared_table_is_counted_never_scope_epochs_or_run_markers(held: _Held) -> None:
    """Flips if a table is counted for its ``epoch BIGINT NOT NULL`` column alone: ``scope_epochs`` and the run-marker
    table carry one beside a restore-declared table, and only the declared one is counted."""
    names = [_TABLE, SCOPE_EPOCHS_TABLE, RUN_MARKERS_TABLE]
    held_epoch = await held.pool.fetch(
        "SELECT c.relname::text AS t FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname::text = $1 AND c.relname::text = ANY($2) "
        "AND a.attname = 'epoch' AND a.attnotnull AND a.atttypid = 'int8'::regtype",
        held.schema,
        names,
    )
    # the premise: every one of the three carries the column, so the count turns on the declaration alone
    assert sorted(str(row["t"]) for row in held_epoch) == sorted(names)
    assert await tables_carrying_epoch(held.pool, held.schema, names) == frozenset({_TABLE})
