"""
the stream's HTTP door for an agent that works an inbox (requests/stream.py), and v007's statements.

what is pinned: an event from an inbox says which, whose copy it is and its hand-over number; the confirmation and the
read name all of it, an old number is refused with 409, and a read without one is no request at all; an app that names
no inboxes sees the events and answers it always had.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID

import pytest

from threetears.conversations.requests import (
    Address,
    DeliverySender,
    DeliveryStatus,
    MemoryRequestStore,
    NewRequest,
    RequestBroker,
    RequestKind,
    SessionVerifier,
    StreamChannel,
    delivery_body,
    register_requests,
    stream_app,
)
from threetears.core.data.migrations import MigrationRunner

from .inbox_rules import StaticInboxes, inbox
from .static_resolver import StaticAddressResolver

_CUSTOMER = UUID("01930000-0000-7000-8003-000000000001")
_ASKER = Address.agent(UUID("01930000-0000-7000-8003-000000000002"))
_ANN = Address.agent(UUID("01930000-0000-7000-8003-000000000003"))
_REVIEWS = inbox("reviews")


async def _call(app: Any, method: str, path: str, *, body: bytes = b"", until: int = 0) -> tuple[int, list[bytes]]:
    """drive the door, confirming; an open stream is left after ``until`` body chunks."""
    sent: list[dict[str, Any]] = []
    asked, done = iter([{"type": "http.request", "body": body, "more_body": False}]), asyncio.Event()

    async def receive() -> dict[str, Any]:
        for message in asked:
            return message
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if until and sum(1 for each in sent if each["type"] == "http.response.body") >= until:
            done.set()

    scope = {"type": "http", "method": method, "path": path, "headers": [(b"x-confirm-receipt", b"yes")]}
    await asyncio.wait_for(app(scope, receive, send), timeout=5)
    status = next(each["status"] for each in sent if each["type"] == "http.response.start")
    return status, [each.get("body", b"") for each in sent if each["type"] == "http.response.body"]


class _Door:
    """an app's door for one agent, with or without inboxes."""

    def __init__(self, rules: StaticInboxes | None) -> None:
        self.store = MemoryRequestStore()
        self.broker = RequestBroker(
            store=self.store, resolver=StaticAddressResolver(), verifier=SessionVerifier(), inboxes=rules
        )
        stream = StreamChannel(heartbeat=0.05)
        sender = DeliverySender(broker=self.broker, store=self.store, routes={"agent": stream}, worker="pod-a")
        self.broker.add_listener(sender)

        async def authenticate(headers: Any) -> tuple[UUID, Address] | None:
            return _CUSTOMER, _ANN

        self.app = stream_app(channel=stream, sender=sender, broker=self.broker, authenticate=authenticate)

    async def say(self, to: Address, kind: RequestKind = RequestKind.MESSAGE) -> UUID:
        new = NewRequest(customer_id=_CUSTOMER, kind=kind, asker=_ASKER, to=[to], text="hello")
        return (await self.broker.record(new)).request_id

    async def first(self) -> str:
        """the first thing an open stream is told."""
        _, chunks = await _call(self.app, "GET", "/stream", until=2)
        return chunks[1].decode()

    async def post(self, path: str, **said: Any) -> int:
        return (await _call(self.app, "POST", f"/stream/{path}", body=json.dumps(said).encode()))[0]


async def test_a_message_from_an_inbox_is_confirmed_and_read_by_its_number() -> None:
    door = _Door(StaticInboxes({_REVIEWS: [_ANN]}))
    request_id = str(await door.say(_REVIEWS))
    body = json.loads((await door.first()).split("data: ", 1)[1])
    assert (body["to"], body["inbox"], body["delivery_id"]) == (str(_REVIEWS), str(_REVIEWS), request_id)
    number, to = body["handover"], body["to"]
    assert await door.post("received", delivery_id=request_id, handover=number) == 409  # it has no copy of its own
    assert await door.post("received", delivery_id=request_id, handover=number, to="nowhere") == 422
    assert await door.post("read", request_id=request_id, to=to, handover=number) == 409  # not confirmed yet
    assert await door.post("received", delivery_id=request_id, handover=number, to=to) == 200
    assert await door.post("read", request_id=request_id, to=to) == 422
    assert await door.post("read", request_id=request_id, to=to, handover=number + 1) == 409
    assert await door.post("read", request_id=request_id, to=to, handover=number) == 200
    (row,) = await door.store.deliveries(_CUSTOMER, UUID(request_id))
    assert row.status is DeliveryStatus.READ and row.taken_by == _ANN


async def test_an_answer_or_read_frees_the_agent_for_the_next_at_once() -> None:
    """with looks far apart, the next question of the inbox comes because the last was read."""
    door = _Door(StaticInboxes({_REVIEWS: [_ANN]}))
    first, second = [str(await door.say(_REVIEWS, RequestKind.QUESTION)) for _ in range(2)]
    got: asyncio.Queue[str] = asyncio.Queue()
    gone = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if b"data: " in message.get("body", b""):
            got.put_nowait(json.loads(message["body"].decode().split("data: ", 1)[1])["request_id"])

    scope = {"type": "http", "method": "GET", "path": "/stream", "headers": [(b"x-confirm-receipt", b"yes")]}
    following: asyncio.Future[None] = asyncio.ensure_future(door.app(scope, receive, send))
    assert await asyncio.wait_for(got.get(), 2) == first
    assert await door.post("received", delivery_id=first, handover=1, to=str(_REVIEWS)) == 200
    await asyncio.sleep(0.1)
    assert got.empty()
    assert await door.post("read", request_id=first, handover=1, to=str(_REVIEWS)) == 200
    assert await asyncio.wait_for(got.get(), 2) == second
    gone.set()
    await following


async def test_an_app_with_no_inboxes_sees_what_it_always_did() -> None:
    door = _Door(None)
    shared, own = await door.say(_REVIEWS), str(await door.say(_ANN))
    body = json.loads((await door.first()).split("data: ", 1)[1])
    assert body["request_id"] == own and not {"inbox", "from_inbox"} & body.keys()
    assert await door.post("received", delivery_id=own, handover=body["handover"]) == 200
    assert await door.post("read", request_id=own, handover=body["handover"] + 1) == 409
    assert await door.post("read", request_id=own) == 200
    (row,) = await door.store.deliveries(_CUSTOMER, shared)
    assert row.status is DeliveryStatus.PENDING and row.taken_by is None
    # the app's own sender takes a right's row as before, and no agent can be named for it
    assert await door.broker.claim_delivery(_CUSTOMER, shared, _REVIEWS, worker="chat", taken_by=_ANN) is None
    claimed = await door.broker.claim_delivery(_CUSTOMER, shared, _REVIEWS, worker="chat")
    assert claimed is not None and (claimed.handover, claimed.taken_by) == (0, None)


@pytest.mark.parametrize("named", [True, False])
async def test_an_agent_reached_through_a_right_is_told_of_an_inbox_only_when_it_is_one(named: bool) -> None:
    """an app that names no inboxes sends to a right's holders as it always did, and the event says nothing new."""

    class _Holders(StaticAddressResolver):
        async def expand(self, customer_id: UUID, address: Address) -> tuple[Address, ...]:
            return (_ANN,) if address == _REVIEWS else await super().expand(customer_id, address)

    store = MemoryRequestStore()
    rules = StaticInboxes({_REVIEWS: [_ANN]}) if named else None
    broker = RequestBroker(store=store, resolver=_Holders(), verifier=SessionVerifier(), inboxes=rules)
    request = await broker.record(
        NewRequest(customer_id=_CUSTOMER, kind=RequestKind.MESSAGE, asker=_ASKER, to=[_REVIEWS], text="hello")
    )
    (row,) = await store.deliveries(_CUSTOMER, request.request_id)
    assert row.recipient == _ANN
    assert delivery_body(request, row).get("inbox") == (str(_REVIEWS) if named else None)
    assert ("inbox" in request.recipients[0].to_json()) is named


@pytest.mark.asyncio
async def test_v007_only_adds_and_can_run_again() -> None:
    executed: list[str] = []

    class _Store:
        async def execute(self, sql: str, *params: Any) -> None:
            executed.append(sql)

    await register_requests(MigrationRunner()).versions[7](_Store())  # type: ignore[arg-type]
    assert len(executed) == 11
    assert all("ADD COLUMN IF NOT EXISTS" in sql or "CREATE INDEX IF NOT EXISTS" in sql for sql in executed)
    assert not any("NOT NULL" in sql for sql in executed if "ADD COLUMN" in sql)
