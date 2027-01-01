"""a versioned table's "gone" markers (``SqlL3Backend.mark_gone``) on the L3 rail: to a hub that announced its Arrow
write door (``write_arrow``), a copy that appends (``l3.tx.copy`` with ``append``), never the multi-row ``INSERT``;
to a hub without it, the ``INSERT`` as before.

Driven through the store over the proxy against a broker that keeps each request as the hub receives it, no database.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pyarrow as pa
import pyarrow.ipc as pa_ipc
import pytest
from prometheus_client import REGISTRY
from threetears.core.backends.arrow_copy import (
    APPEND_FIELD,
    COPY_ARROW_FIELD,
    JSON_COLUMNS_FIELD,
    NO_JSON_VECTOR_DOOR,
    WRITE_ARROW_FIELD,
    WRITE_ARROW_JSON_VECTOR_FIELD,
    copy_rows_arrow,
    split_copy_request,
)
from threetears.core.backends.broker_generation import STAMP_S_MIN_FIELD, STAMPS_EPOCH_FIELD
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.sql import SLOW_GONE_STATEMENT, SqlL3Backend
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.schema_backed import INT_TYPE, JSONB_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, GONE_COLUMN, UntouchedScopesError, row_versions, wall_clock_ms
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.nats import Subject

_TX_ID = str(uuid.UUID("00000000-0000-4000-8000-000000000968"))

_PROJECTIONS = TableSchema(
    name="projections",
    primary_key=("join_state_code", "run_id", "geo_id"),
    columns=[
        Column("join_state_code", STRING_TYPE),
        Column("run_id", INT_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("value", INT_TYPE),
    ],
    row_epoch=row_versions("join_state_code"),
    l1_eviction=TEST_L1_TABLE,
)


#: a versioned table keyed by a jsonb column: its gone markers carry it
_DOC_KEYED = TableSchema(
    name="doc_keyed",
    primary_key=("scope", "doc"),
    columns=[Column("scope", STRING_TYPE), Column("doc", JSONB_TYPE), Column("value", INT_TYPE)],
    row_epoch=row_versions("scope"),
    l1_eviction=TEST_L1_TABLE,
)


class _Hub:
    def __init__(self, *, door: bool, json_vector: bool = False) -> None:
        self.begin: dict[str, Any] = {"success": True, "tx_id": _TX_ID, COPY_ARROW_FIELD: True}
        if door:
            self.begin[WRITE_ARROW_FIELD] = True
        if json_vector:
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
        reply: dict[str, Any] = self.begin if subject.path.endswith("tx.begin") else {"success": True, "row_count": 1}
        return json.dumps(reply).encode("utf-8")

    def proxy(self) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = AsyncMock(side_effect=self.request_raw)
        return NatsProxyL3Backend(
            nats_client=nats, namespace_prefix="test", agent_id="agent-123", identity_token=lambda: "token"
        )


def _stamp() -> int:
    """a row epoch of now, as a transaction's clock draws one. Drawn when the test runs: a commit refuses an epoch over
    five minutes old, so a constant fails on the real clock, and a clock read at import is outside any test, so testament
    then reuses no result of any test in the process."""
    return (wall_clock_ms() << 15) + 5


async def _marked(
    hub: _Hub,
    keys: list[tuple[Any, ...]],
    *,
    max_rows: int = 10,
    table: TableSchema = _PROJECTIONS,
    epoch: int | None = None,
) -> int:
    stamp = _stamp() if epoch is None else epoch
    proxy = hub.proxy()
    store = SqlL3Backend(proxy)
    store.register_schema(table.name, table)
    async with proxy.acquire() as conn, CallerTransaction(conn):
        marked: int = await store.mark_gone(table.name, keys, epoch=stamp, scope=None, max_rows=max_rows, conn=conn)
    return marked


def _copies(hub: _Hub) -> list[tuple[dict[str, Any], pa.Table]]:
    return [(body, rows) for subject, body, rows in hub.sent if subject.endswith("tx.copy")]


def _inserts(hub: _Hub, table: str) -> list[dict[str, Any]]:
    return [body for _subject, body, _rows in hub.sent if f"INSERT INTO {table}" in body.get("query", "")]


async def test_gone_markers_go_as_a_copy_that_appends_and_never_as_an_insert() -> None:
    hub = _Hub(door=True)
    keys = [("NC", 1, f"g{n}") for n in range(25)]
    stamp = _stamp()
    assert await _marked(hub, keys, epoch=stamp) == 25
    inserts = [body for _subject, body, _rows in hub.sent if "INSERT INTO projections" in body.get("query", "")]
    assert inserts == []
    copies = [(body, rows) for subject, body, rows in hub.sent if subject.endswith("tx.copy")]
    assert [rows.num_rows for _body, rows in copies] == [10, 10, 5]
    for body, rows in copies:
        assert body[APPEND_FIELD] is True
        assert (body[STAMPS_EPOCH_FIELD], body[STAMP_S_MIN_FIELD]) == (True, stamp)
        assert set(rows.column_names) >= {"join_state_code", "run_id", "geo_id", EPOCH_COLUMN, GONE_COLUMN}
        assert rows.column(GONE_COLUMN).to_pylist() == [True] * rows.num_rows
    sent = [key for _body, rows in copies for key in rows.column("geo_id").to_pylist()]
    assert sent == [key[2] for key in keys]


async def test_without_the_door_gone_markers_are_the_insert_as_before() -> None:
    hub = _Hub(door=False)
    assert await _marked(hub, [("NC", 1, "a"), ("NC", 1, "b")]) == 2
    assert [subject for subject, _body, _rows in hub.sent if subject.endswith("tx.copy")] == []
    [insert] = [body for _subject, body, _rows in hub.sent if "INSERT INTO projections" in body.get("query", "")]
    assert insert["query"].count("(") >= 3


def _slow() -> tuple[int, int]:
    def sample(name: str) -> int:
        return int(REGISTRY.get_sample_value(name, {"site": SLOW_GONE_STATEMENT}) or 0)

    return sample("threetears_slow_path_total"), sample("threetears_slow_path_rows_total")


async def test_gone_markers_by_copy_count_no_slow_path() -> None:
    before = _slow()
    await _marked(_Hub(door=True), [("NC", 1, "a"), ("NC", 1, "b")])
    assert _slow() == before


async def test_without_the_door_the_gone_markers_insert_is_counted_as_a_slow_path() -> None:
    calls, rows = _slow()
    await _marked(_Hub(door=False), [("NC", 1, "a"), ("NC", 1, "b")])
    assert _slow() == (calls + 1, rows + 2)


async def test_without_pyarrow_the_gone_markers_are_the_insert_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    # the INSERT needs no pyarrow: a process without it still marks the keys gone, counted
    monkeypatch.setattr("threetears.core.backends.sql.arrow_copy_available", lambda: False)
    hub = _Hub(door=True)
    calls, rows = _slow()
    assert await _marked(hub, [("NC", 1, "a"), ("NC", 1, "b")]) == 2
    assert [subject for subject, _body, _rows in hub.sent if subject.endswith("tx.copy")] == []
    [insert] = [body for _subject, body, _rows in hub.sent if "INSERT INTO projections" in body.get("query", "")]
    assert insert["params"][:3] == ["NC", 1, "a"]
    assert _slow() == (calls + 1, rows + 2)


async def test_gone_markers_handed_no_transaction_are_refused_before_anything_is_sent() -> None:
    """a contract, not a change: their scopes are touched only in a CallerTransaction, so no such write reaches the
    INSERT, nor needs a transaction of the store's own."""
    hub = _Hub(door=True)
    store = SqlL3Backend(hub.proxy())
    store.register_schema(_PROJECTIONS.name, _PROJECTIONS)
    with pytest.raises(UntouchedScopesError):
        await store.mark_gone("projections", [("NC", 1, "a")], epoch=_stamp(), scope=None, max_rows=10, conn=None)
    assert hub.sent == []


# -- a jsonb key column (write_arrow_json_vector) --------------------------------------------------------------------


async def test_gone_markers_with_a_jsonb_key_go_as_a_copy_that_appends_to_a_hub_that_announced_it() -> None:
    hub = _Hub(door=True, json_vector=True)
    before = _slow()
    keys = [("NC", {"k": n}) for n in range(3)]
    assert await _marked(hub, keys, table=_DOC_KEYED) == 3
    assert _inserts(hub, "doc_keyed") == []
    [(body, rows)] = _copies(hub)
    assert body[APPEND_FIELD] is True
    # the jsonb key as the text the hub casts: an Arrow string, never among the JSON columns
    assert rows.schema.field("doc").type == pa.string()
    assert body["columns"].index("doc") not in body[JSON_COLUMNS_FIELD]
    assert rows.column("doc").to_pylist() == [json.dumps({"k": n}) for n in range(3)]
    assert _slow() == before


async def test_gone_markers_with_a_jsonb_key_to_a_hub_without_it_are_the_insert_counted_with_that_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reasons: list[tuple[str, int, str]] = []
    monkeypatch.setattr(
        "threetears.core.backends.sql.slow_path", lambda site, rows, why: reasons.append((site, rows, why))
    )
    hub = _Hub(door=True)
    assert await _marked(hub, [("NC", {"k": 1}), ("NC", {"k": 2})], table=_DOC_KEYED) == 2
    assert _copies(hub) == []
    [insert] = _inserts(hub, "doc_keyed")
    assert "::jsonb" in insert["query"]
    assert reasons == [(SLOW_GONE_STATEMENT, 2, NO_JSON_VECTOR_DOOR)]


# -- past one request: the one halving of every door write ----------------------------------------------------------


async def test_gone_markers_past_one_request_are_halved_through_the_door_in_order() -> None:
    keys = [("NC", 1, f"g{n:04d}-" + "x" * 40) for n in range(400)]
    # the markers' Arrow as mark_gone builds it: the key, the epoch and gone true
    names = ["join_state_code", "run_id", "geo_id", EPOCH_COLUMN, GONE_COLUMN]
    stamp = _stamp()
    records = [(*key, stamp, True) for key in keys]
    whole = len(copy_rows_arrow(names, records).ipc)
    half = max(len(copy_rows_arrow(names, part).ipc) for part in (records[:200], records[200:]))
    assert half < whole
    hub = _Hub(door=True, json_vector=True)
    hub.begin["max_request_bytes"] = 64 * 1024 + half
    before = _slow()
    assert await _marked(hub, keys, max_rows=1000, table=_PROJECTIONS, epoch=stamp) == 400
    copies = _copies(hub)
    assert _inserts(hub, "projections") == []
    assert all(rows is not None for _body, rows in copies)
    assert [key for _body, rows in copies for key in rows.column("geo_id").to_pylist()] == [key[2] for key in keys]
    assert _slow() == before
