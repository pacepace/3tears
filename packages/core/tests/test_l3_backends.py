"""L3 backend protocols: conformance + SqlL3Backend SQL generation + a non-SQL DurableStore.

Proves the L3 tier is genuinely two-layered and storage-agnostic:
- ``NatsProxyL3Backend`` and ``SqlL3Backend`` conform to the raw-SQL ``L3Backend``.
- ``SqlL3Backend`` ALSO conforms to the structured ``DurableStore`` and generates the
  expected parameterized SQL for fetch_one / upsert / delete / scan.
- a **non-SQL** in-memory ``DurableStore`` (the shape the git store's ``GitDurableStore`` takes) conforms
  to ``DurableStore`` and round-trips — no SQL anywhere. This is the seam that makes a
  git working tree a first-class L3 backend.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from threetears.core.backends import (
    DurableStore,
    L3Backend,
    NatsProxyL3Backend,
    SqlL3Backend,
    bound_request_connection,
    RowcountUnreadableError,
    parse_rowcount,
)
from threetears.core.collections.schema_backed import STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import ROW_STAMPED
from threetears.core.exceptions import DataLayerUnavailableError
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.utils import retry_serialization_conflicts


#: a registered table for the scan tests: a scan reads only a table whose key the store knows
_WIDGETS = TableSchema(
    name="widgets",
    primary_key="id",
    columns=[Column("id", STRING_TYPE), Column("kind", STRING_TYPE)],
    l1_eviction=TEST_L1_TABLE,
)


class _RecordingPool:
    """An asyncpg-pool stand-in that records every (sql, params) and returns canned rows."""

    def __init__(self, fetchrow_result: dict[str, Any] | None = None, rows: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self._fetchrow_result = fetchrow_result
        self._rows = rows or []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return self._rows

    async def fetchrow(self, query: str, *params: Any) -> dict[str, Any] | None:
        self.calls.append((query, params))
        return self._fetchrow_result

    async def execute(self, query: str, *params: Any) -> str:
        self.calls.append((query, params))
        return "UPDATE 1"


def test_sql_l3_backend_conforms_to_both_protocols() -> None:
    backend = SqlL3Backend(_RecordingPool())
    assert isinstance(backend, L3Backend)
    assert isinstance(backend, DurableStore)


def test_nats_proxy_conforms_to_l3backend() -> None:
    # structural conformance — the raw-SQL transport surface is present on the class.
    # (isinstance against the runtime_checkable protocol needs a live instance, which
    # NatsProxyL3Backend cannot build without a NATS client; the method surface is the
    # contract the protocol asserts.)
    assert all(
        hasattr(NatsProxyL3Backend, m)
        for m in ("fetch", "fetchrow", "execute", "execute_batch", "acquire", "transaction")
    )


#: sentinel standing in for a NatsProxy ``customer_scope`` (an RBAC extension the generic
#: SqlL3Backend stays ignorant of -- it forwards it as an opaque kwarg).
_CUSTOMER_SCOPE = object()


class _ScopeAwarePool:
    """A NatsProxy-shaped transport: declares ``accepts_scoped_reads`` and records the
    ``namespace`` + extra kwargs (``customer_scope``) each raw-SQL method receives."""

    accepts_scoped_reads = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def fetch(
        self, query: str, *params: Any, namespace: str | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, {"namespace": namespace, **kwargs}))
        return []

    async def fetchrow(
        self, query: str, *params: Any, namespace: str | None = None, **kwargs: Any
    ) -> dict[str, Any] | None:
        self.calls.append((query, {"namespace": namespace, **kwargs}))
        return None

    async def fetchval(self, query: str, *params: Any, namespace: str | None = None, **kwargs: Any) -> Any:
        self.calls.append((query, {"namespace": namespace, **kwargs}))
        return None

    async def execute(self, query: str, *params: Any, namespace: str | None = None, **kwargs: Any) -> str:
        self.calls.append((query, {"namespace": namespace, **kwargs}))
        return "UPDATE 1"


class _BareScopelessPool:
    """A bare asyncpg-shaped pool: NO capability marker, methods take only (query, *params).
    Forwarding ``namespace`` / ``customer_scope`` to it would raise ``TypeError``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return []

    async def fetchrow(self, query: str, *params: Any) -> dict[str, Any] | None:
        self.calls.append((query, params))
        return None

    async def fetchval(self, query: str, *params: Any) -> Any:
        self.calls.append((query, params))
        return None

    async def execute(self, query: str, *params: Any) -> str:
        self.calls.append((query, params))
        return "UPDATE 1"


@pytest.mark.asyncio
async def test_scope_aware_pool_receives_namespace_and_customer_scope() -> None:
    # a transport that declares ``accepts_scoped_reads`` gets ``namespace`` +
    # ``customer_scope`` forwarded through the wrapper on EVERY raw-SQL method.
    pool = _ScopeAwarePool()
    backend = SqlL3Backend(pool)

    await backend.fetch("SELECT 1", "p", namespace="ns1", customer_scope=_CUSTOMER_SCOPE)
    await backend.fetchrow("SELECT 2", namespace="ns2", customer_scope=_CUSTOMER_SCOPE)
    await backend.fetchval("SELECT 3", namespace="ns3", customer_scope=_CUSTOMER_SCOPE)
    await backend.execute("UPDATE t SET x=1", namespace="ns4", customer_scope=_CUSTOMER_SCOPE)

    assert [kw for _q, kw in pool.calls] == [
        {"namespace": "ns1", "customer_scope": _CUSTOMER_SCOPE},
        {"namespace": "ns2", "customer_scope": _CUSTOMER_SCOPE},
        {"namespace": "ns3", "customer_scope": _CUSTOMER_SCOPE},
        {"namespace": "ns4", "customer_scope": _CUSTOMER_SCOPE},
    ]


@pytest.mark.asyncio
async def test_bare_pool_drops_namespace_and_customer_scope_without_error() -> None:
    # a bare pool (no marker) never sees ``namespace`` / ``customer_scope``: the wrapper
    # drops them rather than passing kwargs the pool would reject. NO TypeError on any of
    # the four methods even though the bare pool takes only (query, *params).
    pool = _BareScopelessPool()
    backend = SqlL3Backend(pool)

    await backend.fetch("SELECT 1", "p", namespace="ns", customer_scope=_CUSTOMER_SCOPE)
    await backend.fetchrow("SELECT 2", namespace="ns", customer_scope=_CUSTOMER_SCOPE)
    await backend.fetchval("SELECT 3", namespace="ns", customer_scope=_CUSTOMER_SCOPE)
    await backend.execute("UPDATE t SET x=1", namespace="ns", customer_scope=_CUSTOMER_SCOPE)

    # only (query, params) reached the pool -- no namespace / customer_scope leaked.
    assert pool.calls == [
        ("SELECT 1", ("p",)),
        ("SELECT 2", ()),
        ("SELECT 3", ()),
        ("UPDATE t SET x=1", ()),
    ]


@pytest.mark.asyncio
async def test_magicmock_pool_is_not_treated_as_scope_aware() -> None:
    # a MagicMock auto-creates ``accepts_scoped_reads`` as a truthy mock object, so a
    # ``bool(getattr(...))`` capability sniff would wrongly flip scope-forwarding on and
    # push ``namespace=`` into a mock whose recorded signature rejects it. the identity
    # check (``is True``) treats only the literal marker as scope-aware, so a MagicMock
    # pool stays on the drop path. guards the whole mock-backed collection test surface.
    pool = MagicMock()
    pool.execute = AsyncMock(side_effect=lambda query, *params: "UPDATE 1")
    backend = SqlL3Backend(pool)

    result = await backend.execute("UPDATE t SET x=1", namespace="ns", customer_scope=_CUSTOMER_SCOPE)

    # the mock saw only (query, params): no namespace / customer_scope leaked through.
    assert result == "UPDATE 1"
    pool.execute.assert_awaited_once_with("UPDATE t SET x=1")


@pytest.mark.asyncio
async def test_sql_durable_store_generates_expected_sql() -> None:
    # fetch_one → SELECT every column WHERE pk, one row asked for (keyed.read_row's statement, read by fetch)
    pool = _RecordingPool(rows=[{"id": "e1", "name": "Alice"}])
    got = await SqlL3Backend(pool).fetch_one("widgets", {"id": "e1"})
    assert got == {"id": "e1", "name": "Alice"}
    sql, params = pool.calls[-1]
    assert sql == 'SELECT t.* FROM "widgets" AS t WHERE t."id" = $1 LIMIT 1'
    assert params == ("e1",)
    # no row under the key → None
    assert await SqlL3Backend(_RecordingPool()).fetch_one("widgets", {"id": "e2"}) is None

    # upsert (on_conflict=update) → INSERT … ON CONFLICT … DO UPDATE SET mutable=EXCLUDED
    pool = _RecordingPool()
    n = await SqlL3Backend(pool).upsert("widgets", {"id": "e1", "name": "Bob"}, pk=["id"])
    assert n == 1  # parse_rowcount("UPDATE 1")
    sql, params = pool.calls[-1]
    assert (
        sql
        == 'INSERT INTO "widgets" ("id", "name") VALUES ($1, $2) ON CONFLICT ("id") DO UPDATE SET "name" = EXCLUDED."name"'
    )
    assert params == ("e1", "Bob")

    # upsert with a CAS fence → UPDATE only, fenced on pk AND date_updated. a fence value
    # means the row was read as existing, so a row deleted since then is NOT re-inserted
    pool = _RecordingPool()
    ts = datetime(2026, 1, 1, tzinfo=UTC)
    await SqlL3Backend(pool).upsert("widgets", {"id": "e1", "date_updated": ts}, pk=["id"], cas=ts)
    sql, params = pool.calls[-1]
    assert sql == 'UPDATE "widgets" SET "date_updated" = $1 WHERE "id" = $2 AND "date_updated" = $3'
    assert "INSERT" not in sql
    assert params == (ts, "e1", ts)

    # delete → DELETE … WHERE pk (composite)
    pool = _RecordingPool()
    await SqlL3Backend(pool).delete("links", {"a": 1, "b": 2})
    sql, params = pool.calls[-1]
    assert sql == 'DELETE FROM "links" WHERE "a" = $1 AND "b" = $2'
    assert params == (1, 2)

    # scan reads a registered table in pages of its key, the filters in each page's WHERE; an unregistered table,
    # whose key the store does not know, is refused unsent (it was one unbounded SELECT *)
    pool = _RecordingPool(rows=[{"id": "e1", "kind": "gadget"}])
    backend = SqlL3Backend(pool)
    backend.register_schema("widgets", _WIDGETS)
    assert await backend.scan("widgets", {"kind": "gadget"}) == [{"id": "e1", "kind": "gadget"}]
    sql, params = pool.calls[-1]
    assert sql.startswith('SELECT * FROM "widgets" WHERE "kind" = $1') and 'ORDER BY "id"' in sql and "LIMIT" in sql
    assert params[0] == "gadget"
    await backend.scan("widgets")
    assert pool.calls[-1][0].startswith('SELECT * FROM "widgets"') and 'ORDER BY "id"' in pool.calls[-1][0]
    pool = _RecordingPool()
    with pytest.raises(ValueError, match="no registered schema"):
        await SqlL3Backend(pool).scan("gizmos", {"kind": "gadget"})
    with pytest.raises(ValueError, match="no registered schema"):
        await SqlL3Backend(pool).scan("gizmos")
    assert pool.calls == [], "an unregistered table's scan reached the pool"


@pytest.mark.asyncio
async def test_sql_l3_backend_rejects_injecting_identifiers() -> None:
    """a quote in a table or column name must not slip into generated SQL: the call refuses it unsent."""
    pool = _RecordingPool()
    backend = SqlL3Backend(pool)
    backend.register_schema("widgets", _WIDGETS)
    await backend.scan("widgets", {"kind": "x"})
    assert pool.calls[-1][0].startswith('SELECT * FROM "widgets" WHERE "kind" = $1')

    hostile = 'id"; DROP TABLE x; --'
    pool = _RecordingPool()
    backend = SqlL3Backend(pool)
    backend.register_schema("widgets", _WIDGETS)
    with pytest.raises(ValueError):
        await backend.scan("widgets", {hostile: 1})
    with pytest.raises(ValueError):
        await SqlL3Backend(pool).delete(hostile, {"id": 1})
    assert pool.calls == [], "a refused identifier reached the pool"


class _InMemoryDurableStore:
    """A NON-SQL ``DurableStore`` — entities live in a plain nested dict, keyed by pk.

    This is the shape the git store's ``GitDurableStore`` presents (fetch/upsert/delete/scan a record),
    minus the git I/O. Its mere existence + conformance proves the structured contract is
    satisfiable with zero SQL.
    """

    def __init__(self) -> None:
        self.tables: dict[str, dict[tuple[Any, ...], dict[str, Any]]] = {}

    @staticmethod
    def _key(pk: Mapping[str, Any]) -> tuple[Any, ...]:
        return tuple(pk[k] for k in sorted(pk))

    async def fetch_one(self, table: str, pk: Mapping[str, Any]) -> dict[str, Any] | None:
        return self.tables.get(table, {}).get(self._key(pk))

    async def upsert(
        self,
        table: str,
        row: Mapping[str, Any],
        *,
        pk: Sequence[str],
        on_conflict: str = "update",
        cas: datetime | None = None,
        conn: Any = None,
    ) -> int:
        t = self.tables.setdefault(table, {})
        key = tuple(row[c] for c in sorted(pk))
        if cas is not None and (key not in t or t[key].get("date_updated") != cas):
            return 0  # optimistic-lock miss, or the row read as existing is gone
        t[key] = dict(row)
        return 1

    async def delete(self, table: str, pk: Mapping[str, Any]) -> None:
        self.tables.get(table, {}).pop(self._key(pk), None)

    async def scan(self, table: str, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        rows = list(self.tables.get(table, {}).values())
        if not filters:
            return rows
        return [r for r in rows if all(r.get(k) == v for k, v in filters.items())]


@pytest.mark.asyncio
async def test_non_sql_durable_store_conforms_and_round_trips() -> None:
    store = _InMemoryDurableStore()
    assert isinstance(store, DurableStore)  # a non-SQL backend satisfies the contract
    assert not isinstance(store, L3Backend)  # and is NOT required to implement the raw-SQL transport

    assert await store.upsert("scenes", {"id": "scn-1", "text": "alpha"}, pk=["id"]) == 1
    assert await store.fetch_one("scenes", {"id": "scn-1"}) == {"id": "scn-1", "text": "alpha"}
    assert await store.scan("scenes", {"text": "alpha"}) == [{"id": "scn-1", "text": "alpha"}]
    await store.delete("scenes", {"id": "scn-1"})
    assert await store.fetch_one("scenes", {"id": "scn-1"}) is None


def test_parse_rowcount() -> None:
    assert parse_rowcount("INSERT 0 1") == 1
    assert parse_rowcount("UPDATE 3") == 3
    assert parse_rowcount("DELETE 0") == 0
    assert parse_rowcount(None) == 0
    assert parse_rowcount("") == 0
    assert parse_rowcount(42) == 0  # non-string → 0 (mock-pool safety)


def test_parse_rowcount_reads_a_command_that_reports_no_count_as_no_rows() -> None:
    assert parse_rowcount("CREATE TABLE") == 0
    assert parse_rowcount("BEGIN") == 0


@pytest.mark.parametrize("tag", ["UPDATE", "UPDATE many", "INSERT 0 x", "delete -1", "SELECT ２"])
def test_parse_rowcount_refuses_a_counting_tag_whose_count_does_not_parse(tag: str) -> None:
    """an unreadable count read as 0 rows -- a conditional update that "lost", a delete that "found nothing"."""
    with pytest.raises(RowcountUnreadableError, match="row count this cannot read") as refused:
        parse_rowcount(tag)
    assert isinstance(refused.value, ValueError)


class _UnreadableTagPool(_RecordingPool):
    """a pool whose execute answers with a counting tag that carries no count."""

    async def execute(self, query: str, *params: Any) -> str:
        self.calls.append((query, params))
        return "UPDATE"


@pytest.mark.asyncio
async def test_an_upsert_whose_tag_cannot_be_read_raises_rather_than_reporting_no_rows() -> None:
    with pytest.raises(RowcountUnreadableError, match="row count this cannot read"):
        await SqlL3Backend(_UnreadableTagPool()).upsert("widgets", {"id": "e1", "name": "Bob"}, pk=["id"])


# ---------------------------------------------------------------------------
# schema-aware SqlL3Backend: byte-identical SQL + conn= transactional override
# ---------------------------------------------------------------------------


def _items_schema() -> object:
    """a representative single-pk schema with JSONB + vector + CAS (mirrors SchemaBackedCollection)."""
    from threetears.core.collections.schema_backed import (
        DATETIMETZ_TYPE,
        JSONB_TYPE,
        STRING_TYPE,
        UUID_TYPE,
        VECTOR_TYPE,
        Column,
        TableSchema,
    )

    return TableSchema(
        name="items",
        primary_key="id",
        columns=[
            Column("id", UUID_TYPE),
            Column("label", STRING_TYPE),
            Column("payload", JSONB_TYPE, nullable=True),
            Column("vec", VECTOR_TYPE, nullable=True, vector_dim=3),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        cas_column="date_updated",
        l1_eviction=TEST_L1_TABLE,
    )


@pytest.mark.asyncio
async def test_schema_aware_durable_store_emits_byte_identical_sql() -> None:
    """when a schema is registered the structured ops emit the schema-aware SQL.

    Pins the byte-identical contract the collection CRUD path relies on: declared-
    columns-only SELECT with the ``vec::text`` projection cast (not ``SELECT *``),
    ``::jsonb`` / ``::vector`` write casts, ``ON CONFLICT (id) DO UPDATE SET`` over
    mutable columns, and the composite-style by-pk WHERE.
    """
    import uuid

    schema = _items_schema()
    iid = uuid.uuid4()

    # fetch_one → declared-column SELECT with vec::text cast
    pool = _RecordingPool(fetchrow_result={"id": iid, "label": "x"})
    backend = SqlL3Backend(pool)
    backend.register_schema("items", schema)  # type: ignore[arg-type]
    await backend.fetch_one("items", {"id": iid})
    sql, params = pool.calls[-1]
    assert sql == ("SELECT id, label, payload, vec::text AS vec, date_created, date_updated FROM items WHERE id = $1")
    assert params == (iid,)

    # upsert (no CAS) → INSERT ... ON CONFLICT (id) DO UPDATE SET with ::jsonb / ::vector casts
    pool = _RecordingPool()
    backend = SqlL3Backend(pool)
    backend.register_schema("items", schema)  # type: ignore[arg-type]
    now = datetime(2026, 1, 1, tzinfo=UTC)
    n = await backend.upsert(
        "items",
        {
            "id": iid,
            "label": "x",
            "payload": {"k": "v"},
            "vec": [1.0, 2.0, 3.0],
            "date_created": now,
            "date_updated": now,
        },
        pk=["id"],
        on_conflict="update",
    )
    assert n == 1
    sql, _params = pool.calls[-1]
    assert "INSERT INTO items" in sql
    assert "::jsonb" in sql and "::text::public.vector" in sql
    assert "ON CONFLICT (id) DO UPDATE SET" in sql
    assert "label = EXCLUDED.label" in sql
    assert "date_created = EXCLUDED.date_created" not in sql  # immutable

    # delete → schema-aware by-pk DELETE
    pool = _RecordingPool()
    backend = SqlL3Backend(pool)
    backend.register_schema("items", schema)  # type: ignore[arg-type]
    await backend.delete("items", {"id": iid})
    sql, params = pool.calls[-1]
    assert sql == "DELETE FROM items WHERE id = $1"
    assert params == (iid,)


class _TxRecordingConn:
    """A caller-supplied transaction connection that records its own (sql, params)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, query: str, *params: Any) -> str:
        self.calls.append((query, params))
        return "INSERT 0 1"

    async def fetchrow(self, query: str, *params: Any) -> dict[str, Any] | None:
        self.calls.append((query, params))
        return None


@pytest.mark.asyncio
async def test_schema_aware_upsert_binds_to_caller_conn() -> None:
    """upsert(conn=...) binds the write to the caller's transaction, not the pool."""
    import uuid

    schema = _items_schema()
    pool = _RecordingPool()
    backend = SqlL3Backend(pool)
    backend.register_schema("items", schema)  # type: ignore[arg-type]
    conn = _TxRecordingConn()
    now = datetime(2026, 1, 1, tzinfo=UTC)

    await backend.upsert(
        "items",
        {"id": uuid.uuid4(), "label": "x", "payload": None, "vec": None, "date_created": now, "date_updated": now},
        pk=["id"],
        conn=conn,
    )

    # the write went to the caller's connection; the pool saw nothing
    assert len(conn.calls) == 1
    assert "INSERT INTO items" in conn.calls[0][0]
    assert pool.calls == []


# ── request-scoped connection binding (RLS per-request transaction; v0.13.9 R1) ─────────────


class _RecordingConn:
    """A bound request connection that records the statements run on it (raw-conn surface)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return []

    async def fetchrow(self, query: str, *params: Any) -> dict[str, Any] | None:
        self.calls.append((query, params))
        return None

    async def fetchval(self, query: str, *params: Any) -> Any:
        self.calls.append((query, params))
        return None

    async def execute(self, query: str, *params: Any) -> str:
        self.calls.append((query, params))
        return "UPDATE 1"


@pytest.mark.asyncio
async def test_unbound_ops_go_to_the_pool() -> None:
    # the inert default: with no request connection bound, ops hit the pool exactly as before.
    pool = _BareScopelessPool()
    backend = SqlL3Backend(pool)
    await backend.fetch("SELECT 1")
    await backend.execute("UPDATE t SET x=1")
    assert pool.calls == [("SELECT 1", ()), ("UPDATE t SET x=1", ())]


@pytest.mark.asyncio
async def test_bound_request_conn_receives_all_ops_not_the_pool() -> None:
    pool = _BareScopelessPool()
    conn = _RecordingConn()
    backend = SqlL3Backend(pool)
    async with bound_request_connection(conn):
        await backend.fetch("SELECT 1", "p")
        await backend.fetchrow("SELECT 2")
        await backend.fetchval("SELECT 3")
        await backend.execute("UPDATE t SET x=1")
    assert conn.calls == [
        ("SELECT 1", ("p",)),
        ("SELECT 2", ()),
        ("SELECT 3", ()),
        ("UPDATE t SET x=1", ()),
    ]
    assert pool.calls == []  # every op went to the bound conn; the pool saw nothing


@pytest.mark.asyncio
async def test_bound_request_conn_drops_scoped_read_kwargs() -> None:
    # the bound conn already has search_path + the session GUC set; scoped-read kwargs are
    # dropped (it is a raw conn, not the scope-aware transport).
    pool = _BareScopelessPool()
    conn = _RecordingConn()
    backend = SqlL3Backend(pool)
    async with bound_request_connection(conn):
        await backend.fetch("SELECT 1", namespace="ns", customer_scope=_CUSTOMER_SCOPE)
    assert conn.calls == [("SELECT 1", ())]


@pytest.mark.asyncio
async def test_binding_resets_on_context_exit() -> None:
    pool = _BareScopelessPool()
    conn = _RecordingConn()
    backend = SqlL3Backend(pool)
    async with bound_request_connection(conn):
        await backend.fetch("SELECT bound")
    await backend.fetch("SELECT unbound")  # outside the context -> pool again
    assert conn.calls == [("SELECT bound", ())]
    assert pool.calls == [("SELECT unbound", ())]


@pytest.mark.asyncio
async def test_acquire_and_transaction_yield_the_bound_conn() -> None:
    # explicit-connection / transactional code reuses the request conn (no escape to the pool).
    pool = _BareScopelessPool()
    conn = _RecordingConn()
    backend = SqlL3Backend(pool)
    async with bound_request_connection(conn):
        async with backend.acquire() as acquired:
            assert acquired is conn
        async with backend.transaction() as tx_conn:
            assert tx_conn is conn


@pytest.mark.asyncio
async def test_execute_batch_runs_on_bound_conn_in_the_request_transaction() -> None:
    pool = _BareScopelessPool()  # must NOT be acquired -- the batch shares the request txn
    conn = _RecordingConn()
    backend = SqlL3Backend(pool)
    async with bound_request_connection(conn):
        await backend.execute_batch([{"query": "INSERT 1"}, {"query": "INSERT 2", "params": ["p"]}])
    assert conn.calls == [("INSERT 1", ()), ("INSERT 2", ("p",))]
    assert pool.calls == []


@pytest.mark.parametrize("refusal", [asyncpg.SerializationError, asyncpg.DeadlockDetectedError])
async def test_a_batch_run_statement_by_statement_is_run_once_when_refused_part_way(
    refusal: type[asyncpg.PostgresError],
) -> None:
    """Flips if a direct pool's batch, refused after a statement of it committed, raises the error that says nothing
    landed, run it again: the committed statement would be run twice. The rail's batch answers alike
    (test_nats_proxy_run_again.py)."""

    class _RefusesTheSecond:
        def __init__(self) -> None:
            self.ran: list[str] = []

        async def execute(self, query: str, *params: Any) -> str:
            self.ran.append(query)
            if query == "UPDATE 2":
                raise refusal("could not serialize access")
            return "UPDATE 1"

    pool = _RefusesTheSecond()

    async def unit() -> list[Any]:
        return await SqlL3Backend(pool).execute_batch([{"query": "UPDATE 1"}, {"query": "UPDATE 2"}], transaction=False)

    with pytest.raises(DataLayerUnavailableError, match="could not serialize access"):
        await retry_serialization_conflicts(unit, attempts=3, first_wait=0)
    assert pool.ran == ["UPDATE 1", "UPDATE 2"]


@pytest.mark.parametrize("refusal", [asyncpg.SerializationError, asyncpg.DeadlockDetectedError])
async def test_a_batch_of_one_statement_refused_keeps_the_database_s_error_and_is_run_again(
    refusal: type[asyncpg.PostgresError],
) -> None:
    """Flips if a one-statement batch on no transaction, refused, is reported as possibly part-committed: the refused
    statement was the whole batch, nothing landed, and the bulk writes keep the database's error for one statement."""

    class _RefusesTheFirst:
        def __init__(self) -> None:
            self.sent = 0

        async def execute(self, query: str, *params: Any) -> str:
            self.sent += 1
            if self.sent == 1:
                raise refusal("could not serialize access")
            return "UPDATE 1"

    with pytest.raises(refusal, match="could not serialize access"):
        await SqlL3Backend(_RefusesTheFirst()).execute_batch([{"query": "UPDATE 1"}], transaction=False)

    pool = _RefusesTheFirst()

    async def unit() -> list[Any]:
        return await SqlL3Backend(pool).execute_batch([{"query": "UPDATE 1"}], transaction=False)

    assert await retry_serialization_conflicts(unit, attempts=2, first_wait=0) == ["UPDATE 1"]
    assert pool.sent == 2


class _RefusesStatement:
    """a direct pool whose ``at``-th statement is refused as YugabyteDB refuses a contended one."""

    def __init__(self, at: int) -> None:
        self.at = at
        self.sent = 0

    def _send(self) -> None:
        self.sent += 1
        if self.sent == self.at:
            raise asyncpg.SerializationError("could not serialize access")

    async def execute(self, query: str, *params: Any) -> str:
        self._send()
        return "UPDATE 1"

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self._send()
        return []


_PLAIN = TableSchema(name="widgets", primary_key="id", columns=[Column("id", STRING_TYPE)], l1_eviction=TEST_L1_TABLE)
_STAMPED = TableSchema(
    name="stamped_widgets",
    primary_key="id",
    columns=[Column("id", STRING_TYPE)],
    row_epoch=ROW_STAMPED,
    l1_eviction=TEST_L1_TABLE,
)


@pytest.mark.parametrize("write", ["upsert_many", "delete_many", "delete_many_returning", "mark_gone"])
async def test_a_bulk_write_on_no_transaction_refused_part_way_is_run_once(write: str) -> None:
    """Flips if a bulk write of several statements handed no connection, each its own commit, raises the error that says
    nothing landed once a statement of it committed: run again, a delete would answer without the rows its first run
    deleted, and a plain insert would meet its own. Of one statement, nothing landed, and the database's error says so."""

    async def sent(pool: _RefusesStatement, max_rows: int, second: str = "b") -> None:
        store = SqlL3Backend(pool)
        for schema in (_PLAIN, _STAMPED):
            store.register_schema(schema.name, schema)
        keys = [["a"], [second]]

        async def unit() -> None:
            if write == "upsert_many":
                await store.upsert_many("widgets", [{"id": "a"}, {"id": "b"}], max_rows=max_rows, max_bytes=1 << 20)
            elif write == "mark_gone":
                await store.mark_gone("stamped_widgets", keys, epoch=7, scope=None, max_rows=max_rows, conn=None)
            else:
                await getattr(store, write)("widgets", keys, max_rows=max_rows)

        await retry_serialization_conflicts(unit, attempts=2, first_wait=0)

    several = _RefusesStatement(at=2)
    with pytest.raises(DataLayerUnavailableError, match="could not serialize access"):
        await sent(several, 1)
    assert several.sent == 2
    one = _RefusesStatement(at=1)
    await sent(one, 10)
    assert one.sent == 2, "one statement, nothing landed: run again"
    if write == "mark_gone":
        repeated = _RefusesStatement(at=1)
        await sent(repeated, 1, second="a")
        assert repeated.sent == 2, "a key named twice is one statement, however few keys one may name: run again"


class _CuttingSqlitePool:
    """an L3 over one SQLite table behind the rail: every statement run as sent, its answer cut at four rows without
    a word, and the cap stated as the rail's client states it."""

    rows_per_statement = 4

    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE widgets (id TEXT PRIMARY KEY, kind TEXT)")
        self.db.executemany("INSERT INTO widgets VALUES (?, ?)", rows)

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        sql = re.sub(r"\$(\d+)", r"?\1", query)
        return [dict(r) for r in self.db.execute(sql, params).fetchall()][:4]


@pytest.mark.asyncio
async def test_a_scan_of_a_registered_table_reads_every_row_in_pages_under_the_rail_s_cap() -> None:
    """a scan was one statement, which the L3 rail cuts at its cap: a registered table is read in pages of its key."""
    schema = TableSchema(
        name="widgets",
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column("kind", STRING_TYPE)],
        l1_eviction=TEST_L1_TABLE,
    )
    rows = [(f"w{i:02d}", "gadget" if i % 2 else "gizmo") for i in range(10)]
    backend = SqlL3Backend(_CuttingSqlitePool(rows))
    backend.register_schema("widgets", schema)

    every = await backend.scan("widgets")
    gadgets = await backend.scan("widgets", {"kind": "gadget"})

    assert sorted(r["id"] for r in every) == [row[0] for row in rows]
    assert sorted(r["id"] for r in gadgets) == [row[0] for row in rows if row[1] == "gadget"]
