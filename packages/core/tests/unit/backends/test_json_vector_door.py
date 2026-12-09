"""Tables with jsonb and vector columns through the hub's Arrow write door (``write_arrow_json_vector``).

The wire contract (the hub's ``L3TxCopyArrowEnvelope``): a hub whose ``tx.begin`` reply says
``write_arrow_json_vector: true`` takes jsonb and vector columns in any Arrow ``l3.tx.copy`` (a plain copy, an append,
an upsert), each an Arrow ``string`` (never ``large_string``, never among ``json_columns``) holding the text today's
``INSERT`` binds: jsonb ``json.dumps(transport_param(encode_jsonb(v)), default=json_default)``, vector
``encode_vector(v)``, an Arrow null exactly where that is None. A missing field is false: such a table's rows go as
today's ``INSERT``, counted as a slow path with its own reason.

Each test drives the store or the collection over the proxy against a broker that keeps every request as the hub
receives it, no database.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as pa_ipc
import pytest
from threetears.core.backends import arrow_copy, nats_proxy
from threetears.core.backends.arrow_copy import (
    APPEND_FIELD,
    CONFLICT_COLUMNS_FIELD,
    COPY_ARROW_FIELD,
    JSON_COLUMNS_FIELD,
    NO_JSON_VECTOR_DOOR,
    ON_CONFLICT_FIELD,
    UPDATE_COLUMNS_FIELD,
    WRITE_ARROW_FIELD,
    WRITE_ARROW_JSON_VECTOR_FIELD,
    ArrowWriteDoorClosedError,
    split_copy_request,
)
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.schema_sql import encode_vector, transport_param
from threetears.core.backends.sql import SLOW_COPY_STATEMENT, SLOW_UPSERT_STATEMENT, SqlL3Backend
from threetears.core.collections.asyncpg_init import register_jsonb_text_codec
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import (
    JSONB_TYPE,
    STRING_TYPE,
    VECTOR_TYPE,
    Column,
    SchemaBackedCollection,
    TableSchema,
    collection_for_schema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.entities.base import BaseEntity
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.nats import Subject
from threetears.observe import slow_path

from .vector_float4 import vector_float4_bits

_TX_ID = str(uuid.UUID("00000000-0000-4000-8000-000000000968"))

#: the floats whose text is easiest to get wrong: a float32's double, tiny and huge exponents, a negative zero,
#: subnormals, integral values, the exponent threshold of Python's repr
_AWKWARD = [
    27.560086250305176,
    1e-7,
    1e22,
    -0.0,
    5e-324,
    2.2250738585072014e-308,
    1.0,
    1e16,
    123456789012345680.0,
    0.1,
    0.00001,
    -3.4028234663852886e38,
]


def _docs_schema(name: str, on_conflict: str = "update", **more: Any) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key="id",
        columns=[
            Column("id", STRING_TYPE),
            Column("doc", JSONB_TYPE, nullable=True),
            Column("emb", VECTOR_TYPE, nullable=True, vector_dim=3),
        ],
        on_conflict=on_conflict,  # type: ignore[arg-type]
        l1_eviction=TEST_L1_TABLE,
        **more,
    )


_DOCS = _docs_schema("docs")
_KEPT = _docs_schema("kept_docs", "ignore")
_ONCE = _docs_schema("once_docs", "raise")

#: a versioned table with a jsonb and a vector column: its rewrite appends
_VERSIONED = TableSchema(
    name="versioned_docs",
    primary_key=("scope", "id"),
    columns=[
        Column("scope", STRING_TYPE),
        Column("id", STRING_TYPE),
        Column("doc", JSONB_TYPE, nullable=True),
        Column("emb", VECTOR_TYPE, nullable=True, vector_dim=3),
    ],
    row_epoch=row_versions("scope"),
    l1_eviction=TEST_L1_TABLE,
)

_MISSING = object()


class _Hub:
    """the bus a proxy sends on: keeps each request (an Arrow copy's envelope and rows), answers ``tx.begin`` with
    ``begin``, each copy with its rows counted, anything else with one row."""

    def __init__(self, *, json_vector: Any = True, door: bool = True) -> None:
        self.begin: dict[str, Any] = {"success": True, "tx_id": _TX_ID, COPY_ARROW_FIELD: True}
        if door:
            self.begin[WRITE_ARROW_FIELD] = True
        if json_vector is not _MISSING:
            self.begin[WRITE_ARROW_JSON_VECTOR_FIELD] = json_vector
        self.sent: list[tuple[str, dict[str, Any], pa.Table | None]] = []

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        del timeout
        framed = split_copy_request(payload)
        rows = None
        if framed is not None:
            envelope, offset = framed
            body = json.loads(bytes(envelope))
            rows = pa_ipc.open_stream(payload[offset:]).read_all()
        else:
            body = json.loads(payload)
        self.sent.append((subject.path, body, rows))
        reply: dict[str, Any] = {"success": True, "row_count": 1}
        if subject.path.endswith("tx.begin"):
            reply = self.begin
        elif subject.path.endswith("tx.copy"):
            reply = {"success": True, "row_count": rows.num_rows if rows is not None else 0}
        return json.dumps(reply).encode("utf-8")

    def proxy(self) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = AsyncMock(side_effect=self.request_raw)
        nats.max_payload = 64 * 1024 * 1024
        return NatsProxyL3Backend(
            nats_client=nats, namespace_prefix="test", agent_id="agent-123", identity_token=lambda: "token"
        )

    def copies(self) -> list[tuple[dict[str, Any], pa.Table]]:
        return [(body, rows) for subject, body, rows in self.sent if subject.endswith("tx.copy") and rows is not None]

    def json_copies(self) -> list[dict[str, Any]]:
        return [body for subject, body, rows in self.sent if subject.endswith("tx.copy") and rows is None]

    def statements(self) -> list[dict[str, Any]]:
        return [body for _subject, body, _rows in self.sent if "query" in body and "INSERT" in body["query"]]


def _store(proxy: NatsProxyL3Backend) -> SqlL3Backend:
    store = SqlL3Backend(proxy)
    for schema in (_DOCS, _KEPT, _ONCE, _VERSIONED):
        store.register_schema(schema.name, schema)
    return store


def _rows() -> list[dict[str, Any]]:
    """jsonb values of every shape a caller hands: nested platform types (in a dict and in a top-level list, each in
    the storage handler's form, ``encode_jsonb``), unicode, awkward floats, JSON text (the text ``null`` among it),
    None; vectors as a list of floats and as text."""
    when = datetime(2026, 12, 3, 4, 5, 6, 789000, tzinfo=UTC)
    ident = uuid.UUID("0193a2b4-0000-7000-8000-00000000000a")
    return [
        {"id": "a", "doc": {"k": 1, "when": when, "who": ident, "share": Decimal("0.25")}, "emb": [1.0, 2.5, -0.0]},
        {"id": "b", "doc": [when, ident, Decimal("1.5"), {"x": [1, 2]}], "emb": _AWKWARD[:3]},
        {"id": "c", "doc": {"ünï": "cødé ✓", "f": _AWKWARD}, "emb": "[0.5,0.25,0.125]"},
        {"id": "d", "doc": '{"k":1,  "z":[true,false,null]}', "emb": None},
        {"id": "e", "doc": "null", "emb": [1e-7, 1e22, 5e-324]},
        {"id": "f", "doc": None, "emb": [27.560086250305176, 0.1, 1e16]},
        {"id": "g", "doc": '"null"', "emb": [0.00001, 2.2250738585072014e-308, 123456789012345680.0]},
    ]


async def _upserted(hub: _Hub, table: str, rows: list[dict[str, Any]]) -> int:
    proxy = hub.proxy()
    async with proxy.transaction() as conn:
        written: int = await _store(proxy).upsert_many(
            table, rows, max_rows=1000, max_bytes=SchemaBackedCollection.BULK_MAX_BYTES, conn=conn
        )
    return written


async def _copied(hub: _Hub, table: str, rows: list[dict[str, Any]]) -> int:
    proxy = hub.proxy()
    async with proxy.transaction() as conn:
        written: int = await _store(proxy).copy_many(
            table, rows, max_rows=1000, max_bytes=SchemaBackedCollection.BULK_MAX_BYTES, conn=conn
        )
    return written


class _Doc(BaseEntity):
    """a versioned doc: its own id within its scope."""

    primary_key_field = "id"


def _collection(schema: TableSchema) -> Any:
    return collection_for_schema(schema, entity_class=_Doc)(CollectionRegistry(), DefaultCoreConfig(), None)


async def _appended(hub: _Hub, rows: list[dict[str, Any]]) -> None:
    collection = _collection(_VERSIONED)
    proxy = hub.proxy()
    collection.l3_pool = proxy
    async with proxy.acquire() as conn, CallerTransaction(conn) as transaction:
        transaction.note_write_version(17)
        await collection.save_rows(rows, conn=conn)


async def _hub_jsonb_codec() -> Callable[[Any], str]:
    """the jsonb encoder the hub's pool binds a jsonb parameter with: 3tears' own, as it registers it."""
    connection = MagicMock()
    connection.set_type_codec = AsyncMock()
    await register_jsonb_text_codec(connection)
    [encoder] = {call.kwargs["encoder"] for call in connection.set_type_codec.call_args_list}
    return cast("Callable[[Any], str]", encoder)


def _hub_bound(statement: dict[str, Any], width: int, hub_jsonb_codec: Callable[[Any], str]) -> list[list[Any]]:
    """what today's ``INSERT`` binds at the hub for each row: its parameters as the hub decoded them, a jsonb one
    through the hub's jsonb codec (3tears' own, ``asyncpg_init``), a vector one as its text (bound ``::text``)."""
    params = statement["params"]
    rows = [params[start : start + width] for start in range(0, len(params), width)]
    return [[row[0], None if row[1] is None else hub_jsonb_codec(row[1]), row[2]] for row in rows]


# -- the capability ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("announced", "read"), [(_MISSING, False), (False, False), (True, True), ("yes", False)])
async def test_the_capability_is_read_at_each_begin_and_a_missing_field_is_false(announced: Any, read: bool) -> None:
    hub = _Hub(json_vector=announced)
    proxy = hub.proxy()
    async with proxy.acquire() as conn:
        async with conn.transaction():
            assert conn.write_arrow_json_vector is read
        hub.begin.pop(WRITE_ARROW_JSON_VECTOR_FIELD, None)
        async with conn.transaction():
            assert conn.write_arrow_json_vector is False


# -- what is sent ------------------------------------------------------------------------------------------------------


def _assert_text_columns(body: dict[str, Any], rows: pa.Table) -> None:
    assert rows.schema.field("doc").type == pa.string()
    assert rows.schema.field("emb").type == pa.string()
    named = body["columns"]
    assert named.index("doc") not in body[JSON_COLUMNS_FIELD]
    assert named.index("emb") not in body[JSON_COLUMNS_FIELD]


@pytest.mark.parametrize(
    ("form", "table", "expected"),
    [
        pytest.param(
            "upsert", "docs", {ON_CONFLICT_FIELD: "update", UPDATE_COLUMNS_FIELD: ["doc", "emb"]}, id="do-update"
        ),
        pytest.param("upsert", "kept_docs", {ON_CONFLICT_FIELD: "update", UPDATE_COLUMNS_FIELD: []}, id="do-nothing"),
        pytest.param("upsert", "once_docs", {}, id="plain-raise-table"),
        pytest.param("copy", "docs", {}, id="plain-copy"),
    ],
)
async def test_a_jsonb_and_a_vector_column_go_through_the_door_as_utf8_text(
    form: str, table: str, expected: dict[str, Any]
) -> None:
    hub = _Hub()
    rows = _rows()
    written = await (_upserted if form == "upsert" else _copied)(hub, table, rows)
    assert written == len(rows)
    assert hub.statements() == [] and hub.json_copies() == []
    [(body, sent)] = hub.copies()
    _assert_text_columns(body, sent)
    for field in (ON_CONFLICT_FIELD, UPDATE_COLUMNS_FIELD, APPEND_FIELD):
        assert body.get(field) == expected.get(field)
    if ON_CONFLICT_FIELD in expected:
        assert body[CONFLICT_COLUMNS_FIELD] == ["id"]
    assert sent.num_rows == len(rows)


async def test_a_versioned_tables_rewrite_appends_its_jsonb_and_vector_columns_as_utf8_text() -> None:
    hub = _Hub()
    await _appended(hub, [{"scope": "NC", **row} for row in _rows()])
    # the one statement is the scope epochs touch every versioned write sends; none writes the table
    assert [body for body in hub.statements() if "versioned_docs" in body["query"]] == []
    [(body, sent)] = hub.copies()
    assert body[APPEND_FIELD] is True
    assert ON_CONFLICT_FIELD not in body
    _assert_text_columns(body, sent)


# -- the values: byte for byte what today's INSERT binds -------------------------------------------------------------


@pytest.mark.parametrize("table", ["docs", "kept_docs", "once_docs"])
async def test_each_value_is_the_text_today_s_insert_binds_byte_for_byte(table: str) -> None:
    rows = _rows()
    insert_hub = _Hub(json_vector=False)
    await _upserted(insert_hub, table, rows)
    [statement] = insert_hub.statements()
    door_hub = _Hub()
    await _upserted(door_hub, table, rows)
    [(body, sent)] = door_hub.copies()
    assert body["columns"] == ["id", "doc", "emb"]
    door = [[row["id"], row["doc"], row["emb"]] for row in sent.to_pylist()]
    assert door == _hub_bound(statement, 3, await _hub_jsonb_codec())


async def test_the_nulls_are_arrow_nulls_exactly_where_the_insert_binds_null() -> None:
    hub = _Hub()
    await _upserted(hub, "docs", _rows())
    [(_body, sent)] = hub.copies()
    by_id = {row["id"]: row for row in sent.to_pylist()}
    # a None and the JSON text "null" (encode_jsonb gives None for both) are SQL NULL; never the text null
    assert by_id["e"]["doc"] is None and by_id["f"]["doc"] is None
    assert sent.column("doc").null_count == 2
    # a JSON string whose text is "null" is a value
    assert by_id["g"]["doc"] == '"null"'
    assert by_id["d"]["emb"] is None and sent.column("emb").null_count == 1
    assert "null" not in pc.unique(sent.column("doc").drop_null()).to_pylist()


def test_a_float_list_vector_s_text_is_arrow_s_and_lands_the_float4_today_s_python_repr_lands() -> None:
    # Arrow's own float-to-text is not json.dumps' (1e-7, -0, 1 for 1e-07, -0.0, 1.0), yet pgvector's strtof lands the
    # same float32 from both, bit for bit (proven in test_vector_text_float4): Arrow's text is sent, no value converted
    arrow_text = pc.cast(pa.array(_AWKWARD, pa.float64()), pa.string()).to_pylist()
    assert arrow_text != [repr(value) for value in _AWKWARD]
    for values in (_AWKWARD, [float(v) for v in pa.array(_AWKWARD[:2], pa.float32()).to_pylist()]):
        for column in (pa.array([values], pa.list_(pa.float64())), pa.array([values], pa.list_(pa.float32()))):
            planned = arrow_copy.planned_write_table(
                pa.table({"emb": column}), [("emb", "emb", pa.string())], text_cast={"emb": "vector"}
            )
            [sent] = planned.column("emb").to_pylist()
            assert sent != encode_vector(column.to_pylist()[0])
            assert vector_float4_bits(sent) == vector_float4_bits(encode_vector(column.to_pylist()[0]))


# -- handed no transaction -------------------------------------------------------------------------------------------


async def test_a_jsonb_write_handed_no_transaction_opens_its_own_and_goes_through_the_door() -> None:
    # the hub's word on jsonb and vector columns is in its tx.begin reply: the write opens a transaction to hear it
    hub = _Hub()
    rows = _rows()
    written = await _store(hub.proxy()).upsert_many(
        "docs", rows, max_rows=1000, max_bytes=SchemaBackedCollection.BULK_MAX_BYTES
    )
    assert written == len(rows)
    assert [subject.rpartition(".")[2] for subject, _body, _rows in hub.sent] == ["begin", "copy", "commit"]
    assert hub.statements() == [] and hub.json_copies() == []
    [(body, sent)] = hub.copies()
    assert body["tx_id"] == _TX_ID
    _assert_text_columns(body, sent)


# -- an older hub ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("announced", [_MISSING, False])
async def test_a_hub_without_the_announcement_gets_today_s_insert_counted_with_its_own_reason(
    announced: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    reasons: list[tuple[str, str]] = []

    def counted(site: str, rows: int, why: str) -> None:
        reasons.append((site, why))
        slow_path(site, rows, why)

    monkeypatch.setattr("threetears.core.backends.sql.slow_path", counted)
    hub = _Hub(json_vector=announced)
    assert await _upserted(hub, "docs", _rows()) == len(_rows())
    assert hub.copies() == []
    [statement] = hub.statements()
    assert statement["query"].startswith("INSERT INTO docs")
    assert reasons == [(SLOW_UPSERT_STATEMENT, NO_JSON_VECTOR_DOOR)]


async def test_the_rail_refuses_a_jsonb_column_to_a_hub_without_the_announcement_and_sends_nothing() -> None:
    hub = _Hub(json_vector=False)
    proxy = hub.proxy()
    async with proxy.transaction() as conn:
        for fields in ({}, {"append": True}, {"conflict_columns": ["id"], "update_columns": []}):
            with pytest.raises(ArrowWriteDoorClosedError) as closed:
                await conn.copy_records_to_table(
                    "docs",
                    records=[("a", {"k": 1}, None)],
                    columns=["id", "doc", "emb"],
                    text_cast={"doc": "jsonb"},
                    **fields,
                )
            assert closed.value.reason == NO_JSON_VECTOR_DOOR
    assert [subject for subject, _body, _rows in hub.sent if subject.endswith("tx.copy")] == []


def _padded(count: int) -> list[dict[str, Any]]:
    return [{"id": f"k{n:03d}", "doc": {"n": n, "pad": "x" * 200}, "emb": None} for n in range(count)]


def _half_budget(rows: list[dict[str, Any]]) -> int:
    """a request cap with room for half the rows' Arrow beside the envelope's allowance, not for all of them."""
    records = [(row["id"], row["doc"], row["emb"]) for row in rows]
    cast = {"doc": "jsonb", "emb": "vector"}
    whole = len(arrow_copy.copy_rows_arrow(["id", "doc", "emb"], records, text_cast=cast).ipc)
    half = max(
        len(arrow_copy.copy_rows_arrow(["id", "doc", "emb"], part, text_cast=cast).ipc)
        for part in (records[: len(records) // 2], records[len(records) // 2 :])
    )
    assert half < whole
    return 64 * 1024 + half


@pytest.mark.parametrize("form", ["copy", "upsert"])
async def test_a_write_past_one_request_is_halved_through_the_door_all_arrow_in_order(form: str) -> None:
    # the one halving of every door write (SqlL3Backend._copy_halving): a plain copy's as an upsert's
    rows = _padded(40)
    hub = _Hub()
    hub.begin["max_request_bytes"] = _half_budget(rows)
    written = await (_copied if form == "copy" else _upserted)(hub, "docs", rows)
    assert written == 40
    assert hub.json_copies() == [] and hub.statements() == []
    copies = hub.copies()
    assert [sent.num_rows for _body, sent in copies] == [20, 20]
    assert [key for _body, sent in copies for key in sent.column("id").to_pylist()] == [row["id"] for row in rows]


async def test_the_rail_answers_a_jsonb_copy_past_one_request_past_budget_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the connection answers for one request; the store halves (a connection that cut and failed part way would leave
    # its first parts sent)
    hub = _Hub()
    proxy = hub.proxy()
    records = [(row["id"], row["doc"], row["emb"]) for row in _padded(40)]
    async with proxy.transaction() as conn:
        monkeypatch.setattr(conn, "copy_budget_bytes", lambda: 64 * 1024 + 6000)
        for append in (False, True):
            with pytest.raises(ArrowWriteDoorClosedError) as closed:
                await conn.copy_records_to_table(
                    "docs",
                    records=records,
                    columns=["id", "doc", "emb"],
                    text_cast={"doc": "jsonb", "emb": "vector"},
                    append=append,
                )
            assert closed.value.past_budget is True
    assert [subject for subject, _body, _rows in hub.sent if subject.endswith("tx.copy")] == []


async def test_one_jsonb_row_whose_arrow_alone_is_past_the_budget_is_copied_as_the_insert_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reasons: list[tuple[str, int, str]] = []
    monkeypatch.setattr(
        "threetears.core.backends.sql.slow_path", lambda site, rows, why: reasons.append((site, rows, why))
    )
    hub = _Hub()
    # a hub whose announced request cap leaves no room for any row's Arrow beside the envelope
    hub.begin["max_request_bytes"] = 1024
    rows = _padded(2)
    assert await _copied(hub, "docs", rows) == 2
    assert hub.copies() == [] and hub.json_copies() == []
    # halved until one row remains, each row then its INSERT with no conflict clause, in the caller's order
    statements = hub.statements()
    assert [statement["params"][0] for statement in statements] == ["k000", "k001"]
    assert all("ON CONFLICT" not in statement["query"] for statement in statements)
    assert reasons == [(SLOW_COPY_STATEMENT, 1, "the arrow rows are past the request budget")] * 2


# -- off the loop ----------------------------------------------------------------------------------------------------


async def test_the_text_is_built_on_the_copy_build_thread_never_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: dict[str, set[int]] = {"jsonb": set(), "arrow": set()}

    def watched(name: str, function: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            threads[name].add(threading.get_ident())
            return function(*args, **kwargs)

        return call

    # a jsonb value's text is json.dumps of its transport_param, a value at a time, inside the Arrow build
    monkeypatch.setattr("threetears.core.backends.arrow_copy.transport_param", watched("jsonb", transport_param))
    monkeypatch.setattr(nats_proxy, "copy_rows_arrow", watched("arrow", arrow_copy.copy_rows_arrow))
    hub = _Hub()
    rows = [{"id": f"k{n}", "doc": {"n": n}, "emb": [float(n), 0.5, 1e-7] if n % 2 else None} for n in range(300)]
    await _upserted(hub, "docs", rows)
    assert hub.statements() == []
    loop = threading.get_ident()
    assert threads["jsonb"] and threads["arrow"]
    assert loop not in threads["jsonb"] | threads["arrow"]
