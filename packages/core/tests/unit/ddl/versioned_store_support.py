"""a store of versioned tables on a mock connection, as the append-only and run-marker tests build one. A support module
under plain names: ``test_run_marker_write_version`` builds its store as ``test_append_only_writes`` does, and imports
the helpers from here, never from another test module."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections.schema_backed import TableSchema


def held(conn: MagicMock) -> MagicMock:
    """``conn``, with a transaction a CallerTransaction opens on it: a versioned table's write joins one, which touches
    the scopes its rows name before its COMMIT (refused on a connection none holds).

    :param conn: the mock connection
    :ptype conn: MagicMock
    :return: it
    :rtype: MagicMock
    """
    opened = MagicMock()
    opened.__aenter__ = AsyncMock(return_value=None)
    opened.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=opened)
    return conn


def store_of(*schemas: TableSchema, pool: Any = None) -> SqlL3Backend:
    """a SQL store on ``pool`` (a mock by default) with each of ``schemas`` registered.

    :param schemas: the tables it serves
    :ptype schemas: TableSchema
    :param pool: its pool
    :ptype pool: Any
    :return: the store
    :rtype: SqlL3Backend
    """
    store = SqlL3Backend(pool or MagicMock())
    for schema in schemas:
        store.register_schema(schema.name, schema)
    return store
