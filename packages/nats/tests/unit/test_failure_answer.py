"""a request whose handler fails gets an answer at once: the failure answer, end to end.

Owner-agreed 2026-12-03 (``design-failed-request-answer.md`` in the reports repo): when a handler raises without
having answered a request, the responder's client sends one failure answer -- that it failed, ``busy`` or ``broke``,
and a reference code that is also on the responder's log line, never the error's text -- and the caller's request
raises :class:`RequestFailedError` the moment it arrives, instead of waiting out its timeout.

Every scenario runs over two transports: a loopback stand-in for nats-py, and real nats-py clients on the in-process
wire server routing between them (no NATS server). The two give the same answers; that is the parity. Each also runs
with ``max_in_flight`` unset (serial dispatch) and set (each handler its own task).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from nats.aio.client import Client as NatsPyClient
from nats.errors import TimeoutError as NatsTimeoutError
from pydantic import BaseModel
from threetears.nats import (
    IncomingMessage,
    NatsClient,
    RequestBusyError,
    RequestError,
    RequestFailedError,
    RequestFailureKind,
    RequestTimeoutError,
    Subject,
    set_default_namespace,
)
from threetears.observe.failures import ResourceBusyError

from .wire_server import wire_server

_SUBJECT = Subject.raw("3tears.failure.answer")

#: a secret-looking error text that must never leave the responder
_SECRET = "relation platform_audit.secret_table does not exist near SELECT password"

#: the caller's own bound: far longer than an answer takes, far shorter than the request's timeout
_AT_ONCE_SECONDS = 2.0

#: the request's timeout, which a failure answer must never be waited out to
_REQUEST_TIMEOUT = timedelta(seconds=30)


class _Ask(BaseModel):
    """a typed request body."""

    n: int


class _Answer(BaseModel):
    """a typed answer body."""

    ok: bool


@pytest.fixture(autouse=True)
def _bind_namespace() -> None:
    set_default_namespace("3tears")


# ---------------------------------------------------------------------------
# the loopback stand-in for nats-py
# ---------------------------------------------------------------------------


@dataclass
class _Sent:
    """one publish the loopback took."""

    subject: str
    payload: bytes
    headers: dict[str, str] | None


# parity-exempt: a loopback subset of nats-py's Msg (data, reply, subject, headers) for the dispatch and request paths
class _FakeMsg:
    def __init__(self, *, data: bytes, reply: str, subject: str, headers: dict[str, str] | None) -> None:
        self.data = data
        self.reply = reply
        self.subject = subject
        self.headers = headers


# parity-exempt: a loopback subset of nats-py's Subscription: the message stream and unsubscribe only
class _FakeSubscription:
    def __init__(self, subject: str) -> None:
        self.subject = subject
        self.queue: asyncio.Queue[_FakeMsg | None] = asyncio.Queue()

    async def unsubscribe(self) -> None:
        self.queue.put_nowait(None)

    @property
    def messages(self) -> AsyncIterator[_FakeMsg]:
        async def _stream() -> AsyncIterator[_FakeMsg]:
            while (msg := await self.queue.get()) is not None:
                yield msg

        return _stream()


# parity-exempt: answers each PING's PONG at once; the round trip after subscribe writes to it
class _FakeTransport:
    def __init__(self, owner: _FakeNatsPy) -> None:
        self._owner = owner

    def writelines(self, payload: list[bytes]) -> None:
        del payload

    def write(self, payload: bytes) -> None:
        del payload
        self._owner.pongs.pop(0).set_result(True)


# parity-exempt: a loopback subset of nats.aio.Client: publish, subscribe and request routed to each other in process
class _FakeNatsPy:
    """routes a request to the subscription on its subject and the publish to its inbox back to the request."""

    def __init__(self) -> None:
        self.is_closed = False
        self.is_connected = True
        self.sent: list[_Sent] = []
        self.refuse_inbox_publishes = False
        self._subscriptions: list[_FakeSubscription] = []
        self._waiting: list[tuple[str, asyncio.Future[_FakeMsg]]] = []
        self._inboxes = 0
        self._pongs: list[asyncio.Future[bool]] = []
        self._pending: list[bytes] = []
        self._pending_data_size = 0
        self._transport = _FakeTransport(self)
        self._flush_queue: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()

    async def subscribe(self, subject: str, queue: str = "") -> _FakeSubscription:
        del queue
        sub = _FakeSubscription(subject)
        self._subscriptions.append(sub)
        return sub

    async def publish(
        self, subject: str, payload: bytes = b"", reply: str = "", headers: dict[str, str] | None = None
    ) -> None:
        if self.refuse_inbox_publishes and subject.startswith("_INBOX."):
            raise ConnectionError("the connection to the requester is gone")
        self.sent.append(_Sent(subject, payload, headers))
        msg = _FakeMsg(data=payload, reply=reply, subject=subject, headers=headers)
        waiting = [future for inbox, future in self._waiting if inbox == subject and not future.done()]
        for future in waiting:
            future.set_result(msg)
        for sub in self._subscriptions:
            if sub.subject == subject:
                sub.queue.put_nowait(msg)

    async def request(
        self, subject: str, payload: bytes = b"", timeout: float = 0.5, headers: dict[str, str] | None = None
    ) -> _FakeMsg:
        self._inboxes += 1
        inbox = f"_INBOX.loopback.{self._inboxes}"
        future: asyncio.Future[_FakeMsg] = asyncio.get_running_loop().create_future()
        self._waiting.append((inbox, future))
        for sub in self._subscriptions:
            if sub.subject == subject:
                sub.queue.put_nowait(_FakeMsg(data=payload, reply=inbox, subject=subject, headers=headers))
        try:
            answer = await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise NatsTimeoutError from None
        return answer

    @property
    def pongs(self) -> list[asyncio.Future[bool]]:
        """the PONG futures the round trip queued, oldest first (nats-py's own field, which it reads)."""
        return self._pongs

    def inbox_sends(self) -> list[_Sent]:
        """every publish to a request's inbox: the answers, real and failure."""
        return [sent for sent in self.sent if sent.subject.startswith("_INBOX.")]

    async def drain(self) -> None:
        self.is_closed = True

    async def close(self) -> None:
        self.is_closed = True


# ---------------------------------------------------------------------------
# one responder and one caller over either transport
# ---------------------------------------------------------------------------


@dataclass
class _Pair:
    """a responder and a caller, over one transport."""

    responder: NatsClient
    caller: NatsClient
    loopback: _FakeNatsPy | None = None
    subscriptions: list[Any] = field(default_factory=list)

    async def serve(
        self, cb: Callable[[IncomingMessage], Awaitable[None]], *, max_in_flight: int | None, **kwargs: Any
    ) -> None:
        self.subscriptions.append(
            await self.responder.subscribe(_SUBJECT, cb=cb, max_in_flight=max_in_flight, **kwargs)
        )

    async def serve_typed(self, cb: Callable[[_Ask], Awaitable[None]], *, max_in_flight: int | None) -> None:
        self.subscriptions.append(
            await self.responder.subscribe_typed(
                subject=_SUBJECT, cb=cb, message_type=_Ask, max_in_flight=max_in_flight
            )
        )

    async def ask(self, payload: bytes = b'{"n": 1}') -> bytes:
        async with asyncio.timeout(_AT_ONCE_SECONDS):
            return await self.caller.request_raw(subject=_SUBJECT, payload=payload, timeout=_REQUEST_TIMEOUT)


@asynccontextmanager
async def _pair(transport: str) -> AsyncIterator[_Pair]:
    if transport == "loopback":
        loopback = _FakeNatsPy()
        client = NatsClient(raw=loopback, namespace="3tears", client_name="failure-answer")  # type: ignore[arg-type]
        pair = _Pair(responder=client, caller=client, loopback=loopback)
        try:
            yield pair
        finally:
            for sub in pair.subscriptions:
                await client.unsubscribe(sub)
    else:
        async with wire_server(routes=True) as server:
            responder = await NatsClient.connect(
                nats_url=server.url, nats_subject_namespace="3tears", client_name="responder", verify_jetstream=False
            )
            caller = await NatsClient.connect(
                nats_url=server.url, nats_subject_namespace="3tears", client_name="caller", verify_jetstream=False
            )
            try:
                yield _Pair(responder=responder, caller=caller)
            finally:
                await caller.shutdown()
                await responder.shutdown()


_TRANSPORTS = pytest.mark.parametrize("transport", ["loopback", "wire"])
_IN_FLIGHT = pytest.mark.parametrize("max_in_flight", [None, 2])


def _references(caplog: pytest.LogCaptureFixture) -> list[str]:
    """the reference on every failure line the responder's client logged."""
    found: list[str] = []
    for record in caplog.records:
        data = getattr(record, "extra_data", None)
        if record.name == "threetears.nats.client" and isinstance(data, dict) and data.get("reference"):
            found.append(str(data["reference"]))
    return found


# ---------------------------------------------------------------------------
# the caller hears at once
# ---------------------------------------------------------------------------


@_TRANSPORTS
@_IN_FLIGHT
async def test_a_handler_that_raises_answers_broke_at_once_with_the_reference_on_its_log_line(
    transport: str, max_in_flight: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    async def _raises(msg: IncomingMessage) -> None:
        raise RuntimeError(_SECRET)

    caplog.set_level(logging.WARNING, logger="threetears.nats.client")
    async with _pair(transport) as pair:
        await pair.serve(_raises, max_in_flight=max_in_flight, deadletter_on_failure=False)
        started = time.monotonic()
        with pytest.raises(RequestFailedError) as caught:
            await pair.ask()
        assert time.monotonic() - started < _AT_ONCE_SECONDS
    error = caught.value
    assert not isinstance(error, RequestBusyError)
    assert error.kind is RequestFailureKind.BROKE
    assert error.subject == _SUBJECT.path
    assert len(error.reference) == 8
    assert _references(caplog) == [error.reference]
    assert error.reference in str(error)
    assert _SECRET not in str(error) and "RuntimeError" not in str(error)
    assert not isinstance(error, RequestTimeoutError)


class _PoolUsedUpError(TimeoutError, ResourceBusyError):
    """a used-up pool's wait, as the data layer's own declare it (``PoolAcquireTimeoutError``,
    ``DriverPoolBusyError``; each package's own tests hold that they carry the declaration)."""


@_TRANSPORTS
@_IN_FLIGHT
async def test_a_failure_that_declares_a_resource_ran_out_answers_busy(
    transport: str, max_in_flight: int | None
) -> None:
    async def _busy(msg: IncomingMessage) -> None:
        raise _PoolUsedUpError("pool l3 had no free connection within 30s")

    async with _pair(transport) as pair:
        await pair.serve(_busy, max_in_flight=max_in_flight, deadletter_on_failure=False)
        with pytest.raises(RequestBusyError) as caught:
            await pair.ask()
    assert caught.value.kind is RequestFailureKind.BUSY
    assert "ran out of a resource it waits for" in str(caught.value)
    assert "whether sending again is safe is the caller's to know" in str(caught.value)


@_TRANSPORTS
@_IN_FLIGHT
async def test_a_plain_timeout_inside_a_handler_is_broke_not_busy(transport: str, max_in_flight: int | None) -> None:
    """only a failure that declares it says busy: a TimeoutError of any other kind may have run part of the work."""

    async def _times_out(msg: IncomingMessage) -> None:
        raise TimeoutError("a statement passed its deadline")

    async with _pair(transport) as pair:
        await pair.serve(_times_out, max_in_flight=max_in_flight, deadletter_on_failure=False)
        with pytest.raises(RequestFailedError) as caught:
            await pair.ask()
    assert caught.value.kind is RequestFailureKind.BROKE


@_TRANSPORTS
@_IN_FLIGHT
async def test_the_typed_request_raises_the_failure_too(transport: str, max_in_flight: int | None) -> None:
    async def _raises(msg: IncomingMessage) -> None:
        raise RuntimeError(_SECRET)

    async with _pair(transport) as pair:
        await pair.serve(_raises, max_in_flight=max_in_flight, deadletter_on_failure=False)
        with pytest.raises(RequestFailedError):
            async with asyncio.timeout(_AT_ONCE_SECONDS):
                await pair.caller.request(
                    subject=_SUBJECT, message=_Ask(n=1), response_type=_Answer, timeout=_REQUEST_TIMEOUT
                )


@_TRANSPORTS
async def test_the_positional_request_raises_the_failure_too(transport: str) -> None:
    async def _raises(msg: IncomingMessage) -> None:
        raise RuntimeError(_SECRET)

    async with _pair(transport) as pair:
        await pair.serve(_raises, max_in_flight=None, deadletter_on_failure=False)
        with pytest.raises(RequestFailedError):
            async with asyncio.timeout(_AT_ONCE_SECONDS):
                await pair.caller.request(_SUBJECT.path, b"x", timeout=_REQUEST_TIMEOUT.total_seconds())


@_TRANSPORTS
@_IN_FLIGHT
async def test_a_typed_handler_whose_request_does_not_validate_answers_broke(
    transport: str, max_in_flight: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    async def _never(ask: _Ask) -> None:
        pytest.fail("the callback must not run on a body that does not validate")

    caplog.set_level(logging.WARNING, logger="threetears.nats.client")
    async with _pair(transport) as pair:
        await pair.serve_typed(_never, max_in_flight=max_in_flight)
        with pytest.raises(RequestFailedError) as caught:
            await pair.ask(b'{"not_n": "secret column value"}')
    assert caught.value.kind is RequestFailureKind.BROKE
    assert _references(caplog) == [caught.value.reference]
    assert "secret column value" not in str(caught.value)


# ---------------------------------------------------------------------------
# what is sent, and what is not
# ---------------------------------------------------------------------------


@_IN_FLIGHT
async def test_the_answer_is_two_headers_and_an_empty_body_with_no_error_text(max_in_flight: int | None) -> None:
    async def _raises(msg: IncomingMessage) -> None:
        raise RuntimeError(_SECRET)

    async with _pair("loopback") as pair:
        await pair.serve(_raises, max_in_flight=max_in_flight, deadletter_on_failure=False)
        with pytest.raises(RequestFailedError) as caught:
            await pair.ask()
        assert pair.loopback is not None
        answers = pair.loopback.inbox_sends()
    assert len(answers) == 1
    answer = answers[0]
    assert answer.payload == b""
    assert answer.headers == {
        "Threetears-Request-Failed": "broke",
        "Threetears-Failure-Reference": caught.value.reference,
    }
    wire = repr(answer.headers).encode() + answer.payload
    for leaked in (_SECRET, "RuntimeError", "Traceback", "secret_table"):
        assert leaked.encode() not in wire


@_TRANSPORTS
@_IN_FLIGHT
async def test_a_handler_that_answered_then_raised_sends_nothing_more(
    transport: str, max_in_flight: int | None
) -> None:
    responders: list[NatsClient] = []

    async def _answers_then_raises(msg: IncomingMessage) -> None:
        assert msg.reply_subject is not None
        await responders[0].publish_reply(reply_subject=msg.reply_subject, message=_Answer(ok=True))
        raise RuntimeError(_SECRET)

    async with _pair(transport) as pair:
        responders.append(pair.responder)
        await pair.serve(_answers_then_raises, max_in_flight=max_in_flight, deadletter_on_failure=False)
        answer = await pair.ask()
        # time for a second answer to be sent, had one been
        await asyncio.sleep(0.1)
        sends = pair.loopback.inbox_sends() if pair.loopback is not None else None
    assert _Answer.model_validate_json(answer) == _Answer(ok=True)
    if sends is not None:
        assert [sent.headers for sent in sends] == [None]


@pytest.mark.parametrize("how", ["publish_raw_reply", "publish"])
async def test_every_publish_to_the_return_address_counts_as_the_answer(how: str) -> None:
    responders: list[NatsClient] = []

    async def _answers_then_raises(msg: IncomingMessage) -> None:
        assert msg.reply_subject is not None
        if how == "publish_raw_reply":
            await responders[0].publish_raw_reply(reply_subject=msg.reply_subject, payload=b'{"ok": true}')
        else:
            await responders[0].publish(msg.reply_subject, b'{"ok": true}')
        raise RuntimeError(_SECRET)

    async with _pair("loopback") as pair:
        responders.append(pair.responder)
        await pair.serve(_answers_then_raises, max_in_flight=None, deadletter_on_failure=False)
        assert await pair.ask() == b'{"ok": true}'
        await asyncio.sleep(0.05)
        assert pair.loopback is not None
        assert [sent.headers for sent in pair.loopback.inbox_sends()] == [None]


@_IN_FLIGHT
async def test_a_message_with_no_return_address_sends_nothing_and_still_dead_letters(
    max_in_flight: int | None,
) -> None:
    handled = asyncio.Event()

    async def _raises(msg: IncomingMessage) -> None:
        handled.set()
        raise RuntimeError(_SECRET)

    async with _pair("loopback") as pair:
        await pair.serve(_raises, max_in_flight=max_in_flight)
        await pair.responder.publish(_SUBJECT.path, b'{"n": 1}')
        await asyncio.wait_for(handled.wait(), _AT_ONCE_SECONDS)
        await asyncio.sleep(0.05)
        assert pair.loopback is not None
        sent = [(s.subject, s.headers) for s in pair.loopback.sent]
    assert sent == [(_SUBJECT.path, None), ("3tears.deadletter.3tears.failure.answer", None)]


@_IN_FLIGHT
async def test_a_request_answered_with_a_failure_is_still_dead_lettered(max_in_flight: int | None) -> None:
    async def _raises(msg: IncomingMessage) -> None:
        raise RuntimeError(_SECRET)

    async with _pair("loopback") as pair:
        await pair.serve(_raises, max_in_flight=max_in_flight)
        with pytest.raises(RequestFailedError):
            await pair.ask()
        await asyncio.sleep(0.05)
        assert pair.loopback is not None
        subjects = [s.subject for s in pair.loopback.sent]
    assert "3tears.deadletter.3tears.failure.answer" in subjects


@_IN_FLIGHT
async def test_a_handler_cancelled_by_unsubscribe_sends_nothing(max_in_flight: int | None) -> None:
    entered = asyncio.Event()

    async def _waits(msg: IncomingMessage) -> None:
        entered.set()
        await asyncio.Event().wait()

    async with _pair("loopback") as pair:
        await pair.serve(_waits, max_in_flight=max_in_flight, deadletter_on_failure=False)
        asking = asyncio.create_task(
            pair.caller.request_raw(subject=_SUBJECT, payload=b"{}", timeout=timedelta(seconds=0.5))
        )
        await asyncio.wait_for(entered.wait(), _AT_ONCE_SECONDS)
        await pair.responder.unsubscribe(pair.subscriptions.pop())
        with pytest.raises(RequestTimeoutError):
            await asyncio.wait_for(asking, _AT_ONCE_SECONDS)
        assert pair.loopback is not None
        assert pair.loopback.inbox_sends() == []


@_IN_FLIGHT
async def test_a_failure_answer_that_cannot_be_sent_is_logged_and_the_subscription_keeps_serving(
    max_in_flight: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[int] = []
    responders: list[NatsClient] = []

    async def _raises_once(msg: IncomingMessage) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError(_SECRET)
        assert msg.reply_subject is not None
        await responders[0].publish_raw_reply(reply_subject=msg.reply_subject, payload=b"second")

    caplog.set_level(logging.WARNING, logger="threetears.nats.client")
    async with _pair("loopback") as pair:
        assert pair.loopback is not None
        responders.append(pair.responder)
        await pair.serve(_raises_once, max_in_flight=max_in_flight, deadletter_on_failure=False)
        pair.loopback.refuse_inbox_publishes = True
        with pytest.raises(RequestTimeoutError):
            await pair.caller.request_raw(subject=_SUBJECT, payload=b"{}", timeout=timedelta(seconds=0.3))
        pair.loopback.refuse_inbox_publishes = False
        assert await pair.ask() == b"second"
    unsent = [r for r in caplog.records if "failure answer" in r.getMessage() and "could not be sent" in r.getMessage()]
    assert len(unsent) == 1
    assert unsent[0].extra_data["reference"] == _references(caplog)[0]  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# only a request that says it expects an answer gets one
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _inbox_watch(pair: _Pair) -> AsyncIterator[list[dict[str, str] | None]]:
    """the headers of every message sent to any request's inbox, on either transport, in arrival order.

    loopback reads the fake's record when the block ends; the wire listens on ``_INBOX.>`` from a connection of its
    own, which the routing test server copies every inbox message to.
    """
    seen: list[dict[str, str] | None] = []
    if pair.loopback is not None:
        try:
            yield seen
        finally:
            seen.extend(sent.headers for sent in pair.loopback.inbox_sends())
    else:
        watcher = NatsPyClient()
        await watcher.connect(_url_of(pair.caller), allow_reconnect=False)

        async def _note(msg: Any) -> None:
            seen.append(msg.headers)

        try:
            await watcher.subscribe("_INBOX.>", cb=_note)
            await watcher.flush()
            yield seen
        finally:
            await watcher.close()


def _url_of(client: NatsClient) -> str:
    """the URL of the server a connected wire client reached, for another connection to the same one."""
    url = client.raw.connected_url
    assert url is not None
    return url.geturl()


def _failure_references(seen: list[dict[str, str] | None]) -> list[str]:
    """the reference of every failure answer among inbox messages."""
    return [
        headers["Threetears-Failure-Reference"]
        for headers in seen
        if headers and "Threetears-Failure-Reference" in headers
    ]


def _reference_logged_for(caplog: pytest.LogCaptureFixture, subject: Subject) -> list[str]:
    """the references the client logged for failures on one subject."""
    found: list[str] = []
    for record in caplog.records:
        data = getattr(record, "extra_data", None)
        if isinstance(data, dict) and data.get("reference") and data.get("subject") == subject.path:
            found.append(str(data["reference"]))
    return found


_RELAYED = Subject.raw("3tears.failure.relayed")


@_IN_FLIGHT
async def test_a_reply_address_without_the_request_header_gets_no_failure_answer(max_in_flight: int | None) -> None:
    """a JetStream publish's acknowledgement inbox, or a raw nats-py request, carries a reply address but not the
    header: a failure answer there would break the publish, or reach a requester that cannot read it."""
    handled = asyncio.Event()

    async def _raises(msg: IncomingMessage) -> None:
        handled.set()
        raise RuntimeError(_SECRET)

    async with _pair("loopback") as pair:
        await pair.serve(_raises, max_in_flight=max_in_flight, deadletter_on_failure=False)
        assert pair.loopback is not None
        await pair.loopback.publish(_SUBJECT.path, b'{"n": 1}', reply="_INBOX.jetstream-ack.1")
        await asyncio.wait_for(handled.wait(), _AT_ONCE_SECONDS)
        await asyncio.sleep(0.05)
        assert pair.loopback.inbox_sends() == []


@_IN_FLIGHT
async def test_a_raw_nats_py_request_gets_no_failure_answer_on_the_wire(max_in_flight: int | None) -> None:
    """over real nats-py: a request a raw client sends (no header) waits out its own timeout, as before."""
    handled = asyncio.Event()

    async def _raises(msg: IncomingMessage) -> None:
        handled.set()
        raise RuntimeError(_SECRET)

    async with _pair("wire") as pair:
        await pair.serve(_raises, max_in_flight=max_in_flight, deadletter_on_failure=False)
        raw = NatsPyClient()
        await raw.connect(_url_of(pair.caller), allow_reconnect=False)
        try:
            with pytest.raises(NatsTimeoutError):
                await raw.request(_SUBJECT.path, b'{"n": 1}', timeout=0.5)
        finally:
            await raw.close()
    assert handled.is_set()


async def test_a_large_request_carries_the_header_and_gets_the_failure_answer() -> None:
    """a payload from UNJOINED_FROM_BYTES goes out through the client's own unjoined send, which stamps it too."""

    async def _raises(msg: IncomingMessage) -> None:
        raise RuntimeError(_SECRET)

    async with _pair("wire") as pair:
        await pair.serve(_raises, max_in_flight=None, deadletter_on_failure=False)
        with pytest.raises(RequestFailedError):
            await pair.ask(b"x" * (128 * 1024))


@_TRANSPORTS
@_IN_FLIGHT
async def test_a_forwarded_request_is_answered_once_by_the_final_responders_failure(
    transport: str, max_in_flight: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    """a relay that hands the request on with its return address has handed on the answer: the final responder's
    failure answers it, and the relay failing afterwards sends nothing more."""
    clients: list[NatsClient] = []

    async def _relay(msg: IncomingMessage) -> None:
        assert msg.reply_subject is not None
        await clients[0].publish_raw(subject=_RELAYED, payload=msg.data, reply_to=Subject.raw(msg.reply_subject))
        raise RuntimeError("the relay failed after handing the request on")

    async def _final(msg: IncomingMessage) -> None:
        raise RuntimeError(_SECRET)

    caplog.set_level(logging.WARNING, logger="threetears.nats.client")
    async with _pair(transport) as pair:
        clients.append(pair.responder)
        await pair.serve(_relay, max_in_flight=max_in_flight, deadletter_on_failure=False)
        pair.subscriptions.append(
            await pair.responder.subscribe(
                _RELAYED, cb=_final, max_in_flight=max_in_flight, deadletter_on_failure=False
            )
        )
        async with _inbox_watch(pair) as seen:
            with pytest.raises(RequestFailedError) as caught:
                await pair.ask()
            await asyncio.sleep(0.1)
    assert len(_reference_logged_for(caplog, _SUBJECT)) == 1, "the relay's failure is logged as before"
    assert _failure_references(seen) == [caught.value.reference] == _reference_logged_for(caplog, _RELAYED)


@_TRANSPORTS
async def test_a_relay_that_failed_after_the_final_responder_answered_sends_nothing_more(transport: str) -> None:
    clients: list[NatsClient] = []

    async def _relay(msg: IncomingMessage) -> None:
        assert msg.reply_subject is not None
        await clients[0].publish_raw(subject=_RELAYED, payload=msg.data, reply_to=Subject.raw(msg.reply_subject))
        raise RuntimeError("the relay failed after handing the request on")

    async def _final(msg: IncomingMessage) -> None:
        assert msg.reply_subject is not None
        await clients[0].publish_raw_reply(reply_subject=msg.reply_subject, payload=b"from the final responder")

    async with _pair(transport) as pair:
        clients.append(pair.responder)
        await pair.serve(_relay, max_in_flight=None, deadletter_on_failure=False)
        pair.subscriptions.append(await pair.responder.subscribe(_RELAYED, cb=_final, deadletter_on_failure=False))
        async with _inbox_watch(pair) as seen:
            assert await pair.ask() == b"from the final responder"
            await asyncio.sleep(0.1)
    assert seen == [None]


# ---------------------------------------------------------------------------
# one of several answerers sends no failure answer
# ---------------------------------------------------------------------------


@_TRANSPORTS
async def test_one_of_several_answerers_sends_no_failure_answer(transport: str) -> None:
    """a subscription set one_of_several_answerers that fails sends nothing: the caller waits out its timeout."""
    handled = asyncio.Event()

    async def _raises(msg: IncomingMessage) -> None:
        handled.set()
        raise RuntimeError(_SECRET)

    async with _pair(transport) as pair:
        await pair.serve(_raises, max_in_flight=None, deadletter_on_failure=False, one_of_several_answerers=True)
        async with _inbox_watch(pair) as seen:
            with pytest.raises(RequestError) as caught:
                await pair.caller.request_raw(subject=_SUBJECT, payload=b"{}", timeout=timedelta(seconds=0.3))
    assert handled.is_set()
    assert not isinstance(caught.value, RequestFailedError)
    assert seen == []


async def test_a_failing_answerer_among_several_does_not_beat_the_real_answer() -> None:
    """two replicas hear every request (no shared queue group): the one that fails first sends nothing, so the
    caller gets the other's real answer."""
    failed = asyncio.Event()

    async def _fails_at_once(msg: IncomingMessage) -> None:
        failed.set()
        raise RuntimeError(_SECRET)

    async with _pair("wire") as pair:
        answering_replica = pair.caller

        async def _answers_after_the_failure(msg: IncomingMessage) -> None:
            await asyncio.wait_for(failed.wait(), _AT_ONCE_SECONDS)
            assert msg.reply_subject is not None
            await answering_replica.publish_raw_reply(reply_subject=msg.reply_subject, payload=b"registered")

        await pair.serve(_fails_at_once, max_in_flight=None, deadletter_on_failure=False, one_of_several_answerers=True)
        pair.subscriptions.append(
            await answering_replica.subscribe(
                _SUBJECT, cb=_answers_after_the_failure, deadletter_on_failure=False, one_of_several_answerers=True
            )
        )
        third = await NatsClient.connect(
            nats_url=_url_of(pair.responder),
            nats_subject_namespace="3tears",
            client_name="pod",
            verify_jetstream=False,
        )
        try:
            async with asyncio.timeout(_AT_ONCE_SECONDS):
                answer = await third.request_raw(subject=_SUBJECT, payload=b"{}", timeout=_REQUEST_TIMEOUT)
        finally:
            await third.shutdown()
    assert answer == b"registered"
