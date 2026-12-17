"""integration: the knowledge tables, switched on, pass the migration run's epoch refusal once migrated.

Since H-8 a migration run refuses a switched-on table that carries no ``epoch BIGINT NOT NULL`` or whose restore index
carries no restore declaration (:func:`threetears.core.data.migrations.epoch_refusals.switched_tables_without_epoch`,
over :func:`threetears.core.ddl.epoch_catalog.refuse_tables_without_epoch`). ``concepts`` and ``playbook_entries``
declare a write generation, and the hub's run marks them switched on, so one without its declaration refuses the hub's
migration at deploy. Their DDL is the hub's; what this package owns is the migration step that stamps them
(:func:`~threetears.agent.knowledge.stamp_tables.knowledge_tables_carry_their_epoch`, hub v192) and their declaration
(each schema's ``create_statements``, as a fresh table is made). Both are held here to the run's own refusal, on the
session's ``db_container``, a schema of its own.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
from sqlalchemy import MetaData
from sqlalchemy.schema import CreateTable

from packages.core.tests.dialect_support import pg_dialect
from threetears.agent.knowledge.collections import ConceptCollection, PlaybookEntryCollection
from threetears.agent.knowledge.stamp_tables import STAMPED_TABLES, knowledge_tables_carry_their_epoch
from threetears.core.data.migrations.epoch_refusals import switched_tables_without_epoch

pytestmark = pytest.mark.integration

#: the knowledge tables that declare a write generation: the ones a run switches on
_SWITCHED = tuple(
    sorted(
        collection.schema.name
        for collection in (ConceptCollection, PlaybookEntryCollection)
        if collection.schema.write_generation is not None
    )
)


class _Store:
    """the migration runner's store over one connection."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def execute(self, sql: str, *args: Any) -> str:
        return str(await self._conn.execute(sql, *args))

    async def query(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in await self._conn.fetch(sql, *args)]


@pytest.fixture
async def conn(db_container: str) -> AsyncIterator[asyncpg.Connection]:
    """a connection on a fresh schema of its own, dropped after."""
    schema = f"knowepoch_{uuid.uuid4().hex[:12]}"
    connection = await asyncpg.connect(db_container)
    try:
        await connection.execute(f'CREATE SCHEMA "{schema}"')
        await connection.execute(f'SET search_path TO "{schema}"')
        yield connection
    finally:
        await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await connection.close()


def test_every_switched_on_knowledge_table_is_one_the_migration_stamps() -> None:
    assert _SWITCHED == ("concepts", "playbook_entries")
    assert sorted(table.name for table in STAMPED_TABLES) == list(_SWITCHED)


async def test_the_tables_the_hubs_migration_stamps_pass_the_runs_refusal(conn: asyncpg.Connection) -> None:
    # the tables as their columns are declared, without the restore index or its declaration: the run refuses them
    dialect = pg_dialect()
    for collection in (PlaybookEntryCollection, ConceptCollection):
        table = collection.schema.to_sqlalchemy_table(MetaData())
        await conn.execute(str(CreateTable(table).compile(dialect=dialect)))
    with pytest.raises(RuntimeError, match="carry no epoch"):
        await switched_tables_without_epoch(_Store(conn), _SWITCHED)
    await knowledge_tables_carry_their_epoch(_Store(conn))
    assert await switched_tables_without_epoch(_Store(conn), _SWITCHED) == frozenset()


async def test_the_tables_made_from_their_declaration_pass_the_runs_refusal(conn: asyncpg.Connection) -> None:
    for collection in (PlaybookEntryCollection, ConceptCollection):
        for statement in collection.schema.create_statements(yugabyte=False):
            await conn.execute(statement)
    assert await switched_tables_without_epoch(_Store(conn), _SWITCHED) == frozenset()
