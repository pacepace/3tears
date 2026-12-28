"""``SqlL3Backend`` over a real Postgres keeps the filtered contracts (``tests/filtered_contract.py``).

The same classes the SQLite store runs in the unit suite (``tests/unit/backends/test_sqlite_filtered_contract.py``).
The tables, and their declared indexes, are created from the contract's schemas through SQLAlchemy's Postgres DDL,
in a schema of the test's own.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any, cast

import asyncpg
import pytest
from sqlalchemy import MetaData
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from packages.core.tests.filtered_contract import (
    FILTERED_SCHEMAS,
    NEAREST_SCHEMAS,
    FilteredDeleteContract,
    FilteredDeletePages,
    FilteredReadContract,
    NearestReadContract,
)
from threetears.core.backends import SqlL3Backend, l3_store
from threetears.core.backends.protocol import L3_RAIL_ROW_CAP

pytestmark = pytest.mark.integration

#: every table of the contracts, each named once
_SCHEMAS = tuple({schema.name: schema for schema in (*FILTERED_SCHEMAS, *NEAREST_SCHEMAS)}.values())


@pytest.fixture
async def store(db_container: str) -> AsyncIterator[SqlL3Backend]:
    """a store over a pool whose connections search a fresh schema holding the contract's empty tables."""
    schema_name = f"flt_{uuid.uuid4().hex[:12]}"
    metadata = MetaData()
    dialect = cast(Any, postgresql).dialect()
    ddl: list[str] = []
    for schema in _SCHEMAS:
        table = schema.to_sqlalchemy_table(metadata)
        ddl.append(str(CreateTable(table).compile(dialect=dialect)))
        # a vector index is declared, which the store asks of a nearest read, and not created: its method is the
        # engine's own (hnsw, ybhnsw), and over a handful of rows every engine compares each one
        ddl.extend(
            str(CreateIndex(index).compile(dialect=dialect))
            for index in table.indexes
            if index.dialect_options["postgresql"]["using"] is None
        )

    admin = await asyncpg.connect(db_container)
    try:
        # the vector type lives in public, where the store's statements name it
        await admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
        await admin.execute(f"CREATE SCHEMA {schema_name}")
        await admin.execute(f"SET search_path TO {schema_name}, public")
        for statement in ddl:
            await admin.execute(statement)
    finally:
        await admin.close()
    try:
        async with l3_store(db_container, server_settings={"search_path": schema_name}) as backend:
            assert isinstance(backend, SqlL3Backend)
            for schema in _SCHEMAS:
                backend.register_schema(schema.name, schema)
            yield backend
    finally:
        admin = await asyncpg.connect(db_container)
        try:
            await admin.execute(f"DROP SCHEMA {schema_name} CASCADE")
        finally:
            await admin.close()


class TestTheSqlStoreReadsByAFilter(FilteredReadContract):
    """the filtered read, on Postgres."""


class TestTheSqlStoreDeletesByAFilter(FilteredDeleteContract):
    """the filtered delete, on Postgres."""


class TestTheSqlStoreHoldsAPageOfWhatItDeletes(FilteredDeletePages):
    """the filtered delete's pages, on Postgres over a direct pool: one key under the rail's row cap a read."""

    page = L3_RAIL_ROW_CAP - 1


class TestTheSqlStoreReadsTheNearestRows(NearestReadContract):
    """the nearest-vector read, on Postgres."""
