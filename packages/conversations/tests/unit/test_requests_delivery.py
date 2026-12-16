"""
requests pushed to their recipients (requests/delivery.py, requests/stream.py).

what is pinned: the broker announces recorded, answered, settled, withdrawn and expired to its listeners, a
listener's failure never reaches the broker's caller; the sender claims each delivery once, sends it through the
channel routed for the recipient (exact address before kind) and records sent with the channel's name; nobody
there or a failed send leaves it pending for the sweep, a refusal marks it failed, a request settled first is
not sent; an agent that asked hears when its request is answered or settles; the stream channel sends what was
pending when a recipient opens its stream, and its HTTP door streams server-sent events and marks one read.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID

import pytest

from threetears.conversations.requests import (
    Address,
    Answerer,
    ConversationRequest,
    Delivery,
    DeliveryChannel,
    DeliveryRefused,
    DeliverySender,
    DeliveryStatus,
    MemoryRequestStore,
    NewRequest,
    Notice,
    RequestBroker,
    RequestEvent,
    RequestKind,
    SessionVerifier,
    StreamChannel,
    channel_class,
    register_channel,
    stream_app,
)
from .static_resolver import StaticAddressResolver

_CUSTOMER = UUID("01930000-0000-7000-8003-000000000001")
_ASKER = Address.agent(UUID("01930000-0000-7000-8003-000000000002"))
_HELPER = Address.agent(UUID("01930000-0000-7000-8003-000000000003"))
_ALICE = Address.user(UUID("01930000-0000-7000-8003-000000000004"))


class _Channel(DeliveryChannel):
    """a channel that records what it is handed and answers as told."""

    def __init__(self, name: str = "fake", *, there: bool = True, fail: BaseException | None = None) -> None:
        self.name = name
        self.there = there
        self.fail = fail
        self.sent: list[tuple[ConversationRequest, Delivery]] = []
        self.notices: list[Notice] = []

    async def send(self, request: ConversationRequest, delivery: Delivery) -> bool:
        if self.fail is not None:
            raise self.fail
        if self.there:
            self.sent.append((request, delivery))
        return self.there

    async def notify(self, notice: Notice) -> bool:
        self.notices.append(notice)
        return True


class _Listener:
    """a listener that keeps every event, or raises."""

    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[RequestEvent] = []
        self.fail = fail

    async def on_event(self, event: RequestEvent) -> None:
        if self.fail:
            raise RuntimeError("the listener broke")
        self.events.append(event)


def _world(routes: dict[str, Any]) -> tuple[RequestBroker, MemoryRequestStore, DeliverySender]:
    store = MemoryRequestStore()
    broker = RequestBroker(store=store, resolver=StaticAddressResolver(), verifier=SessionVerifier())
    sender = DeliverySender(broker=broker, store=store, routes=routes, worker="pod-a")
    broker.add_listener(sender)
    return broker, store, sender


def _question(to: Address = _HELPER, text: str = "Which tile is hers?") -> NewRequest:
    return NewRequest(customer_id=_CUSTOMER, kind=RequestKind.QUESTION, asker=_ASKER, to=[to], text=text)


async def _row(store: MemoryRequestStore, request: ConversationRequest) -> Delivery:
    return (await store.deliveries(request.customer_id, request.request_id))[0]


class TestAnnounce:
    async def test_every_step_is_announced_and_a_failing_listener_is_contained(self) -> None:
        heard, broken = _Listener(), _Listener(fail=True)
        store = MemoryRequestStore()
        broker = RequestBroker(
            store=store, resolver=StaticAddressResolver(), verifier=SessionVerifier(), listeners=[broken, heard]
        )
        asked = await broker.record(_question(to=_ALICE))
        await broker.answer(_CUSTOMER, asked.request_id, Answerer(address=_ALICE, proved_by="session"), text="3")
        second = await broker.record(_question(to=_ALICE))
        await broker.withdraw(_CUSTOMER, second.request_id, by=_ASKER)
        kinds = [e.kind for e in heard.events]
        assert kinds == ["recorded", "answered", "settled", "recorded", "withdrawn"]
        assert len(heard.events[0].deliveries) == 1 and heard.events[1].answer is not None
        assert heard.events[2].by == _ALICE


class TestSender:
    async def test_a_recorded_request_goes_through_the_recipients_channel(self) -> None:
        exact, by_kind = _Channel("exact"), _Channel("by-kind")
        broker, store, _ = _world({str(_HELPER): exact, "agent": by_kind})
        asked = await broker.record(_question())
        row = await _row(store, asked)
        assert row.status is DeliveryStatus.SENT and row.channel == "exact" and row.claimed_by == "pod-a"
        assert [d.recipient for _, d in exact.sent] == [_HELPER] and not by_kind.sent

    async def test_nobody_there_waits_pending_and_the_sweep_sends_it(self) -> None:
        channel = _Channel(there=False)
        broker, store, sender = _world({"agent": channel})
        asked = await broker.record(_question())
        assert (await _row(store, asked)).status is DeliveryStatus.PENDING
        channel.there = True
        moved = await sender.sweep(recipient=_HELPER)
        assert [d.status for d in moved] == [DeliveryStatus.SENT] and len(channel.sent) == 1
        assert await sender.sweep() == []  # sent once

    async def test_rows_nobody_sends_never_starve_the_sweep(self) -> None:
        """a person's rows (no channel: read on a page) stay pending for good; read oldest first, more of them than
        the sweep's limit hid every agent's row behind them, and agents' news was never sent."""
        channel = _Channel(there=False)
        broker, store, sender = _world({"agent": channel})
        for _ in range(3):
            await broker.record(_question(to=_ALICE))
        asked = await broker.record(_question())
        channel.there = True
        moved = await sender.sweep(limit=2)
        assert [d.request_id for d in moved] == [asked.request_id] and len(channel.sent) == 1
        assert await store.pending_deliveries(limit=10, routed={"user"}) != []
        assert await store.pending_deliveries(limit=10, routed={str(_HELPER)}) == []

    async def test_a_failed_send_is_retried_and_a_refusal_is_final(self) -> None:
        flaky = _Channel(fail=RuntimeError("the socket closed"))
        broker, store, sender = _world({"agent": flaky})
        asked = await broker.record(_question())
        assert (await _row(store, asked)).status is DeliveryStatus.PENDING
        flaky.fail = DeliveryRefused("no such agent here")
        await sender.sweep()
        row = await _row(store, asked)
        assert row.status is DeliveryStatus.FAILED and row.failure == "no such agent here"

    async def test_a_request_settled_before_it_went_is_not_sent(self) -> None:
        channel = _Channel(there=False)
        broker, store, sender = _world({"agent": channel})
        asked = await broker.record(_question())
        await broker.withdraw(_CUSTOMER, asked.request_id, by=_ASKER)
        channel.there = True
        await sender.sweep()
        row = await _row(store, asked)
        assert row.status is DeliveryStatus.FAILED and "withdrawn" in (row.failure or "") and not channel.sent

    async def test_an_agent_that_asked_hears_the_answer_and_the_settling(self) -> None:
        mine = _Channel("asker")
        broker, store, _ = _world({str(_ASKER): mine})
        asked = await broker.record(_question(to=_ALICE))  # nothing routed for people: stays pending
        assert (await _row(store, asked)).status is DeliveryStatus.PENDING
        await broker.answer(_CUSTOMER, asked.request_id, Answerer(address=_ALICE, proved_by="session"), text="tile 3")
        assert [n.event for n in mine.notices] == ["answered", "settled"]
        assert mine.notices[-1].answer is not None and mine.notices[-1].answer.text == "tile 3"
        assert mine.notices[-1].by == _ALICE

    async def test_an_asker_withdrawing_its_own_request_is_not_told(self) -> None:
        mine = _Channel("asker")
        broker, _, _ = _world({str(_ASKER): mine})
        asked = await broker.record(_question(to=_ALICE))
        await broker.withdraw(_CUSTOMER, asked.request_id, by=_ASKER)
        assert mine.notices == []


class TestRegistry:
    def test_the_stream_channel_is_registered_and_names_are_unique(self) -> None:
        assert channel_class("stream") is StreamChannel
        register_channel("stream", StreamChannel)  # the same class again: fine
        with pytest.raises(ValueError):
            register_channel("stream", _Channel)
        with pytest.raises(KeyError):
            channel_class("carrier-pigeon")


class TestStream:
    async def test_opening_the_stream_sends_what_was_pending(self) -> None:
        stream = StreamChannel(heartbeat=0.05)
        broker, store, sender = _world({"agent": stream})
        asked = await broker.record(_question())
        assert (await _row(store, asked)).status is DeliveryStatus.PENDING  # nobody connected yet
        got: list[dict[str, Any] | None] = []
        follow = stream.follow(_HELPER, on_open=lambda: sender.sweep(recipient=_HELPER))
        got.append(await anext(follow))
        assert got[0] is not None and got[0]["type"] == "delivery" and got[0]["request_id"] == str(asked.request_id)
        assert got[0]["text"] == "Which tile is hers?" and got[0]["from"] == str(_ASKER)
        assert (await _row(store, asked)).status is DeliveryStatus.SENT and stream.connected(_HELPER)
        assert await anext(follow) is None  # an idle stream keeps alive
        later = await broker.record(_question(text="And this one?"))
        nxt = await anext(follow)
        assert nxt is not None and nxt["request_id"] == str(later.request_id)
        await follow.aclose()
        assert not stream.connected(_HELPER)

    async def test_a_route_may_name_a_registered_channel(self) -> None:
        broker, store, sender = _world({"agent": "stream"})
        asked = await broker.record(_question())
        channel = sender.channel_for(_HELPER)
        assert channel is not None and channel.name == "stream"
        assert (await _row(store, asked)).status is DeliveryStatus.PENDING  # made, nobody following yet


async def _asgi(
    app: Any, method: str, path: str, *, key: str = "good", body: bytes = b"", until: int = 0
) -> tuple[int, list[bytes]]:
    """drive the ASGI app; stop the stream after ``until`` body chunks."""
    sent: list[dict[str, Any]] = []
    done = asyncio.Event()
    first = True

    async def receive() -> dict[str, Any]:
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": body, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if until and sum(1 for m in sent if m["type"] == "http.response.body") >= until:
            done.set()

    scope = {"type": "http", "method": method, "path": path, "headers": [(b"authorization", f"Bearer {key}".encode())]}
    await asyncio.wait_for(app(scope, receive, send), timeout=5)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, [m.get("body", b"") for m in sent if m["type"] == "http.response.body"]


class TestStreamDoor:
    async def test_the_door_streams_events_and_marks_one_read(self) -> None:
        stream = StreamChannel(heartbeat=5)
        broker, store, sender = _world({"agent": stream})
        asked = await broker.record(_question())

        async def authenticate(headers: Any) -> tuple[UUID, Address] | None:
            return (_CUSTOMER, _HELPER) if headers.get("authorization") == "Bearer good" else None

        app = stream_app(channel=stream, sender=sender, broker=broker, authenticate=authenticate)
        assert (await _asgi(app, "GET", "/stream", key="bad"))[0] == 401
        status, chunks = await _asgi(app, "GET", "/stream", until=2)
        assert status == 200 and chunks[0] == b": open\n\n"
        event = chunks[1].decode()
        assert event.startswith("event: delivery\n") and str(asked.request_id) in event
        assert (await _row(store, asked)).status is DeliveryStatus.SENT
        body = json.dumps({"request_id": str(asked.request_id)}).encode()
        status, out = await _asgi(app, "POST", "/stream/read", body=body)
        assert status == 200 and json.loads(out[0]) == {"status": "read"}
        assert (await _row(store, asked)).status is DeliveryStatus.READ
        assert (await _asgi(app, "POST", "/stream/read", body=b"{}"))[0] == 422
