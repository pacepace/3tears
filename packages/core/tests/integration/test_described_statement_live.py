"""live: a statement described by the database, then run through the connection's own methods, on a real server.

Against the session ``db_container``: PostgreSQL in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``
(``THREETEARS_TEST_ENGINE=yugabyte``). The no-database proof of the same (round trips, hook order, failure and
cancellation) is ``tests/unit/utils/test_described_statement.py``; this one holds what only a server answers:

- the Describe's own parameter types: ``$1`` alone is ``text``, ``$1::jsonb`` is ``jsonb``, ``$1::text::jsonb`` is
  ``text``, and a jsonb column bound bare is ``jsonb``;
- a write described then run outside a transaction lands, and the writer ledger holds it as through ``execute``;
- with the statement cache off no named statement is left on the server; with it on, as many as ``execute`` leaves.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import asyncpg
import pytest

from threetears.core.utils import (
    WriteLedger,
    describe_statement,
    session_settings_connection_class,
    write_ledger_connection_class,
)

pytestmark = pytest.mark.integration

_TEXT, _JSONB = 25, 3802


class _RecordingLedger(WriteLedger):
    """the writer ledger, recording each begin and end it is asked."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, int]] = []

    def begin(self) -> int:
        token = super().begin()
        self.calls.append(("begin", token))
        return token

    def end(self, token: int) -> None:
        self.calls.append(("end", token))
        super().end(token)


@dataclass
class _Db:
    dsn: str
    schema: str
    ledger: _RecordingLedger

    async def connect(self, *, statement_cache_size: int = 0) -> asyncpg.Connection:
        """one connection of the hub L3 pool's class (write ledger over session settings).

        :param statement_cache_size: asyncpg's statement cache size (the hub's is 0)
        :ptype statement_cache_size: int
        :return: the connection
        :rtype: asyncpg.Connection
        """
        conn: asyncpg.Connection = await asyncpg.connect(
            self.dsn,
            statement_cache_size=statement_cache_size,
            server_settings={"search_path": self.schema},
            connection_class=write_ledger_connection_class(
                session_settings_connection_class(search_path=self.schema), ledger=self.ledger
            ),
        )
        return conn


@pytest.fixture
async def db(db_container: str) -> AsyncIterator[_Db]:
    schema = f"described_{uuid.uuid4().hex[:12]}"
    setup = await asyncpg.connect(db_container)
    try:
        await setup.execute(f"CREATE SCHEMA {schema}")
        await setup.execute(f"CREATE TABLE {schema}.docs (id TEXT PRIMARY KEY, doc JSONB NOT NULL)")
        yield _Db(dsn=db_container, schema=schema, ledger=_RecordingLedger())
    finally:
        await setup.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await setup.close()


async def _named_statements(conn: asyncpg.Connection) -> int:
    count: int = await conn.fetchval("SELECT count(*) FROM pg_prepared_statements")
    return count


async def test_the_describe_reports_each_parameter_s_type(db: _Db) -> None:
    conn = await db.connect()
    try:
        cases = {
            "SELECT $1": [_TEXT],
            "SELECT $1::jsonb": [_JSONB],
            "SELECT $1::text::jsonb": [_TEXT],
            "INSERT INTO docs (id, doc) VALUES ($1, $2)": [_TEXT, _JSONB],
        }
        for query, oids in cases.items():
            described = await describe_statement(conn, query)
            assert [kind.oid for kind in described.parameter_types] == oids, query
    finally:
        await conn.close()


async def test_a_write_outside_a_transaction_lands_and_is_in_the_ledger(db: _Db) -> None:
    """Flips if a described write with no transaction goes past the ledger (asyncpg's PreparedStatement did)."""
    conn = await db.connect()
    try:
        doc = json.dumps({"at": "2026-12-03T10:00:00+00:00", "raw": "\\x6869"})
        before = len(db.ledger.calls)
        described = await describe_statement(conn, "INSERT INTO docs (id, doc) VALUES ($1, $2)")
        assert await described.execute("a", doc) == "INSERT 0 1"
        written = db.ledger.calls[before:]
        assert [call for call, _ in written] == ["begin", "end"]
        assert written[0][1] == written[1][1]
        assert db.ledger.open_writes == 0
        stored = await conn.fetchval("SELECT doc::text FROM docs WHERE id = $1", "a")
        assert json.loads(stored) == json.loads(doc)
        assert await _named_statements(conn) == 0
    finally:
        await conn.close()


async def test_reads_answer_as_the_connection_s_own(db: _Db) -> None:
    conn = await db.connect()
    try:
        await conn.execute("INSERT INTO docs (id, doc) VALUES ($1, $2)", "b", json.dumps({"n": 1}))
        query = "SELECT id, doc::text AS doc FROM docs WHERE doc @> $1"
        described = await describe_statement(conn, query)
        assert [kind.oid for kind in described.parameter_types] == [_JSONB]
        probe = json.dumps({"n": 1})
        assert [tuple(row) for row in await described.fetch(probe)] == [
            tuple(row) for row in await conn.fetch(query, probe)
        ]
        assert tuple(await described.fetchrow(probe) or ()) == tuple(await conn.fetchrow(query, probe) or ())
        assert await _named_statements(conn) == 0
    finally:
        await conn.close()


async def test_with_the_cache_on_it_leaves_what_execute_leaves(db: _Db) -> None:
    query = "INSERT INTO docs (id, doc) VALUES ($1, $2) ON CONFLICT (id) DO NOTHING"
    direct = await db.connect(statement_cache_size=100)
    described_on = await db.connect(statement_cache_size=100)
    try:
        for key in ("c", "d"):
            await direct.execute(query, key, "{}")
            described = await describe_statement(described_on, query)
            await described.execute(key, "{}")
        assert await _named_statements(described_on) == await _named_statements(direct)
    finally:
        await direct.close()
        await described_on.close()
