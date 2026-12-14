"""Integration: an operator's reset of a versioned table is stamped, and a withheld state's doubt read stays keyed.

The owner's ruling of 2026-12-14 (``diagnosis-reset-leaves-states-withheld``, option B): an operator's ``TRUNCATE`` (or
a table the hub created or recreated) writes its reset marker stamped ``OPERATOR_RESET_VERSION`` where the run-marker
table holds the write-version column, unstamped where it does not, through the catalog read
``record_table_reset`` makes; and the writer's read of a withheld state's markers (``delta_fold._newest_unstamped``)
leaves out every unstamped clear older than that reset. On PostgreSQL and YugabyteDB alike: the catalog read answers,
the marker is written as the ruling says, and the markers' read is one statement planned through the run-marker
table's key, seeded past where the planner would rather scan.

Against the session ``db_container``: PostgreSQL in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest

from threetears.core.collections.delta_fold import _newest_unstamped
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.ddl.run_markers import (
    RUN_MARKERS_TABLE,
    TABLE_RESET_SCOPE,
    record_table_reset,
    run_marker_insert_sql,
    table_reset_marker_sql,
)
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.testing.plans import explain_statement, on_yugabyte, plan_uses_index
from threetears.interfaces.keyed.keys import OPERATOR_RESET_VERSION

pytestmark = pytest.mark.integration

_NAME = "operator_reset_live"

_TABLE = TableSchema(
    name=_NAME,
    primary_key=("state", "geo_id"),
    columns=[
        Column("state", STRING_TYPE),
        Column("geo_id", BIGINT_TYPE),
        Column("votes", BIGINT_TYPE, nullable=True),
        Column("source_version", BIGINT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

#: an epoch's wall part far from 0
_BASE = 1_000_000 << 15
#: states and run markers a state seeded beside IL's, so a read that is no keyed read would be seen in the plan
_STATES = 200
_MARKERS = 50


class _Reader:
    """the connection the writer's reads run on, keeping each statement and its parameters."""

    def __init__(self, conn: asyncpg.Connection, yugabyte: bool) -> None:
        self._conn = conn
        self._yugabyte = yugabyte
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def answers_from_yugabyte(self) -> bool:
        return self._yugabyte

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        self.sent.append((query, params))
        return [dict(row) for row in await self._conn.fetch(query, *params)]


class _Schemas:
    """the schemas a test made, each dropped after it."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self.conn = conn
        self.made: list[str] = []

    async def make(self, *, expanded: bool) -> str:
        """a schema holding the table and its run-marker table (``expanded``: with the write-version column, else as a
        migration before the expand step made it), the search path set to it."""
        schema = f"opreset_{uuid.uuid4().hex[:8]}"
        self.made.append(schema)
        yugabyte = await on_yugabyte(self.conn)
        await self.conn.execute(f"CREATE SCHEMA {schema}")
        await self.conn.execute(f"SET search_path = {schema}")
        for statement in _TABLE.create_statements(yugabyte=yugabyte):
            await self.conn.execute(statement)
        if expanded:
            for statement in RUN_MARKERS_SCHEMA.create_statements(yugabyte=yugabyte):
                await self.conn.execute(statement)
        else:
            await self.conn.execute(
                f"CREATE TABLE {RUN_MARKERS_TABLE} (table_name TEXT NOT NULL, scope TEXT NOT NULL, "
                "prefix TEXT NOT NULL, epoch BIGINT NOT NULL, PRIMARY KEY (table_name, scope, prefix, epoch))"
            )
        return schema


@pytest.fixture
async def schemas(db_container: str) -> AsyncIterator[_Schemas]:
    held = await asyncpg.connect(db_container, command_timeout=600)
    made = _Schemas(held)
    try:
        yield made
    finally:
        for schema in made.made:
            await held.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await held.close()


async def _markers(conn: asyncpg.Connection) -> list[tuple[str, int, int | None]]:
    rows = await conn.fetch(
        f"SELECT scope, epoch, source_version FROM {RUN_MARKERS_TABLE} WHERE table_name = $1 AND scope = $2 "
        "ORDER BY epoch",
        _NAME,
        TABLE_RESET_SCOPE,
    )
    return [(str(row["scope"]), int(row["epoch"]), row["source_version"]) for row in rows]


async def test_an_operator_s_reset_is_stamped_and_ends_the_doubt_of_older_clears(schemas: _Schemas) -> None:
    """Flips if the catalog read does not answer the write-version column on this engine (the marker then unstamped:
    every withheld state doubted), if the marker is stamped other than OPERATOR_RESET_VERSION, if an unstamped clear
    older than it still answers as the state's doubt, if one newer than it does not, or if the markers' read is more
    than one statement through the run-marker table's key."""
    schema = await schemas.make(expanded=True)
    conn = schemas.conn
    yugabyte = await on_yugabyte(conn)
    await conn.execute(
        f"INSERT INTO {_NAME} (state, geo_id, votes, source_version, epoch, gone) "
        "SELECT 'IL', g, 1, 1, $1::bigint, false FROM generate_series(0, 99) g",
        _BASE + 1,
    )
    marker = run_marker_insert_sql(["text"], 0)
    # every other state's run markers beside IL's, one statement (a one-column prefix's text is the scope's own): a
    # read that is no keyed read would show in the plan
    await conn.execute(
        f"INSERT INTO {RUN_MARKERS_TABLE} (table_name, scope, prefix, epoch) "
        "SELECT $1, 'S' || lpad((g / $2)::text, 3, '0'), 'S' || lpad((g / $2)::text, 3, '0'), $3::bigint + g % $2 "
        "FROM generate_series(0, $4 - 1) g",
        _NAME,
        _MARKERS,
        _BASE + 2,
        _STATES * _MARKERS,
    )
    # a dead write's clear of IL with no write version, before the operator's reset
    await conn.execute(marker, _NAME, _BASE + 5, "IL")
    await conn.execute("ANALYZE " + RUN_MARKERS_TABLE)

    reader = _Reader(conn, yugabyte)
    assert await _newest_unstamped(reader, _NAME, None, "IL") == _BASE + 5, "the clear before any reset"

    assert await record_table_reset(conn, f"{schema}.{_NAME}", _BASE + 1_000)
    await conn.execute(f"TRUNCATE TABLE {schema}.{_NAME}")
    assert await _markers(conn) == [(TABLE_RESET_SCOPE, _BASE + 1_000, OPERATOR_RESET_VERSION)]

    reader = _Reader(conn, yugabyte)
    assert await _newest_unstamped(reader, _NAME, None, "IL") is None, "a clear older than the reset still doubts"
    assert len(reader.sent) == 1, "the markers' read is more than one statement"
    sql, params = reader.sent[0]
    plan = await explain_statement(conn, sql, *params)
    assert plan_uses_index(plan, f"{RUN_MARKERS_TABLE}_pkey"), f"the markers' read is no keyed read: {plan}"

    # a dead write's clear with no write version after the reset doubts as ever
    await conn.execute(marker, _NAME, _BASE + 2_000, "IL")
    await conn.execute(table_reset_marker_sql(), _NAME, _BASE + 1_500)
    assert await _newest_unstamped(_Reader(conn, yugabyte), _NAME, None, "IL") == _BASE + 2_000


async def test_an_operator_s_reset_is_unstamped_where_the_expand_step_has_not_run(schemas: _Schemas) -> None:
    """Flips if an operator's reset names the write-version column on a run-marker table the expand step has not
    reached (the reset would then fail before its TRUNCATE)."""
    schema = await schemas.make(expanded=False)
    conn = schemas.conn
    assert await record_table_reset(conn, f"{schema}.{_NAME}", _BASE + 1_000)
    rows = await conn.fetch(f"SELECT scope, epoch FROM {RUN_MARKERS_TABLE} WHERE table_name = $1", _NAME)
    assert [(str(row["scope"]), int(row["epoch"])) for row in rows] == [(TABLE_RESET_SCOPE, _BASE + 1_000)]
