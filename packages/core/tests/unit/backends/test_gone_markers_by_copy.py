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

import pyarrow.ipc as pa_ipc
from threetears.core.backends.arrow_copy import APPEND_FIELD, COPY_ARROW_FIELD, WRITE_ARROW_FIELD, split_copy_request
from threetears.core.backends.broker_generation import STAMP_S_MIN_FIELD, STAMPS_EPOCH_FIELD
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, GONE_COLUMN, row_versions, wall_clock_ms
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.nats import Subject

_TX_ID = str(uuid.UUID("00000000-0000-4000-8000-000000000968"))
_STAMP = (wall_clock_ms() << 15) + 5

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


class _Hub:
    def __init__(self, *, door: bool) -> None:
        self.begin: dict[str, Any] = {"success": True, "tx_id": _TX_ID, COPY_ARROW_FIELD: True}
        if door:
            self.begin[WRITE_ARROW_FIELD] = True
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


async def _marked(hub: _Hub, keys: list[tuple[Any, ...]], *, max_rows: int = 10) -> int:
    proxy = hub.proxy()
    store = SqlL3Backend(proxy)
    store.register_schema(_PROJECTIONS.name, _PROJECTIONS)
    async with proxy.acquire() as conn, CallerTransaction(conn):
        marked: int = await store.mark_gone("projections", keys, epoch=_STAMP, scope=None, max_rows=max_rows, conn=conn)
    return marked


async def test_gone_markers_go_as_a_copy_that_appends_and_never_as_an_insert() -> None:
    hub = _Hub(door=True)
    keys = [("NC", 1, f"g{n}") for n in range(25)]
    assert await _marked(hub, keys) == 25
    inserts = [body for _subject, body, _rows in hub.sent if "INSERT INTO projections" in body.get("query", "")]
    assert inserts == []
    copies = [(body, rows) for subject, body, rows in hub.sent if subject.endswith("tx.copy")]
    assert [rows.num_rows for _body, rows in copies] == [10, 10, 5]
    for body, rows in copies:
        assert body[APPEND_FIELD] is True
        assert (body[STAMPS_EPOCH_FIELD], body[STAMP_S_MIN_FIELD]) == (True, _STAMP)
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
