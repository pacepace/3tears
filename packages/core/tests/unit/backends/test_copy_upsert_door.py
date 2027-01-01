"""an upsert's rows through the rail's copy (``_ProxyConnection.copy_records_to_table`` with ``conflict_columns``): only
as the Arrow write door's envelope, only to a hub that announced the door (``write_arrow``), else nothing sent and the
typed "no door" answer (``ArrowWriteDoorClosedError``).

Each test drives the proxy's own request path against a broker that keeps every request's body as the hub receives it
(an Arrow copy's envelope read from its frame), no database.
"""

from __future__ import annotations

import json
import pickle
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from threetears.core.backends.arrow_copy import (
    CONFLICT_COLUMNS_FIELD,
    COPY_ARROW_FIELD,
    ON_CONFLICT_FIELD,
    UPDATE_COLUMNS_FIELD,
    WRITE_ARROW_FIELD,
    ArrowWriteDoorClosedError,
    split_copy_request,
)
from threetears.core.backends.broker_generation import STAMP_S_MIN_FIELD, STAMPS_EPOCH_FIELD, stamping_write
from threetears.core.backends.nats_proxy import CONSTRAINT_VIOLATION_ERROR_CODE, NatsProxyL3Backend
from threetears.nats import Subject

_TX_ID = str(uuid.UUID("00000000-0000-4000-8000-000000000966"))
_BEGIN = {"success": True, "tx_id": _TX_ID, COPY_ARROW_FIELD: True}
_BEGIN_DOOR = {**_BEGIN, WRITE_ARROW_FIELD: True}
_COMMIT = {"success": True}
#: a row epoch (``wall_ms << 15 | logical``), a constant: a clock read at import is outside any test, and testament then
#: reuses no result of any test in the process
_STAMP = (1_798_000_000_000 << 15) + 3


class _Broker:
    """answers each request with the next scripted reply, and keeps each request's body and whether it was Arrow."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.replies = list(replies)
        self.sent: list[tuple[str, dict[str, Any], bool]] = []

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        del timeout
        framed = split_copy_request(payload)
        body = json.loads(bytes(framed[0]) if framed is not None else payload)
        self.sent.append((str(subject), body, framed is not None))
        return json.dumps(self.replies.pop(0)).encode("utf-8")

    def proxy(self) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = AsyncMock(side_effect=self.request_raw)
        return NatsProxyL3Backend(
            nats_client=nats, namespace_prefix="test", agent_id="agent-123", identity_token=lambda: "token"
        )

    def copies(self) -> list[tuple[dict[str, Any], bool]]:
        return [(body, arrow) for subject, body, arrow in self.sent if subject.endswith("l3.tx.copy")]


_COLUMNS = ["run_id", "state", "votes"]
_RECORDS = [("r1", "NC", 10), ("r2", "PA", 20), ("r3", "GA", 30)]


async def test_an_ignore_upsert_goes_as_one_arrow_envelope_with_an_empty_update_list_and_the_stamp() -> None:
    broker = _Broker(_BEGIN_DOOR, {"success": True, "row_count": 2}, _COMMIT)
    proxy = broker.proxy()
    async with proxy.transaction() as conn:
        with stamping_write(_STAMP):
            tag = await conn.copy_records_to_table(
                "runs", records=_RECORDS, columns=_COLUMNS, conflict_columns=["run_id"], update_columns=[]
            )
    [(body, arrow)] = broker.copies()
    assert arrow
    assert body[ON_CONFLICT_FIELD] == "update"
    assert body[CONFLICT_COLUMNS_FIELD] == ["run_id"]
    assert body[UPDATE_COLUMNS_FIELD] == []
    assert (body[STAMPS_EPOCH_FIELD], body[STAMP_S_MIN_FIELD]) == (True, _STAMP)
    assert body["columns"] == _COLUMNS
    # the rows the hub's statement counted, a held row it left alone not among them
    assert tag == "COPY 2"


async def test_an_update_list_is_carried_exactly() -> None:
    broker = _Broker(_BEGIN_DOOR, {"success": True, "row_count": 3}, _COMMIT)
    proxy = broker.proxy()
    async with proxy.transaction() as conn:
        await conn.copy_records_to_table(
            "runs", records=_RECORDS, columns=_COLUMNS, conflict_columns=["run_id"], update_columns=["votes", "state"]
        )
    [(body, arrow)] = broker.copies()
    assert arrow
    assert body[UPDATE_COLUMNS_FIELD] == ["votes", "state"]
    assert body[CONFLICT_COLUMNS_FIELD] == ["run_id"]


async def test_without_the_door_nothing_is_sent_and_the_caller_hears_no_door() -> None:
    broker = _Broker(_BEGIN, _COMMIT)
    proxy = broker.proxy()
    async with proxy.transaction() as conn:
        with pytest.raises(ArrowWriteDoorClosedError) as closed:
            await conn.copy_records_to_table(
                "runs", records=_RECORDS, columns=_COLUMNS, conflict_columns=["run_id"], update_columns=[]
            )
    assert broker.copies() == []
    assert closed.value.reason == "the hub announced no arrow write door"


async def test_rows_past_the_budget_send_nothing_and_never_a_json_request_with_conflict_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _Broker(_BEGIN_DOOR, _COMMIT)
    proxy = broker.proxy()
    async with proxy.transaction() as conn:
        monkeypatch.setattr(conn, "copy_budget_bytes", lambda: 64)
        with pytest.raises(ArrowWriteDoorClosedError) as closed:
            await conn.copy_records_to_table(
                "runs", records=_RECORDS, columns=_COLUMNS, conflict_columns=["run_id"], update_columns=["votes"]
            )
    assert broker.copies() == []
    assert closed.value.reason == "the arrow rows are past the request budget"


async def test_a_plain_copy_as_json_never_carries_the_conflict_fields() -> None:
    # a hub that reads no Arrow copy: the copy goes as JSON, and no field of an upsert rides on it
    broker = _Broker({"success": True, "tx_id": _TX_ID}, {"success": True, "row_count": 3}, _COMMIT)
    proxy = broker.proxy()
    async with proxy.transaction() as conn:
        await conn.copy_records_to_table("runs", records=_RECORDS, columns=_COLUMNS)
    [(body, arrow)] = broker.copies()
    assert not arrow
    assert not {ON_CONFLICT_FIELD, CONFLICT_COLUMNS_FIELD, UPDATE_COLUMNS_FIELD} & body.keys()


async def test_an_update_list_with_no_conflict_target_is_refused_before_anything_is_sent() -> None:
    broker = _Broker(_BEGIN_DOOR, _COMMIT)
    proxy = broker.proxy()
    async with proxy.transaction() as conn:
        with pytest.raises(ValueError, match="update_columns are an upsert's"):
            await conn.copy_records_to_table("runs", records=_RECORDS, columns=_COLUMNS, update_columns=["votes"])
        with pytest.raises(ValueError, match="an append is no upsert"):
            await conn.copy_records_to_table(
                "runs", records=_RECORDS, columns=_COLUMNS, conflict_columns=["run_id"], append=True
            )
    assert broker.copies() == []


async def test_a_held_key_through_the_door_raises_the_asyncpg_error_the_insert_raised() -> None:
    violation = {
        "success": False,
        "error_code": CONSTRAINT_VIOLATION_ERROR_CODE,
        "error_message": 'duplicate key value violates unique constraint "runs_pkey"',
        "sqlstate": "23505",
        "constraint_name": "runs_pkey",
        "table_name": "runs",
    }
    for door in (True, False):
        broker = _Broker(_BEGIN_DOOR, violation, {"success": True})
        proxy = broker.proxy()
        with pytest.raises(asyncpg.UniqueViolationError) as raised:
            async with proxy.transaction() as conn:
                if door:
                    await conn.copy_records_to_table(
                        "runs", records=_RECORDS, columns=_COLUMNS, conflict_columns=["run_id"], update_columns=[]
                    )
                else:
                    await conn.execute("INSERT INTO runs (run_id, state, votes) VALUES ($1, $2, $3)", "r1", "NC", 1)
        assert raised.value.constraint_name == "runs_pkey"


def test_a_closed_door_crosses_a_process_whole() -> None:
    """the refusal a worker raises comes back pickled as itself: its type, text, reason and budget."""
    refused = ArrowWriteDoorClosedError("no door", reason="no_door", past_budget=True)
    back = pickle.loads(pickle.dumps(refused))
    assert type(back) is ArrowWriteDoorClosedError
    assert str(back) == "no door"
    assert (back.reason, back.past_budget) == ("no_door", True)
