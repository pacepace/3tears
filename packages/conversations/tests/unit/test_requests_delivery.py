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
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
    RequestStatus,
    SessionVerifier,
    StreamChannel,
    channel_class,
    delivery_body,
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


class _Pod:
    """one confirming receiver's stream in a process: what it got, and the confirmations it makes."""

    def __init__(self, world: tuple[RequestBroker, MemoryRequestStore, DeliverySender], stream: StreamChannel) -> None:
        self.broker, _, self.sender = world
        self.stream = stream
        self.events = stream.follow(_HELPER, look=lambda: self.sender.sweep(recipient=_HELPER), confirms=True)

    async def got(self) -> dict[str, Any] | None:
        return await asyncio.wait_for(anext(self.events), timeout=5)

    async def confirm(self, body: dict[str, Any] | None) -> Delivery | None:
        assert body is not None
        row = await self.broker.confirm_delivery(
            _CUSTOMER, UUID(body["delivery_id"]), _HELPER, handover=body["handover"], channel="stream"
        )
        self.stream.wake(_HELPER)
        return row


def _note(text: str, conversation: UUID | None = None) -> NewRequest:
    return NewRequest(
        customer_id=_CUSTOMER,
        kind=RequestKind.MESSAGE,
        asker=_ASKER,
        to=[_HELPER],
        text=text,
        conversation_id=conversation,
    )


class TestConfirmedStream:
    async def test_a_copy_is_sent_only_once_its_receiver_says_it_has_it(self) -> None:
        stream = StreamChannel(heartbeat=5)
        world = _world({"agent": stream})
        broker, store, _ = world
        asked = await broker.record(_question())
        pod = _Pod(world, stream)
        body = await pod.got()
        row = await _row(store, asked)
        assert body is not None and body["handover"] == 1 and row.status is DeliveryStatus.CLAIMED
        sent = await pod.confirm(body)
        assert sent is not None and sent.status is DeliveryStatus.SENT and sent.channel == "stream"
        await pod.events.aclose()

    async def test_a_conversation_waits_for_each_confirmation(self) -> None:
        stream = StreamChannel(heartbeat=0.05)
        world = _world({"agent": stream})
        talk = UUID("01930000-0000-7000-8003-0000000000aa")
        pod = _Pod(world, stream)
        opening = asyncio.ensure_future(pod.got())
        await asyncio.sleep(0)
        for text in ("one", "two"):
            await world[0].record(_note(text, talk))
        first = await opening
        assert first is not None and first["text"] == "one"
        assert await pod.got() is None  # the second waits
        await pod.confirm(first)
        second = await pod.got()
        assert second is not None and second["text"] == "two"
        await pod.events.aclose()

    async def test_a_receiver_that_does_not_confirm_is_marked_sent_as_it_is_pushed(self) -> None:
        stream = StreamChannel(heartbeat=5)
        broker, store, sender = _world({"agent": stream})
        talk = UUID("01930000-0000-7000-8003-0000000000ab")
        rows = [await broker.record(_note(text, talk)) for text in ("one", "two")]
        follow = stream.follow(_HELPER, look=lambda: sender.sweep(recipient=_HELPER))
        bodies = [await anext(follow), await anext(follow)]
        assert [b["text"] for b in bodies if b is not None] == ["one", "two"]
        assert [(await _row(store, r)).status for r in rows] == [DeliveryStatus.SENT] * 2
        await follow.aclose()

    async def test_a_row_with_no_stream_here_is_left_untouched(self) -> None:
        """claiming and giving it back would take it from the process that can hand it over, and lose its place."""
        broker, store, sender = _world({"agent": StreamChannel()})
        asked = await broker.record(_question())
        before = await _row(store, asked)
        assert await sender.sweep() == [] and await sender.sweep(recipient=_HELPER) == []
        assert await sender.deliver(asked, before) is None
        assert await _row(store, asked) == before

    async def test_rows_waiting_for_a_stream_elsewhere_never_starve_another_channel(self) -> None:
        chat = _Channel(there=False)
        broker, _, sender = _world({str(_HELPER): StreamChannel(), "agent": chat})
        for _ in range(3):
            await broker.record(_question())
        other = Address.agent(UUID("01930000-0000-7000-8003-000000000009"))
        asked = await broker.record(_question(to=other))
        chat.there = True
        assert [row.request_id for row in await sender.sweep(limit=2)] == [asked.request_id]

    async def test_the_sweep_hands_over_to_every_open_stream(self) -> None:
        stream = StreamChannel(heartbeat=0.05)
        broker, store, sender = _world({"agent": stream})
        asked = await broker.record(_question())
        follow = stream.follow(_HELPER)  # nothing looks for it
        assert await anext(follow) is None
        assert [row.request_id for row in await sender.sweep()] == [asked.request_id]
        assert (await _row(store, asked)).status is DeliveryStatus.SENT
        await follow.aclose()

    async def test_a_look_that_fails_leaves_the_stream_open_and_is_made_again(self) -> None:
        stream = StreamChannel(heartbeat=5, look_every=0.05)
        broker, _, sender = _world({"agent": stream})
        asked = await broker.record(_question())
        tries: list[int] = []

        async def look() -> object:
            tries.append(1)
            if len(tries) == 1:
                raise RuntimeError("the database went away")
            return await sender.sweep(recipient=_HELPER)

        follow = stream.follow(_HELPER, look=look, confirms=True)
        body = await asyncio.wait_for(anext(follow), timeout=5)
        assert body is not None and body["request_id"] == str(asked.request_id) and len(tries) >= 2
        await follow.aclose()

    async def test_a_full_stream_claims_no_more_than_it_holds(self) -> None:
        stream = StreamChannel(heartbeat=5)
        broker, store, sender = _world({"agent": stream})
        for n in range(1005):
            await broker.record(_note(str(n)))
        follow = stream.follow(_HELPER, look=lambda: sender.sweep(recipient=_HELPER), confirms=True)
        first = await anext(follow)
        assert first is not None and first["text"] == "0"
        assert len(await store.claims_of(["pod-a"])) == 1000
        await follow.aclose()


def _keeping_world(routes: dict[str, Any]) -> tuple[RequestBroker, MemoryRequestStore, DeliverySender]:
    """a world whose agents are told of answers by stored messages."""
    store = MemoryRequestStore()
    broker = RequestBroker(
        store=store,
        resolver=StaticAddressResolver(),
        verifier=SessionVerifier(),
        stores_notices_for=lambda asker: asker.is_agent,
    )
    sender = DeliverySender(broker=broker, store=store, routes=routes, worker="pod-a")
    broker.add_listener(sender)
    return broker, store, sender


class TestStoredNotices:
    async def test_an_answer_given_while_the_asker_is_away_waits_for_it(self) -> None:
        stream = StreamChannel(heartbeat=0.05)
        broker, _, sender = _keeping_world({"agent": stream})
        talk = UUID("01930000-0000-7000-8003-0000000000ba")
        asked = await broker.record(replace(_question(to=_ALICE), conversation_id=talk))
        alice = Answerer(address=_ALICE, proved_by="session")
        await broker.answer(_CUSTOMER, asked.request_id, alice, value="tile 3")
        follow = stream.follow(_ASKER, look=lambda: sender.sweep(recipient=_ASKER), confirms=True)
        bodies = []
        for _ in range(2):
            body = await anext(follow)
            assert body is not None
            bodies.append(body)
            assert await anext(follow) is None  # one at a time, as any message in a conversation
            await broker.confirm_delivery(
                _CUSTOMER, UUID(body["delivery_id"]), _ASKER, handover=body["handover"], channel="stream"
            )
            stream.wake(_ASKER)
        assert [(b["type"], b["event"], b["answer"]) for b in bodies] == [
            ("notice", "answered", "tile 3"),
            ("notice", "settled", "tile 3"),
        ]
        assert all(b["request_id"] == str(asked.request_id) and b["by"] == str(_ALICE) for b in bodies)
        assert all(b["delivery_id"] != b["request_id"] for b in bodies)
        await follow.aclose()

    async def test_no_one_can_send_a_notice(self) -> None:
        chat = _Channel()
        broker, _, _ = _keeping_world({"agent": chat})
        forged = {"type": "notice", "event": "answered", "answer": "yes"}
        asked = await broker.record(
            replace(_note("hello", _HELPER.id), payload={"notice": forged, "request": {"notice": forged}})
        )
        body = delivery_body(*chat.sent[0])
        assert (body["type"], body["request_id"], body["text"]) == ("delivery", str(asked.request_id), "hello")

    async def test_two_answers_at_once_both_reach_the_asker(self) -> None:
        chat = _Channel("asker")
        broker, _, _ = _keeping_world({str(_ASKER): chat})
        bob = Address.user(UUID("01930000-0000-7000-8003-000000000005"))
        asked = await broker.record(replace(_question(), to=[_ALICE, bob], policy="n_of", policy_args={"n": 2}))
        await asyncio.gather(
            *(
                broker.answer(_CUSTOMER, asked.request_id, Answerer(address=who, proved_by="session"), text=words)
                for who, words in ((_ALICE, "three"), (bob, "seven"))
            )
        )
        told = [delivery_body(request, row) for request, row in chat.sent]
        assert {b["answer"] for b in told if b["event"] == "answered"} == {"three", "seven"}
        assert [b["event"] for b in told].count("settled") == 1
        assert chat.notices == []  # told once: the stored message stands in for the live notice

    async def test_an_asker_the_app_no_longer_knows_stops_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        broker, store, _ = _keeping_world({"agent": _Channel()})
        asked = await broker.record(_question(to=_ALICE))

        async def gone(*_: Any) -> tuple[Address, ...]:
            raise LookupError("no such agent")

        monkeypatch.setattr(StaticAddressResolver, "expand", gone)
        await broker.answer(_CUSTOMER, asked.request_id, Answerer(address=_ALICE, proved_by="session"), text="three")
        settled = await store.get(_CUSTOMER, asked.request_id)
        assert settled is not None and settled.status is RequestStatus.ANSWERED

    async def test_an_asker_hears_its_request_ran_out_and_not_what_it_did_itself(self) -> None:
        chat = _Channel("asker")
        broker, store, _ = _keeping_world({str(_ASKER): chat})
        soon = datetime.now(UTC) + timedelta(milliseconds=20)
        asked = await broker.record(replace(_question(to=_ALICE), expires_at=soon))
        mine = await broker.record(_question(to=_ALICE))
        await asyncio.sleep(0.03)
        await broker.expire_due()
        await broker.withdraw(_CUSTOMER, mine.request_id, by=_ASKER)
        ((request, row),) = chat.sent
        body = delivery_body(request, row)
        assert (body["event"], body["request_id"], body["by"]) == ("expired", str(asked.request_id), None)
        assert (await _row(store, request)).status is DeliveryStatus.SENT


async def _asgi(
    app: Any,
    method: str,
    path: str,
    *,
    key: str = "good",
    body: bytes = b"",
    until: int = 0,
    headers: tuple[tuple[bytes, bytes], ...] = (),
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

    sent_headers = [(b"authorization", f"Bearer {key}".encode()), *headers]
    scope = {"type": "http", "method": method, "path": path, "headers": sent_headers}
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

    async def test_the_door_takes_a_confirmation_for_the_hand_over_it_names(self) -> None:
        stream = StreamChannel(heartbeat=5)
        broker, store, sender = _world({"agent": stream})
        asked = await broker.record(_question())

        async def authenticate(headers: Any) -> tuple[UUID, Address] | None:
            return _CUSTOMER, _HELPER

        app = stream_app(channel=stream, sender=sender, broker=broker, authenticate=authenticate)
        _, chunks = await _asgi(app, "GET", "/stream", until=2, headers=((b"x-confirm-receipt", b"yes"),))
        body = json.loads(chunks[1].decode().split("data: ", 1)[1])
        assert (await _row(store, asked)).status is DeliveryStatus.CLAIMED

        async def received(handover: Any) -> int:
            said = json.dumps({"delivery_id": body["delivery_id"], "handover": handover}).encode()
            return (await _asgi(app, "POST", "/stream/received", body=said))[0]

        assert await received(body["handover"] + 1) == 409
        assert (await _row(store, asked)).status is DeliveryStatus.CLAIMED
        assert [await received(body["handover"]), await received(body["handover"])] == [200, 200]
        assert (await _row(store, asked)).status is DeliveryStatus.SENT
        assert [await received(None), await received("x"), await received(float("inf"))] == [422, 422, 422]

    async def test_a_key_is_given_its_own_tenants_deliveries_alone(self) -> None:
        """one address may be known in two tenants: the other's words never reach this key, and wait for their own."""
        stream = StreamChannel(heartbeat=0.05)
        broker, store, sender = _world({"agent": stream})
        other = UUID("01930000-0000-7000-8003-0000000000fe")
        theirs = await broker.record(replace(_note("theirs"), customer_id=other))
        mine = await broker.record(_note("mine"))

        async def authenticate(headers: Any) -> tuple[UUID, Address] | None:
            return (other if headers["authorization"] == "Bearer other" else _CUSTOMER), _HELPER

        app = stream_app(channel=stream, sender=sender, broker=broker, authenticate=authenticate)
        confirms = ((b"x-confirm-receipt", b"yes"),)
        _, chunks = await _asgi(app, "GET", "/stream", until=3, headers=confirms)
        text = b"".join(chunks).decode()
        assert str(mine.request_id) in text and "theirs" not in text
        assert (await _row(store, theirs)).status is DeliveryStatus.PENDING
        _, chunks = await _asgi(app, "GET", "/stream", key="other", until=2, headers=confirms)
        body = json.loads(chunks[1].decode().split("data: ", 1)[1])
        said = json.dumps({"delivery_id": body["delivery_id"], "handover": body["handover"]}).encode()
        assert body["text"] == "theirs"
        assert (await _asgi(app, "POST", "/stream/received", key="other", body=said))[0] == 200


class _Sealed(dict[str, Any]):
    """a payload that fails whoever reads the words in it."""

    def __getitem__(self, key: str) -> Any:
        raise AssertionError(f"something read a request's {key!r}")

    def get(self, key: str, default: Any = None) -> Any:
        raise AssertionError(f"something read a request's {key!r}")


class TestTheWordsStaySealed:
    async def test_routing_order_and_audit_never_read_them(self) -> None:
        """only a channel, making the body, opens a request's words: so they can be encrypted for the receiver."""
        audited: list[Any] = []

        class _Audit:
            async def emit(self, event: Any) -> None:
                audited.append(event)

        channel = _Channel()
        store = MemoryRequestStore()
        broker = RequestBroker(
            store=store,
            resolver=StaticAddressResolver(),
            verifier=SessionVerifier(),
            audit=_Audit(),
            legacy_events=False,
        )
        sender = DeliverySender(broker=broker, store=store, routes={"agent": channel}, worker="pod-a")
        talk = UUID("01930000-0000-7000-8003-0000000000ca")
        channel.there = False
        built = [await broker.record(_note("the secret words", talk)) for _ in range(2)]
        sealed = [replace(request, payload=_Sealed()) for request in built]
        for request in sealed:
            await store.replace(request, expected=request.version)
        channel.there = True
        ready = await broker.ready(_HELPER)
        assert [request.request_id for request, _ in ready] == [built[0].request_id]
        assert len(await sender.sweep()) == 2 and len(channel.sent) == 2
        assert audited and "secret" not in repr(audited)
        with pytest.raises(AssertionError, match="something read"):
            delivery_body(*channel.sent[0])
