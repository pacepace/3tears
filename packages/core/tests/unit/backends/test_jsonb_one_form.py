"""A jsonb value's platform types (bytes, datetimes, UUIDs, Decimals) are stored in ONE form at every depth.

The form is the storage handler's (``json_default``: bytes base64, a datetime ``json_datetime``'s fixed-width UTC text,
a UUID or Decimal its string), the one a value nested in a dict always took and the one the direct pool's jsonb codec
writes. Before, a jsonb LIST's own elements (at every list depth) crossed the L3 rail in the statement parameter's
form instead (``transport_param``: bytes ``\\x`` hex, a datetime ``isoformat()``), and a hub that stores a jsonb
parameter exactly as the pod sends it (hub 0.6.0) stored that. ``encode_jsonb`` now makes the value JSON-safe before
any transport sees it, on the statement path and the Arrow write door alike.

Driven through the store over the proxy against a broker that keeps every request as the hub receives it, no database.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pyarrow.ipc as pa_ipc
import pytest
from threetears.core.backends.arrow_copy import (
    COPY_ARROW_FIELD,
    WRITE_ARROW_FIELD,
    WRITE_ARROW_JSON_VECTOR_FIELD,
    split_copy_request,
)
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.schema_sql import (
    decode_jsonb,
    encode_jsonb,
    json_default,
    normalize_read_value,
    transport_param,
)
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections.schema_backed import (
    JSONB_TYPE,
    STRING_TYPE,
    Column,
    SchemaBackedCollection,
    TableSchema,
)
from threetears.core.serialization import json_datetime
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.nats import Subject

_TX_ID = str(uuid.UUID("00000000-0000-4000-8000-000000000969"))

_DOCS = TableSchema(
    name="docs",
    primary_key="id",
    columns=[Column("id", STRING_TYPE), Column("doc", JSONB_TYPE, nullable=True)],
    l1_eviction=TEST_L1_TABLE,
)

#: the platform types whose rail form and stored form differ, or could: bytes, a datetime on a whole second (isoformat
#: drops the fraction), one in another zone (json_datetime says it in UTC), a UUID, a Decimal
_TYPED: list[Any] = [
    b"hi\x00",
    datetime(2026, 12, 3, 4, 5, 6, tzinfo=UTC),
    datetime(2026, 12, 3, 4, 5, 6, 789000, tzinfo=timezone(timedelta(hours=-5))),
    uuid.UUID("0193a2b4-0000-7000-8000-00000000000a"),
    Decimal("0.25"),
]


class _Hub:
    """the bus a proxy sends on: keeps each request, answers ``tx.begin`` with ``begin``, a copy with its rows."""

    def __init__(self, *, door: bool) -> None:
        self.begin: dict[str, Any] = {"success": True, "tx_id": _TX_ID, COPY_ARROW_FIELD: True}
        if door:
            self.begin[WRITE_ARROW_FIELD] = True
            self.begin[WRITE_ARROW_JSON_VECTOR_FIELD] = True
        self.sent: list[tuple[str, dict[str, Any], Any]] = []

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


async def _upserted(hub: _Hub, rows: list[dict[str, Any]]) -> None:
    proxy = hub.proxy()
    store = SqlL3Backend(proxy)
    store.register_schema(_DOCS.name, _DOCS)
    async with proxy.transaction() as conn:
        await store.upsert_many("docs", rows, max_rows=1000, max_bytes=SchemaBackedCollection.BULK_MAX_BYTES, conn=conn)


def _statement_docs(hub: _Hub) -> dict[str, Any]:
    """each row's jsonb parameter as the hub receives it on the statement path, by key: what hub 0.6.0 stores."""
    [statement] = [body for _subject, body, _rows in hub.sent if "INSERT INTO docs" in body.get("query", "")]
    params = statement["params"]
    return {params[at]: params[at + 1] for at in range(0, len(params), 2)}


def _door_docs(hub: _Hub) -> dict[str, Any]:
    """each row's jsonb text as the Arrow write door sends it, decoded, by key: what the hub stores from it."""
    [table] = [rows for subject, _body, rows in hub.sent if subject.endswith("tx.copy")]
    return {row["id"]: json.loads(row["doc"]) for row in table.to_pylist()}


def _stored(value: Any) -> Any:
    """the storage handler's form of ``value``, as a dict nests it (and the direct pool's jsonb codec writes it)."""
    return json.loads(json.dumps(value, default=json_default))


@pytest.mark.parametrize("door", [False, True], ids=["statement", "door"])
async def test_a_top_level_lists_platform_values_are_stored_as_the_same_values_nested_in_a_dict(door: bool) -> None:
    """Flips if a jsonb list's own elements cross the rail in the parameter's form (``\\x`` hex, isoformat) while
    the same values in a dict go in the storage handler's (base64, json_datetime)."""
    hub = _Hub(door=door)
    await _upserted(hub, [{"id": "list", "doc": list(_TYPED)}, {"id": "dict", "doc": {"v": list(_TYPED)}}])
    sent = _door_docs(hub) if door else _statement_docs(hub)
    assert sent["list"] == sent["dict"]["v"]
    assert sent["list"] == _stored(_TYPED)
    assert sent["list"][0] == "aGkA" and sent["list"][1] == json_datetime(_TYPED[1])


async def test_the_statement_path_and_the_door_send_one_text_for_every_depth() -> None:
    rows = [
        {"id": "a", "doc": list(_TYPED)},
        {"id": "b", "doc": [[b"\x01", _TYPED[1]], {"k": [b"\x01", _TYPED[2]]}]},
        {"id": "c", "doc": [(_TYPED[3], _TYPED[4])]},
    ]
    statement_hub, door_hub = _Hub(door=False), _Hub(door=True)
    await _upserted(statement_hub, rows)
    await _upserted(door_hub, rows)
    assert _statement_docs(statement_hub) == _door_docs(door_hub)


def test_encode_jsonb_gives_the_stored_form_at_every_list_depth_and_leaves_the_callers_value_alone() -> None:
    value = [b"\x01", [_TYPED[1], {"d": _TYPED[2]}], (_TYPED[3],)]
    kept = json.dumps(value, default=json_default)
    encoded = encode_jsonb(value)
    assert encoded == ["AQ==", [json_datetime(_TYPED[1]), {"d": json_datetime(_TYPED[2])}], [str(_TYPED[3])]]
    # transport_param has nothing left to convert: the rail and the store agree
    assert transport_param(encoded) == encoded
    # the caller's value is not changed in place
    assert json.dumps(value, default=json_default) == kept and isinstance(value[0], bytes)


def test_a_value_with_nothing_to_convert_is_passed_through_as_it_is() -> None:
    value = {"k": [1, 2.5, "x", None, True, {"n": [3]}]}
    assert encode_jsonb(value) is value


def test_a_naive_datetime_in_a_top_level_list_is_refused_as_it_is_in_a_dict() -> None:
    naive = datetime(2026, 12, 3, 4, 5, 6)
    with pytest.raises(ValueError):
        json.dumps({"v": [naive]}, default=json_default)
    with pytest.raises(ValueError):
        encode_jsonb([naive])


def test_reading_back_is_unchanged() -> None:
    # a read hands back the stored document's JSON, decoded: no encoder is on that path
    stored = json.dumps(encode_jsonb(list(_TYPED)))
    column = Column("doc", JSONB_TYPE, nullable=True)
    assert normalize_read_value(column, stored) == decode_jsonb(stored) == _stored(_TYPED)
