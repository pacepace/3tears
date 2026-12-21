"""unit tests for :class:`threetears.nats.NatsClient`.

these tests substitute fakes for the underlying nats-py client so the
wrapper logic (typed publish, kw-only subscribe, deadletter, error
mapping) can be exercised without a live broker. integration tests
against a real NATS testcontainer live in tests/integration/.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from nats.js.api import ConsumerConfig as NatsConsumerConfig
from nats.js.errors import NotFoundError as NatsNotFoundError
from pydantic import BaseModel

from threetears.nats.client import DEFAULT_JETSTREAM_PUBLISH_TIMEOUT
from threetears.nats import (
    IncomingMessage,
    NatsClient,
    PublishError,
    NoRespondersError,
    RequestError,
    RequestTimeoutError,
    Subject,
    Subjects,
    SubscribeError,
    Subscription,
    set_default_namespace,
)

from .wire_server import wire_server


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class _StreamBoom:
    """queue sentinel making :class:`_FakeSubscription` fail mid-stream.

    distinct from the ``None`` end-of-stream sentinel: this models the message iterator
    raising (transport dropped, nats-py internal error) rather than ending cleanly.
    """

    def __init__(self, message: str) -> None:
        self.message = message


# parity-exempt: subset shim for nats-py Subscription used by the wrapper unit tests; the production class is internal to nats-py and tests intentionally cover only unsubscribe + messages iteration
class _FakeSubscription:
    """fake nats-py subscription with an asyncio.Queue-backed message stream."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.unsubscribed = False

    async def unsubscribe(self) -> None:
        self.unsubscribed = True

    @property
    def messages(self) -> Any:
        async def _gen() -> Any:
            while True:
                msg = await self.queue.get()
                if msg is None:
                    return
                if isinstance(msg, _StreamBoom):
                    raise RuntimeError(msg.message)
                yield msg

        return _gen()


# parity-exempt: minimal Msg dataclass for the NATS wrapper handler shim; nats-py Msg carries reply/sid metadata the unit tests do not exercise
class _FakeMsg:
    """tiny stand-in for nats.aio.msg.Msg with .data, .reply, .subject and .headers.

    ``headers`` is ``None`` as on a nats-py message sent without any: a request reads it, since a failure
    answer is told from a real one by its headers.
    """

    def __init__(
        self,
        *,
        data: bytes,
        reply: str = "",
        subject: str = "3tears.tools.call",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.data = data
        self.reply = reply
        self.subject = subject
        self.headers = headers


# parity-exempt: stands in for nats-py's transport; the round trip hands it the pending buffer and a PING
class _FakeTransport:
    """records what the round trip writes, and answers each PING's PONG unless the server is slow."""

    def __init__(self, owner: _FakeNatsPyClient) -> None:
        self._owner = owner

    def writelines(self, payload: list[bytes]) -> None:
        self._owner.wire.extend(chunk.decode().strip() for chunk in payload)

    def write(self, payload: bytes) -> None:
        self._owner.wire.append(payload.decode().strip())
        if self._owner.answers_pings:
            # the server answers the oldest PING first, exactly as nats-py pairs PONGs
            self._owner.pongs.pop(0).set_result(True)


# parity-exempt: subset shim for nats.aio.Client implementing publish/subscribe/request/drain/close/flush only; full nats-py Client surface is huge and tests exercise the wrapper above it
class _FakeNatsPyClient:
    """minimal fake of nats.aio.client.Client used by tests."""

    def __init__(self) -> None:
        self.is_closed = False
        self.is_connected = True
        self.published: list[tuple[str, bytes, str | None]] = []
        self.subscribed: list[tuple[str, str | None, _FakeSubscription]] = []
        self.request_response: bytes = b"{}"
        self.request_calls: list[tuple[str, bytes, float]] = []
        # records errors passed to the nats-py op-error reconnect entry point that
        # :meth:`NatsClient.reconnect` drives.
        self.op_err_calls: list[Exception] = []
        # the round trip's protocol, in the order it reached the transport, and the PONG futures
        # queued for it. these are the fields of nats-py's own the round trip reads and writes.
        self.wire: list[str] = []
        self.answers_pings = True
        self._pongs: list[asyncio.Future[bool]] = []
        self._pending: list[bytes] = []
        self._pending_data_size = 0
        self._transport = _FakeTransport(self)
        self._flush_queue: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()
        # a socket the server stopped reading: nats-py's flusher sits in ``transport.drain()``
        self.backpressured = False

    async def _process_op_err(self, e: Exception) -> None:
        self.op_err_calls.append(e)

    async def _send_unsubscribe(self, sid: int, limit: int = 0) -> None:
        # queued, exactly as nats-py queues it, so the round trip after it carries it out first
        self.queue_pending(f"UNSUB {sid}\r\n".encode())

    async def publish(self, subject: str, payload: bytes, reply: str | None = None) -> None:
        self.published.append((subject, payload, reply))

    async def subscribe(self, subject: str, queue: str = "") -> _FakeSubscription:
        sub = _FakeSubscription()
        self.subscribed.append((subject, queue or None, sub))
        return sub

    async def request(
        self, subject: str, payload: bytes, timeout: float, headers: dict[str, str] | None = None
    ) -> _FakeMsg:
        self.request_calls.append((subject, payload, timeout))
        return _FakeMsg(data=self.request_response)

    async def drain(self) -> None:
        self.is_closed = True

    async def close(self) -> None:
        self.is_closed = True

    @property
    def pongs(self) -> list[asyncio.Future[bool]]:
        """the PONG futures still waiting for their PONG, oldest first."""
        return self._pongs

    def pending_buffer(self) -> tuple[list[bytes], int]:
        """what nats-py would still hold to write: the buffered commands and their byte count."""
        return self._pending, self._pending_data_size

    def queue_pending(self, command: bytes) -> None:
        """a command nats-py has buffered but its flusher has not yet written out."""
        self._pending.append(command)
        self._pending_data_size += len(command)

    async def _flush_pending(self, force_flush: bool = False) -> None:
        # what nats-py does on a backpressured socket: wait on the flusher with no bound
        # (flush_timeout defaults to none), and swallow a cancellation of that wait. bounded to one
        # swallow so a test against the defect fails rather than hanging the suite.
        if force_flush and self.backpressured:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                pass
        self.wire.append("flush-pending")

    async def _send_ping(self, future: asyncio.Future[bool]) -> None:
        # nats-py writes the PING straight to the transport, ahead of anything still pending
        self._pongs.append(future)
        self._transport.write(b"PING\r\n")

    async def flush(self, timeout: float = 2.0) -> None:
        self.flush_calls: list[float]
        if not hasattr(self, "flush_calls"):
            self.flush_calls = []
        self.flush_calls.append(timeout)
        flush_error = getattr(self, "flush_error", None)
        if flush_error is not None:
            raise flush_error


class _Hello(BaseModel):
    """sample message type for typed publish/subscribe tests."""

    greeting: str
    count: int


class _Reply(BaseModel):
    """sample response type for request/reply tests."""

    ok: bool


@pytest.fixture(autouse=True)
def _bind_namespace() -> None:
    """ensure each test starts from a known namespace."""
    set_default_namespace("3tears")


def _make_client() -> tuple[NatsClient, _FakeNatsPyClient]:
    """construct a NatsClient backed by a fake nats-py client."""
    fake = _FakeNatsPyClient()
    client = NatsClient(raw=fake, namespace="3tears", client_name="test")  # type: ignore[arg-type]
    return client, fake


@pytest.mark.asyncio
async def test_publish_serializes_pydantic() -> None:
    """publish encodes BaseModel via model_dump_json."""
    client, fake = _make_client()
    subject = Subjects.tools_call()
    msg = _Hello(greeting="hi", count=3)
    await client.publish(subject=subject, message=msg)
    assert len(fake.published) == 1
    sub_path, payload, reply_to = fake.published[0]
    assert sub_path == "3tears.tools.call"
    assert json.loads(payload) == {"greeting": "hi", "count": 3}
    assert reply_to is None


@pytest.mark.asyncio
async def test_publish_with_reply_to() -> None:
    """publish forwards reply_to to underlying client."""
    client, fake = _make_client()
    await client.publish(
        subject=Subjects.tools_call(),
        message=_Hello(greeting="x", count=1),
        reply_to=Subject.raw("3tears.reply.inbox"),
    )
    assert fake.published[0][2] == "3tears.reply.inbox"


@pytest.mark.asyncio
async def test_publish_raw_passes_bytes_unchanged() -> None:
    """publish_raw does not re-serialize payload."""
    client, fake = _make_client()
    await client.publish_raw(subject=Subjects.l3_query(), payload=b"raw-bytes")
    assert fake.published[0][1] == b"raw-bytes"


@pytest.mark.asyncio
async def test_publish_reply_validates_subject() -> None:
    """publish_reply rejects empty reply_subject."""
    client, _ = _make_client()
    with pytest.raises(PublishError):
        await client.publish_reply(reply_subject="", message=_Hello(greeting="x", count=1))


@pytest.mark.asyncio
async def test_publish_wraps_underlying_error() -> None:
    """publish errors raise PublishError, not the underlying exception."""

    class _Boom(_FakeNatsPyClient):
        async def publish(self, subject: str, payload: bytes, reply: str | None = None) -> None:
            raise RuntimeError("transport down")

    fake = _Boom()
    client = NatsClient(raw=fake, namespace="3tears", client_name="test")  # type: ignore[arg-type]
    with pytest.raises(PublishError):
        await client.publish_raw(subject=Subjects.l3_query(), payload=b"x")


@pytest.mark.asyncio
async def test_subscribe_is_kw_only() -> None:
    """positional subscribe args raise TypeError — the cb-as-positional footgun is impossible."""
    client, _ = _make_client()

    async def handler(_msg: IncomingMessage) -> None:
        pass

    with pytest.raises(TypeError):
        await client.subscribe(Subjects.tools_call(), handler)  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_subscribe_typed_decodes_pydantic() -> None:
    """subscribe_typed parses incoming bytes into the declared BaseModel."""
    client, fake = _make_client()
    received: list[_Hello] = []

    async def on_msg(msg: _Hello) -> None:
        received.append(msg)

    sub = await client.subscribe_typed(
        subject=Subjects.tools_call(),
        cb=on_msg,
        message_type=_Hello,
    )
    assert isinstance(sub, Subscription)
    fake_sub = fake.subscribed[0][2]
    payload = _Hello(greeting="hello", count=7).model_dump_json().encode("utf-8")
    await fake_sub.queue.put(_FakeMsg(data=payload))
    # let the dispatch task run
    await asyncio.sleep(0.05)
    assert received == [_Hello(greeting="hello", count=7)]
    await client.unsubscribe(sub)


@pytest.mark.asyncio
async def test_subscribe_typed_validation_failure_deadletters() -> None:
    """validation failure publishes to deadletter when deadletter_on_failure=True (default)."""
    client, fake = _make_client()

    async def on_msg(_msg: _Hello) -> None:
        pytest.fail("callback should not run on invalid payload")

    sub = await client.subscribe_typed(
        subject=Subjects.tools_call(),
        cb=on_msg,
        message_type=_Hello,
    )
    fake_sub = fake.subscribed[0][2]
    bad = b'{"not_the_right_field": true}'
    await fake_sub.queue.put(_FakeMsg(data=bad))
    await asyncio.sleep(0.05)
    # validate that the bad message landed on deadletter subject
    dl_publishes = [p for p in fake.published if p[0].startswith("3tears.deadletter.")]
    assert len(dl_publishes) == 1
    assert dl_publishes[0][0] == "3tears.deadletter.3tears.tools.call"
    envelope = json.loads(dl_publishes[0][1])
    assert envelope["original_subject"] == "3tears.tools.call"
    assert envelope["error_type"] == "ValidationError"
    await client.unsubscribe(sub)


@pytest.mark.asyncio
async def test_subscribe_callback_exception_deadletters() -> None:
    """callback exceptions deadletter when deadletter_on_failure=True."""
    client, fake = _make_client()

    async def on_msg(_msg: _Hello) -> None:
        raise RuntimeError("kaboom")

    sub = await client.subscribe_typed(
        subject=Subjects.tools_call(),
        cb=on_msg,
        message_type=_Hello,
    )
    fake_sub = fake.subscribed[0][2]
    payload = _Hello(greeting="x", count=1).model_dump_json().encode("utf-8")
    await fake_sub.queue.put(_FakeMsg(data=payload))
    await asyncio.sleep(0.05)
    dl = [p for p in fake.published if p[0].startswith("3tears.deadletter.")]
    assert len(dl) == 1
    envelope = json.loads(dl[0][1])
    assert envelope["error_type"] == "RuntimeError"
    assert envelope["error_message"] == "kaboom"
    await client.unsubscribe(sub)


@pytest.mark.asyncio
async def test_subscribe_callback_exception_no_deadletter_when_disabled() -> None:
    """deadletter_on_failure=False — callback exceptions log only, no republish."""
    client, fake = _make_client()

    async def on_msg(_msg: _Hello) -> None:
        raise RuntimeError("kaboom")

    sub = await client.subscribe_typed(
        subject=Subjects.tools_call(),
        cb=on_msg,
        message_type=_Hello,
        deadletter_on_failure=False,
    )
    fake_sub = fake.subscribed[0][2]
    payload = _Hello(greeting="x", count=1).model_dump_json().encode("utf-8")
    await fake_sub.queue.put(_FakeMsg(data=payload))
    await asyncio.sleep(0.05)
    dl = [p for p in fake.published if p[0].startswith("3tears.deadletter.")]
    assert len(dl) == 0
    await client.unsubscribe(sub)


@pytest.mark.asyncio
async def test_subscribe_with_queue_group() -> None:
    """queue group is forwarded to underlying subscribe."""
    client, fake = _make_client()

    async def handler(_msg: IncomingMessage) -> None:
        pass

    await client.subscribe(
        subject=Subjects.audit_wildcard(),
        cb=handler,
        queue="audit-consumer",
    )
    assert fake.subscribed[0][1] == "audit-consumer"


@pytest.mark.asyncio
async def test_subscribe_max_in_flight_invalid() -> None:
    """max_in_flight=0 is rejected."""
    client, _ = _make_client()

    async def handler(_msg: IncomingMessage) -> None:
        pass

    with pytest.raises(SubscribeError):
        await client.subscribe(
            subject=Subjects.tools_call(),
            cb=handler,
            max_in_flight=0,
        )


def _concurrency_probe() -> tuple[Any, Any, Any, Any, Any]:
    """shared harness for the max_in_flight tests: a handler that parks at a barrier so the
    number of *simultaneously in-flight* callbacks is observable.

    :return: (handler, started, done, release, peak_getter) — ``started``/``done`` are
        semaphores released on callback entry/exit, ``release`` an event the callbacks await,
        and ``peak_getter()`` returns the max concurrency observed so far.
    """
    started = asyncio.Semaphore(0)
    done = asyncio.Semaphore(0)
    release = asyncio.Event()
    state = {"concurrent": 0, "peak": 0}

    async def handler(_msg: IncomingMessage) -> None:
        state["concurrent"] += 1
        state["peak"] = max(state["peak"], state["concurrent"])
        started.release()
        await release.wait()
        state["concurrent"] -= 1
        done.release()

    return handler, started, done, release, lambda: state["peak"]


@pytest.mark.asyncio
async def test_subscribe_max_in_flight_runs_callbacks_concurrently() -> None:
    """max_in_flight lets up to N callbacks run at once instead of one-at-a-time.

    Regression guard: the cap used to wrap an awaited call (``async with semaphore: await
    _dispatch_one``), holding the slot for the callback's whole duration, so it serialized
    every message despite max_in_flight. This asserts three callbacks are actually in flight
    together — it fails against that serial implementation.
    """
    client, fake = _make_client()
    handler, started, done, release, peak = _concurrency_probe()

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler, max_in_flight=3)
    raw = fake.subscribed[-1][2]
    for _ in range(3):
        await raw.queue.put(_FakeMsg(data=b"{}"))

    for _ in range(3):  # all three reach the barrier concurrently
        await asyncio.wait_for(started.acquire(), timeout=2.0)
    assert peak() == 3

    release.set()
    for _ in range(3):
        await asyncio.wait_for(done.acquire(), timeout=2.0)
    await raw.queue.put(None)
    await sub.unsubscribe()


@pytest.mark.asyncio
async def test_subscribe_max_in_flight_bounds_concurrency() -> None:
    """max_in_flight caps simultaneous callbacks — never more than N, even with more queued."""
    client, fake = _make_client()
    handler, started, done, release, peak = _concurrency_probe()

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler, max_in_flight=2)
    raw = fake.subscribed[-1][2]
    for _ in range(5):
        await raw.queue.put(_FakeMsg(data=b"{}"))

    for _ in range(2):  # exactly two may start before any completes
        await asyncio.wait_for(started.acquire(), timeout=2.0)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(started.acquire(), timeout=0.2)
    assert peak() == 2

    release.set()
    for _ in range(5):
        await asyncio.wait_for(done.acquire(), timeout=2.0)
    assert peak() == 2  # cap held across the whole run
    await raw.queue.put(None)
    await sub.unsubscribe()


@pytest.mark.asyncio
async def test_subscribe_serial_when_max_in_flight_unset() -> None:
    """Without max_in_flight, callbacks stay strictly serial (in-order) — the default that
    subscribers relying on ordering depend on is unchanged by the concurrency path."""
    client, fake = _make_client()
    handler, started, done, release, peak = _concurrency_probe()

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler)  # no max_in_flight
    raw = fake.subscribed[-1][2]
    for _ in range(2):
        await raw.queue.put(_FakeMsg(data=b"{}"))

    await asyncio.wait_for(started.acquire(), timeout=2.0)
    with pytest.raises(asyncio.TimeoutError):  # second must not start until the first finishes
        await asyncio.wait_for(started.acquire(), timeout=0.2)
    assert peak() == 1

    release.set()
    for _ in range(2):
        await asyncio.wait_for(done.acquire(), timeout=2.0)
    assert peak() == 1
    await raw.queue.put(None)
    await sub.unsubscribe()


@pytest.mark.asyncio
async def test_subscribe_max_in_flight_joins_callbacks_when_stream_ends() -> None:
    """the dispatch loop ending normally waits for its in-flight callbacks.

    Regression guard: the message stream can end on its own (server-side unsubscribe,
    connection drain) rather than by cancellation. Cleaning up in-flight callbacks only on
    the cancellation path left them running unowned — the loop task finished, so the later
    ``unsubscribe`` cancelled an already-completed task and never reached them.
    """
    client, fake = _make_client()
    release = asyncio.Event()
    entered = asyncio.Semaphore(0)
    finished = False

    async def handler(_msg: IncomingMessage) -> None:
        nonlocal finished
        entered.release()
        await release.wait()
        finished = True

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler, max_in_flight=2)
    raw = fake.subscribed[-1][2]
    await raw.queue.put(_FakeMsg(data=b"{}"))
    await asyncio.wait_for(entered.acquire(), timeout=2.0)

    await raw.queue.put(None)  # stream ends while the callback is still in flight
    await asyncio.sleep(0)
    assert not sub.dispatch_task.done(), "loop must not finish while a callback is in flight"

    release.set()
    await asyncio.wait_for(sub.dispatch_task, timeout=2.0)
    assert finished
    await sub.unsubscribe()


@pytest.mark.asyncio
async def test_subscribe_max_in_flight_unsubscribe_awaits_inflight_cancellation() -> None:
    """unsubscribe does not return until cancelled callbacks have finished unwinding.

    Regression guard: firing ``task.cancel()`` without joining let ``unsubscribe`` — and so
    :meth:`NatsClient.shutdown`, which unsubscribes and then drains the connection — return
    while a callback was still running its cleanup, pulling the connection out from under an
    in-flight reply. The serial path always joined its callback via the dispatch task.
    """
    client, fake = _make_client()
    entered = asyncio.Semaphore(0)
    cleanup_done = False

    async def handler(_msg: IncomingMessage) -> None:
        nonlocal cleanup_done
        entered.release()
        try:
            await asyncio.Event().wait()  # park until cancelled
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)  # cleanup work that must be allowed to finish
            cleanup_done = True
            raise

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler, max_in_flight=2)
    raw = fake.subscribed[-1][2]
    await raw.queue.put(_FakeMsg(data=b"{}"))
    await asyncio.wait_for(entered.acquire(), timeout=2.0)

    await asyncio.wait_for(sub.unsubscribe(), timeout=2.0)
    assert cleanup_done, "unsubscribe returned before the in-flight callback finished unwinding"


@pytest.mark.asyncio
async def test_subscribe_max_in_flight_unsubscribe_joins_every_sibling() -> None:
    """all concurrently-parked callbacks are unwound before unsubscribe returns, not just one.

    The cap's whole point is several callbacks in flight at once, so the teardown join has to
    cover the full set — a partial join would leave siblings running against a closing
    connection exactly when it matters most.
    """
    client, fake = _make_client()
    entered = asyncio.Semaphore(0)
    unwound: list[int] = []

    async def handler(_msg: IncomingMessage) -> None:
        entered.release()
        try:
            await asyncio.Event().wait()  # park until cancelled
        except asyncio.CancelledError:
            await asyncio.sleep(0.02)  # cleanup work that must be allowed to finish
            unwound.append(1)
            raise

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler, max_in_flight=3)
    raw = fake.subscribed[-1][2]
    for _ in range(3):
        await raw.queue.put(_FakeMsg(data=b"{}"))
    for _ in range(3):
        await asyncio.wait_for(entered.acquire(), timeout=2.0)

    await asyncio.wait_for(sub.unsubscribe(), timeout=2.0)
    assert len(unwound) == 3, f"only {len(unwound)}/3 callbacks finished unwinding"


@pytest.mark.asyncio
async def test_subscribe_max_in_flight_loop_crash_logs_real_error_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a message-stream failure is logged with its own error type, not a wrapper's.

    Regression guard: the bounded path runs inside an ``asyncio.TaskGroup``, and an exception
    allowed to escape into ``TaskGroup.__aexit__`` comes back wrapped in an ``ExceptionGroup``
    — which would reduce every transport failure in the log to ``error_type=ExceptionGroup``
    with the real message buried.
    """
    client, fake = _make_client()

    async def handler(_msg: IncomingMessage) -> None:
        return None

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler, max_in_flight=2)
    raw = fake.subscribed[-1][2]

    with caplog.at_level(logging.ERROR):
        await raw.queue.put(_StreamBoom("nats transport went away"))
        await asyncio.wait_for(sub.dispatch_task, timeout=2.0)

    crashes = [rec for rec in caplog.records if rec.message == "subscription dispatch loop crashed"]
    assert len(crashes) == 1
    logged = crashes[0].extra_data  # type: ignore[attr-defined]
    assert logged["error_type"] == "RuntimeError"
    assert "nats transport went away" in logged["error"]
    await sub.unsubscribe()


async def _stamped_behind_a_busy_callback(max_in_flight: int | None) -> tuple[float, float, float]:
    """queue a second message behind a callback that holds the only slot, and date it.

    the first callback parks until released; the second message is put on the connection
    while it is parked, and the test waits until the client has taken it off the
    connection before recording ``after_arrival``. the park then lasts a further
    measurable stretch before the second callback can start.

    :param max_in_flight: the cap to subscribe with; ``1`` or ``None`` both leave one slot
    :ptype max_in_flight: int | None
    :return: (``after_arrival``, the second message's ``monotonic_received``, when its callback started)
    :rtype: tuple[float, float, float]
    """
    client, fake = _make_client()
    release = asyncio.Event()
    first_entered = asyncio.Event()
    second: asyncio.Future[tuple[float, float]] = asyncio.get_running_loop().create_future()

    async def handler(msg: IncomingMessage) -> None:
        if msg.data == b"first":
            first_entered.set()
            await release.wait()
            return
        second.set_result((msg.monotonic_received, time.monotonic()))

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler, max_in_flight=max_in_flight)
    raw = fake.subscribed[-1][2]
    await raw.queue.put(_FakeMsg(data=b"first"))
    await asyncio.wait_for(first_entered.wait(), timeout=2.0)

    async def _taken_off_the_connection() -> None:
        while not raw.queue.empty():
            await asyncio.sleep(0)

    await raw.queue.put(_FakeMsg(data=b"second"))
    # a client that leaves the message on the connection while a callback holds the slot
    # never takes it here, and cannot date its arrival.
    await asyncio.wait_for(_taken_off_the_connection(), timeout=2.0)
    after_arrival = time.monotonic()
    await asyncio.sleep(0.2)  # the second message waits here, received but not started
    release.set()

    received, started = await asyncio.wait_for(second, timeout=2.0)
    await raw.queue.put(None)
    await sub.unsubscribe()
    return after_arrival, received, started


@pytest.mark.asyncio
@pytest.mark.parametrize("max_in_flight", [1, None], ids=["bounded", "serial"])
async def test_a_message_is_dated_when_it_arrives_not_when_its_callback_starts(max_in_flight: int | None) -> None:
    """``monotonic_received`` counts the time a message waited for a callback slot.

    a request/reply server holds each request to the deadline its caller set, and the
    caller's clock started when it sent. dated from the callback's start instead, a
    request that queued behind a busy subscription looks fresh however long it waited,
    and the server runs work whose caller has already given up.
    """
    after_arrival, received, started = await _stamped_behind_a_busy_callback(max_in_flight)

    assert received <= after_arrival, "the message was dated after the client had already taken it"
    assert started - received >= 0.2, "the wait for a slot is missing from the message's age"


def test_a_message_built_by_hand_is_dated_when_it_is_built() -> None:
    """a hand-built envelope (a test, an in-process relay) was received when it was made."""
    before = time.monotonic()
    msg = IncomingMessage(data=b"{}", reply_subject=None, subject="3tears.tools.call")
    assert before <= msg.monotonic_received <= time.monotonic()


def test_the_receipt_time_is_not_part_of_a_messages_identity() -> None:
    """the same message taken twice is still the same message."""
    taken_early = IncomingMessage(data=b"{}", reply_subject=None, subject="s", monotonic_received=1.0)
    taken_late = IncomingMessage(data=b"{}", reply_subject=None, subject="s", monotonic_received=2.0)
    assert taken_early == taken_late


@pytest.mark.asyncio
async def test_request_typed_round_trip() -> None:
    """request encodes message, decodes response into declared type."""
    client, fake = _make_client()
    fake.request_response = _Reply(ok=True).model_dump_json().encode("utf-8")
    response = await client.request(
        subject=Subjects.tools_call(),
        message=_Hello(greeting="ping", count=1),
        response_type=_Reply,
        timeout=timedelta(seconds=2),
    )
    assert response == _Reply(ok=True)
    assert fake.request_calls[0][2] == 2.0  # timeout converted to seconds


@pytest.mark.asyncio
async def test_request_decode_failure_raises_request_error() -> None:
    """response that fails to decode raises RequestError."""
    client, fake = _make_client()
    fake.request_response = b'{"not_a_valid_reply": 1}'
    with pytest.raises(RequestError):
        await client.request(
            subject=Subjects.tools_call(),
            message=_Hello(greeting="x", count=1),
            response_type=_Reply,
        )


@pytest.mark.asyncio
async def test_request_timeout_maps_to_request_error() -> None:
    """nats-py TimeoutError maps to RequestError."""
    from nats.errors import TimeoutError as NatsTimeout

    class _TimeoutClient(_FakeNatsPyClient):
        async def request(
            self, subject: str, payload: bytes, timeout: float, headers: dict[str, str] | None = None
        ) -> _FakeMsg:
            raise NatsTimeout()

    fake = _TimeoutClient()
    client = NatsClient(raw=fake, namespace="3tears", client_name="t")  # type: ignore[arg-type]
    with pytest.raises(RequestError) as exc_info:
        await client.request_raw(
            subject=Subjects.tools_call(),
            payload=b"x",
            timeout=timedelta(seconds=1),
        )
    assert "timed out" in str(exc_info.value)


@pytest.mark.asyncio
async def test_unsubscribe_marks_closed_and_drops_underlying() -> None:
    """unsubscribe is idempotent and unsubscribes underlying."""
    client, fake = _make_client()

    async def handler(_msg: IncomingMessage) -> None:
        pass

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler)
    assert sub.is_closed is False
    await client.unsubscribe(sub)
    assert sub.is_closed is True
    fake_sub = fake.subscribed[0][2]
    assert fake_sub.unsubscribed is True
    # second call is a no-op
    await client.unsubscribe(sub)


@pytest.mark.asyncio
async def test_shutdown_drains_subscriptions() -> None:
    """shutdown unsubscribes everything and drains underlying client."""
    client, fake = _make_client()

    async def handler(_msg: IncomingMessage) -> None:
        pass

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler)
    await client.shutdown(drain_timeout=timedelta(seconds=1))
    assert sub.is_closed is True
    assert fake.is_closed is True


@pytest.mark.asyncio
async def test_subscribe_callback_receives_incoming_message_envelope() -> None:
    """raw subscribe callback receives :class:`IncomingMessage` carrying data + reply_subject."""
    client, fake = _make_client()
    received: list[IncomingMessage] = []

    async def handler(msg: IncomingMessage) -> None:
        received.append(msg)

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler)
    fake_sub = fake.subscribed[0][2]
    await fake_sub.queue.put(_FakeMsg(data=b"payload-bytes", reply="3tears._INBOX.42"))
    await asyncio.sleep(0.05)
    assert len(received) == 1
    assert received[0].data == b"payload-bytes"
    assert received[0].reply_subject == "3tears._INBOX.42"
    await client.unsubscribe(sub)


@pytest.mark.asyncio
async def test_subscribe_callback_reply_subject_none_for_pubsub() -> None:
    """raw subscribe callback receives ``reply_subject=None`` when producer skipped reply-to."""
    client, fake = _make_client()
    received: list[IncomingMessage] = []

    async def handler(msg: IncomingMessage) -> None:
        received.append(msg)

    sub = await client.subscribe(subject=Subjects.tools_call(), cb=handler)
    fake_sub = fake.subscribed[0][2]
    # _FakeMsg.reply defaults to "" — the wrapper coerces empty to None
    await fake_sub.queue.put(_FakeMsg(data=b"pubsub"))
    await asyncio.sleep(0.05)
    assert received == [
        IncomingMessage(data=b"pubsub", reply_subject=None, subject="3tears.tools.call"),
    ]
    await client.unsubscribe(sub)


@pytest.mark.asyncio
async def test_connect_validates_url() -> None:
    """connect rejects empty nats_url."""
    from threetears.nats import NatsClientError

    with pytest.raises(NatsClientError):
        await NatsClient.connect(nats_url="", client_name="x", nats_subject_namespace="3tears")


@pytest.mark.asyncio
async def test_connect_validates_client_name() -> None:
    """connect rejects empty client_name."""
    from threetears.nats import NatsClientError

    with pytest.raises(NatsClientError):
        await NatsClient.connect(nats_url="nats://x", client_name="", nats_subject_namespace="3tears")


@pytest.mark.asyncio
async def test_connect_validates_namespace() -> None:
    """connect rejects empty subject namespace."""
    from threetears.nats import NatsClientError

    with pytest.raises(NatsClientError):
        await NatsClient.connect(
            nats_url="nats://x",
            client_name="x",
            nats_subject_namespace="",
        )


@pytest.mark.asyncio
async def test_connect_passes_credentials_and_scoped_inbox() -> None:
    """the auth_token provider, user_credentials, and a scoped inbox_prefix reach the connect options."""

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        auth_token=lambda: "bootstrap-tok",
        user_credentials="/run/secrets/agent.creds",
        inbox_prefix="_INBOX_agent_pod_pod-1",
        verify_jetstream=False,
    )

    options = captured["options"]
    assert options["token"]() == "bootstrap-tok"  # a provider callable; nats-py invokes it per connect
    assert options["user_credentials"] == "/run/secrets/agent.creds"
    assert options["inbox_prefix"] == b"_INBOX_agent_pod_pod-1"  # bytes, scoped per-principal


@pytest.mark.asyncio
async def test_connect_auth_token_provider_is_reinvoked_per_connect() -> None:
    """the auth_token provider is passed through UNWRAPPED so nats-py re-invokes it on every
    (re)connect — each reconnect presents a freshly-minted token, never a cached (expired) snapshot."""

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    minted: list[str] = []

    def _mint() -> str:
        token = f"tok-{len(minted)}"
        minted.append(token)
        return token

    await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        auth_token=_mint,
        verify_jetstream=False,
    )

    provider = captured["options"]["token"]
    # stored as the callable itself (not a snapshotted string): successive calls yield successive
    # fresh tokens, which is exactly what nats-py's per-(re)connect invocation relies on.
    assert callable(provider)
    assert provider() == "tok-0"
    assert provider() == "tok-1"


@pytest.mark.asyncio
async def test_connect_passes_user_and_password() -> None:
    """user + password reach the nats-py connect options (config-mode static auth_users)."""

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="gateway-svc",
        user="gateway",
        password="s3cret",
        verify_jetstream=False,
    )

    options = captured["options"]
    assert options["user"] == "gateway"
    assert options["password"] == "s3cret"


@pytest.mark.asyncio
async def test_connect_omits_credential_options_when_absent() -> None:
    """anonymous connect (the legacy shared bus) sets none of the credential/inbox options."""

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        verify_jetstream=False,
    )

    options = captured["options"]
    assert "token" not in options
    assert "user_credentials" not in options
    assert "user" not in options
    assert "password" not in options
    assert "inbox_prefix" not in options


@pytest.mark.asyncio
async def test_connect_uses_forever_reconnect() -> None:
    """runtime reconnect is unbounded: the options reaching nats-py carry
    ``max_reconnect_attempts=-1`` (forever) paced by a bounded per-attempt wait.

    this is the k8s-resilience contract -- a NATS outage of ANY duration must be
    ridden out and auto-recovered with no human action, never give up after a
    finite ceiling. the previous value (100, ~200s of budget) closed the client
    for good on any longer outage, bricking every service with no self-heal.
    """
    import threetears.nats.client as client_module

    # the contract the constant encodes is forever, not a finite ceiling.
    assert client_module.RUNTIME_MAX_RECONNECT_ATTEMPTS == -1

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        verify_jetstream=False,
    )

    options = captured["options"]
    # forever-reconnect: the value that actually reaches nats-py (``< 0`` ==
    # unbounded; nats-py never empties the server pool, so it never raises
    # NoServersError and never permanently closes the client on a reconnect).
    assert options["max_reconnect_attempts"] == -1
    assert options["allow_reconnect"] is True
    # each attempt is paced so forever-retry is a bounded loop, not a hot spin.
    assert options["reconnect_time_wait"] == 2


@pytest.mark.asyncio
async def test_dispatch_loop_survives_message_gap_across_reconnect() -> None:
    """the dispatch loop keeps delivering after a quiet gap (a reconnect window).

    the audit's failure mode: after a long outage the old finite-ceiling client
    CLOSED, which ended ``raw_sub.messages`` so the dispatch loop exited silently
    -- messages that resumed post-recovery were never delivered. with
    forever-reconnect the client never closes and nats-py replays the
    subscription on the SAME object, so the loop reads the same queue across the
    gap. here the fake's message stream goes quiet then resumes (no
    close/sentinel); the loop must still deliver the post-gap message and stay
    alive.
    """
    client, fake = _make_client()
    received: list[_Hello] = []

    async def on_msg(msg: _Hello) -> None:
        received.append(msg)

    sub = await client.subscribe_typed(
        subject=Subjects.tools_call(),
        cb=on_msg,
        message_type=_Hello,
    )
    fake_sub = fake.subscribed[0][2]

    # pre-outage message delivered.
    before = _Hello(greeting="before", count=1)
    await fake_sub.queue.put(_FakeMsg(data=before.model_dump_json().encode("utf-8")))
    await asyncio.sleep(0.05)
    assert received == [before]

    # a quiet gap stands in for the disconnect/reconnect window: no message and
    # NO close/sentinel. the loop must NOT end.
    await asyncio.sleep(0.05)
    assert sub.is_closed is False
    assert sub.dispatch_task.done() is False

    # post-recovery message: nats-py replayed the SUB onto the same queue, so the
    # SAME dispatch loop delivers it.
    after = _Hello(greeting="after", count=2)
    await fake_sub.queue.put(_FakeMsg(data=after.model_dump_json().encode("utf-8")))
    await asyncio.sleep(0.05)
    assert received == [before, after]
    assert sub.dispatch_task.done() is False

    await client.unsubscribe(sub)


@pytest.mark.asyncio
async def test_reconnect_callbacks_fan_out_on_reconnect() -> None:
    """callbacks registered via ``add_reconnect_callback`` fire in order on reconnect.

    forever-reconnect rides out an outage and replays subscriptions, but the BROKER
    may have dropped state backing a short-lived credential meanwhile; a consumer
    hook re-establishes it once the connection returns. this pins the shared-list
    bridge: nats-py has a single ``reconnected_cb`` slot wired at connect time, and
    the instance adopts the SAME list the dispatcher closes over, so post-connect
    registrations are visible to the already-installed slot.
    """

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    client = await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        verify_jetstream=False,
    )

    order: list[str] = []

    async def _first() -> None:
        order.append("first")

    async def _second() -> None:
        order.append("second")

    client.add_reconnect_callback(_first)
    client.add_reconnect_callback(_second)

    # invoke the exact slot nats-py would call on a reconnect.
    await captured["options"]["reconnected_cb"]()

    assert order == ["first", "second"]


@pytest.mark.asyncio
async def test_reconnect_callback_failure_is_isolated() -> None:
    """one reconnect hook raising is logged and does not abort the others.

    a re-mint hook that fails must not break the callback chain or the nats-py
    reconnect path -- otherwise a single bad consumer would re-introduce the wedge
    forever-reconnect exists to prevent.
    """

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    client = await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        verify_jetstream=False,
    )

    ran: list[str] = []

    async def _boom() -> None:
        ran.append("boom")
        raise RuntimeError("re-mint failed")

    async def _after() -> None:
        ran.append("after")

    client.add_reconnect_callback(_boom)
    client.add_reconnect_callback(_after)

    # must NOT raise: the dispatcher logs the failure and continues to the next hook.
    await captured["options"]["reconnected_cb"]()

    assert ran == ["boom", "after"]


# ---------------------------------------------------------------------------
# reconnect() — proactive force-reconnect primitive (NATS-JWT re-auth)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconnect_triggers_nats_py_reconnect_when_connected() -> None:
    """on a CONNECTED client, reconnect() drives nats-py's own op-error reconnect path.

    this is the proactive NATS-JWT re-auth primitive: forcing a reconnect while the current
    short-lived user JWT is still valid makes nats-py re-run the auth-callout and mint a FRESH
    JWT, so the connection never reaches the auth-expiry close (which nats-py routes straight to
    a terminal ``_close``, bypassing forever-reconnect). the synthesized error is a
    StaleConnectionError -- the connection is about to go stale as the JWT nears expiry.
    """
    from nats.errors import StaleConnectionError

    client, fake = _make_client()
    fake.is_connected = True
    fake.is_closed = False

    await client.reconnect()

    assert len(fake.op_err_calls) == 1
    assert isinstance(fake.op_err_calls[0], StaleConnectionError)


@pytest.mark.asyncio
async def test_reconnect_raises_on_closed_client() -> None:
    """reconnect() on a terminally-closed client raises -- it cannot revive a closed ``_raw``.

    once nats-py has run ``_close(CLOSED)`` (the auth-expiry terminal path), ``_attempt_reconnect``
    early-returns on ``is_closed``; a proactive trigger cannot help. the caller's reactive
    self-heal path (a fresh re-establish) owns that case. failing loud keeps the two paths distinct
    and never silently lets ``_process_op_err`` fall into its connection-closing else-branch.
    """
    from threetears.nats import NatsClientError

    client, fake = _make_client()
    fake.is_closed = True

    with pytest.raises(NatsClientError):
        await client.reconnect()
    assert fake.op_err_calls == []


@pytest.mark.asyncio
async def test_reconnect_noops_when_not_currently_connected() -> None:
    """reconnect() is a no-op when not connected (but not closed) -- a reconnect is already in flight.

    forever-reconnect drives an in-flight reconnect after a network drop. forcing another through
    ``_process_op_err`` while disconnected would hit its else-branch and ``_close`` the client; the
    ``is_connected`` guard keeps reconnect() out of that branch entirely.
    """
    client, fake = _make_client()
    fake.is_connected = False
    fake.is_closed = False

    await client.reconnect()

    assert fake.op_err_calls == []


@pytest.mark.asyncio
async def test_ping_round_trips_after_the_pending_buffer() -> None:
    """ping writes out what is pending, THEN pings: its PONG must answer for what came before."""
    client, fake = _make_client()
    fake.is_connected = True
    fake.queue_pending(b"UNSUB 1\r\n")
    result = await client.ping(timeout=1.5)
    assert result is True
    assert fake.wire == ["UNSUB 1", "PING"]
    assert fake.pending_buffer() == ([], 0)


@pytest.mark.asyncio
async def test_the_public_round_trip_on_a_raw_connection_follows_its_pending_sub() -> None:
    """a raw connection's SUB goes out before the PING whose PONG the caller takes as proof of it.

    nats-py's own flush writes the PING first, so a subscribe-then-flush could return before the
    server knew the subscription; ``round_trip`` is the barrier a raw-connection caller uses instead.
    """
    from threetears.nats import round_trip

    fake = _FakeNatsPyClient()
    fake.is_connected = True
    fake.queue_pending(b"SUB events 1\r\n")
    await round_trip(fake, timeout=1.5)
    assert fake.wire == ["SUB events 1", "PING"]
    assert fake.pending_buffer() == ([], 0)


async def _a_ping_on_a_backpressured_socket() -> float:
    """``ping(timeout=0.05)`` on a socket the server stopped reading, under the test's 2 s cap: it answers False and
    hands the transport its bytes in order; the seconds the ping took."""
    client, fake = _make_client()
    fake.is_connected = True
    fake.backpressured = True
    fake.answers_pings = False
    fake.queue_pending(b"PUB tokens 1\r\nA\r\n")

    started = time.monotonic()
    result = await asyncio.wait_for(client.ping(timeout=0.05), timeout=2.0)
    took = time.monotonic() - started

    assert result is False
    assert fake.wire == ["PUB tokens 1\r\nA", "PING"]  # handed to the transport in order, never waited on
    return took


@pytest.mark.asyncio
async def test_a_ping_on_a_backpressured_socket_answers_false_within_its_timeout() -> None:
    """a socket the server stopped reading is what a health probe exists to catch.

    nats-py's forced flush waits on the flusher with no bound and swallows a cancellation, so a
    round trip that went through it outlived the probe's timeout by as long as the socket stayed
    wedged. The PING queued behind the buffer never reaches the server, so no PONG comes. How soon
    the ping answers is bounded apart, in
    ``test_a_ping_on_a_backpressured_socket_answers_in_under_a_second``.
    """
    await _a_ping_on_a_backpressured_socket()


@pytest.mark.asyncio
@pytest.mark.loop_timing
async def test_a_ping_on_a_backpressured_socket_answers_in_under_a_second() -> None:
    """the speed bound of the test above: a 50 ms ping timeout answers under 1 s. A timing, so it runs apart; that the
    ping answers False at all is the test above, which every suite runs."""
    assert await _a_ping_on_a_backpressured_socket() < 1.0


@pytest.mark.asyncio
async def test_a_round_trip_that_is_cancelled_stays_cancelled() -> None:
    """a shutdown or a bounded drain cancels a round trip; the cancellation must not be discarded."""
    client, fake = _make_client()
    fake.is_connected = True
    fake.backpressured = True
    fake.answers_pings = False
    flushing = asyncio.create_task(client.flush(timeout=30.0))
    for _ in range(5):
        await asyncio.sleep(0)

    flushing.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(flushing, timeout=2.0)


@pytest.mark.asyncio
async def test_ping_returns_false_when_disconnected() -> None:
    """ping short-circuits when the local socket reports disconnected."""
    client, fake = _make_client()
    fake.is_connected = False
    result = await client.ping()
    assert result is False
    assert fake.wire == []


@pytest.mark.asyncio
async def test_a_ping_that_times_out_leaves_its_pong_future_for_the_late_pong() -> None:
    """a timed-out ping reports False and abandons the WAIT, never the future.

    nats-py's own flush cancels the future and leaves it in its PONG queue; the late PONG then
    raises in the read loop and ends it. A pending future is resolved by that PONG harmlessly.
    """
    client, fake = _make_client()
    fake.is_connected = True
    fake.answers_pings = False

    assert await client.ping(timeout=0.05) is False

    assert len(fake.pongs) == 1
    assert not fake.pongs[0].cancelled()
    fake.pongs[0].set_result(True)  # the late PONG: must not raise


# ---------------------------------------------------------------------------
# JetStream durable-delivery helpers
# ---------------------------------------------------------------------------


def _client_with_js() -> tuple[NatsClient, Any]:
    """build a client whose JetStream context is a mock JS recorder.

    ``jetstream_context()`` returns ``self._raw.jetstream()``, so the seam is
    stubbed on the fake raw client (the wrapper method is read-only).
    """
    client, fake = _make_client()
    js = MagicMock()
    js.add_stream = AsyncMock()
    js.update_stream = AsyncMock()
    # a live stream, on one server: what an update of one reads its replica count from
    js.stream_info = AsyncMock(return_value=MagicMock(config=MagicMock(num_replicas=1)))
    js.publish = AsyncMock()
    js.subscribe = AsyncMock(return_value="sub-handle")
    # a fresh server: no durable exists yet, so a bind creates it with the config it is given
    js.consumer_info = AsyncMock(side_effect=NatsNotFoundError())
    js.add_consumer = AsyncMock()
    # the lookup nats-py's own bind makes when no stream is named
    js.find_stream_name_by_subject = AsyncMock(return_value="3tears-found-by-subject")
    fake.jetstream = MagicMock(return_value=js)  # type: ignore[attr-defined]
    return client, js


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_creates_and_returns_full_name() -> None:
    """ensure_jetstream_stream adds the stream and returns the prefixed name."""
    from nats.js.api import StorageType

    client, js = _client_with_js()
    full = await client.ensure_jetstream_stream(
        name="channels-deliver",
        subjects=["3tears.channels.deliver.*"],
        storage="file",
    )

    assert full == "3tears-channels-deliver"
    js.add_stream.assert_awaited_once()
    js.update_stream.assert_not_awaited()
    config = js.add_stream.await_args.args[0]
    assert config.name == "3tears-channels-deliver"
    assert config.subjects == ["3tears.channels.deliver.*"]
    assert config.storage == StorageType.FILE


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_memory_storage() -> None:
    """storage='memory' selects the MEMORY storage type."""
    from nats.js.api import StorageType

    client, js = _client_with_js()
    await client.ensure_jetstream_stream(
        name="ephemeral",
        subjects=["3tears.x.*"],
        storage="memory",
    )
    config = js.add_stream.await_args.args[0]
    assert config.storage == StorageType.MEMORY


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_defaults_to_memory() -> None:
    """NATS is the L2 tier in 3tears: with no storage arg the stream is MEMORY, never FILE."""
    from nats.js.api import StorageType

    client, js = _client_with_js()
    await client.ensure_jetstream_stream(name="default", subjects=["3tears.x.*"])
    config = js.add_stream.await_args.args[0]
    assert config.storage == StorageType.MEMORY


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_applies_retention_bounds() -> None:
    """a stream whose messages are addressed to ONE waiter needs both bounds.

    without ``max_age`` a caller that never returns for its answer leaves it resident for the life of
    the stream; without ``max_msgs_per_subject=1`` a retried delivery leaves a stale first answer
    behind for the next waiter on that subject to pick up.
    """
    client, js = _client_with_js()
    await client.ensure_jetstream_stream(
        name="tools-results",
        subjects=["3tears.tools.result.>"],
        max_age_seconds=900.0,
        max_msgs_per_subject=1,
    )
    config = js.add_stream.await_args.args[0]
    assert config.max_age == 900.0
    assert config.max_msgs_per_subject == 1


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_leaves_retention_unbounded_by_default() -> None:
    """existing streams must not silently acquire a retention bound they never had."""
    client, js = _client_with_js()
    await client.ensure_jetstream_stream(name="plain", subjects=["3tears.x.*"])
    config = js.add_stream.await_args.args[0]
    assert config.max_age is None


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_reconciles_existing() -> None:
    """when the stream already exists, fall back to update_stream (reconcile)."""
    client, js = _client_with_js()
    js.add_stream.side_effect = RuntimeError("stream name already in use")

    full = await client.ensure_jetstream_stream(
        name="channels-deliver",
        subjects=["3tears.channels.deliver.*", "3tears.channels.deliver.slack"],
        storage="file",
    )

    assert full == "3tears-channels-deliver"
    js.update_stream.assert_awaited_once()
    config = js.update_stream.await_args.args[0]
    assert config.subjects == [
        "3tears.channels.deliver.*",
        "3tears.channels.deliver.slack",
    ]
    assert config.num_replicas == 1, "the update did not carry the live stream's replica count"


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_propagates_when_both_fail() -> None:
    """a malformed config that fails create AND update surfaces, not silently."""
    client, js = _client_with_js()
    js.add_stream.side_effect = RuntimeError("create failed")
    js.update_stream.side_effect = ValueError("malformed config")

    with pytest.raises(ValueError, match="malformed config"):
        await client.ensure_jetstream_stream(
            name="bad",
            subjects=["3tears.x.*"],
            storage="file",
        )


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_reconciles_existing_on_the_same_storage() -> None:
    """a live stream read back on the storage it is declared on is reconciled by update_stream."""
    from nats.js.api import StorageType

    client, js = _client_with_js()
    js.add_stream.side_effect = RuntimeError("stream name already in use")
    js.stream_info.return_value = MagicMock(config=MagicMock(num_replicas=3, storage=StorageType.MEMORY))

    await client.ensure_jetstream_stream(name="audit", subjects=["3tears.audit.>"], max_bytes=1024)

    js.update_stream.assert_awaited_once()
    config = js.update_stream.await_args.args[0]
    assert (config.storage, config.max_bytes, config.num_replicas) == (StorageType.MEMORY, 1024, 3)


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_leaves_a_stream_live_on_another_storage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a live stream on a different storage is not updated (JetStream refuses that), and a WARNING says so."""
    from nats.js.api import StorageType

    client, js = _client_with_js()
    js.add_stream.side_effect = RuntimeError("stream name already in use")
    js.stream_info.return_value = MagicMock(config=MagicMock(num_replicas=3, storage=StorageType.FILE))

    with caplog.at_level(logging.WARNING, logger="threetears.nats.client"):
        full = await client.ensure_jetstream_stream(name="audit", subjects=["3tears.audit.>"], storage="memory")

    assert full == "3tears-audit"
    js.update_stream.assert_not_awaited()
    left = [rec for rec in caplog.records if "left as it is until it is migrated" in rec.getMessage()]
    assert len(left) == 1 and left[0].levelno == logging.WARNING
    assert left[0].extra_data == {  # type: ignore[attr-defined]
        "stream": "3tears-audit",
        "live_storage": "file",
        "declared_storage": "memory",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("unreadable", [None, "tape"])
async def test_ensure_jetstream_stream_reconciles_a_stream_whose_storage_cannot_be_read(unreadable: Any) -> None:
    """a live storage that is absent or unknown is never taken as "another storage": the update still runs."""
    client, js = _client_with_js()
    js.add_stream.side_effect = RuntimeError("stream name already in use")
    js.stream_info.return_value = MagicMock(config=MagicMock(num_replicas=1, storage=unreadable))
    js.update_stream.side_effect = ValueError("refused by the server")

    with pytest.raises(ValueError, match="refused by the server"):
        await client.ensure_jetstream_stream(name="audit", subjects=["3tears.audit.>"])
    js.update_stream.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_raises_on_subjects_overlap_err_code() -> None:
    """subjects claimed by a DIFFERENT stream (JetStream err_code 10065) raise, not reconcile.

    the buggy path called update_stream on a name that was never created, 404ing
    and masking the real 'subjects overlap' error. it must surface instead.
    """
    from threetears.nats.errors import StreamSubjectsOverlapError

    client, js = _client_with_js()

    class _OverlapError(Exception):
        err_code = 10065

    js.add_stream.side_effect = _OverlapError("stream creation rejected")

    with pytest.raises(StreamSubjectsOverlapError, match="overlap"):
        await client.ensure_jetstream_stream(
            name="events",
            subjects=["faidh.signals.arbitrary"],
            storage="file",
        )
    js.update_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_jetstream_stream_raises_on_subjects_overlap_message() -> None:
    """overlap detected via the JetStream message when no err_code is present."""
    from threetears.nats.errors import StreamSubjectsOverlapError

    client, js = _client_with_js()
    js.add_stream.side_effect = RuntimeError("subjects overlap with an existing stream")

    with pytest.raises(StreamSubjectsOverlapError):
        await client.ensure_jetstream_stream(
            name="events",
            subjects=["faidh.signals.arbitrary"],
            storage="file",
        )
    js.update_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_connect_requires_explicit_namespace() -> None:
    """there is no default namespace: omitting it fails loud (no silent shared subject space)."""
    with pytest.raises(TypeError):
        await NatsClient.connect(nats_url="nats://x", client_name="c")  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_jetstream_publish_awaits_puback() -> None:
    """jetstream_publish persists the payload via the JS context, under a native bound."""
    client, js = _client_with_js()
    subject = Subjects.channels_deliver("slack")
    await client.jetstream_publish(subject=subject, payload=b"answer-bytes")

    js.publish.assert_awaited_once_with(
        subject.path,
        b"answer-bytes",
        timeout=DEFAULT_JETSTREAM_PUBLISH_TIMEOUT.total_seconds(),
    )


class TestAPublishThatNeverGetsItsAck:
    """The ten-day wedge: an unacked publish used to hang its caller's loop forever.

    Every ingestion stream in a downstream fleet froze behind one of these. The diagnostic
    signature is why it earns this much test: 0% CPU, no DB connections, healthy NATS
    read-loop and ping tasks, zero error lines, the process reporting itself up for days.
    Nothing in logs, metrics, or py-spy named it -- it took walking `cr_await` by hand.
    """

    @pytest.mark.asyncio
    async def test_a_publish_that_never_acks_raises_instead_of_hanging(self) -> None:
        """The caller gets an error and its loop back, rather than blocking forever.

        :return: nothing
        :rtype: None
        """
        from threetears.nats.errors import PublishTimeoutError

        client, js = _client_with_js()

        async def _never_acks(*_args: Any, **_kwargs: Any) -> None:
            await asyncio.sleep(3600)

        js.publish = _never_acks

        with pytest.raises(PublishTimeoutError):
            await client.jetstream_publish(subject=Subjects.channels_deliver("slack"), payload=b"x", timeout=0.05)

    @pytest.mark.asyncio
    async def test_a_publish_that_swallows_cancellation_still_frees_its_caller(self) -> None:
        """The half a caller cannot defend against, and the reason a plain wait_for is not enough.

        `nats-py`'s `Client._flush_pending` ends in `except asyncio.CancelledError: pass`, so a
        publish wedged in the flush path absorbs the cancellation and keeps running. An outer
        `wait_for` then waits forever for a task it already cancelled -- which is exactly what
        the downstream report observed at the 900s mark with a 300s guard. The fake here
        reproduces that behaviour rather than describing it.

        :return: nothing
        :rtype: None
        """
        from threetears.nats.errors import PublishTimeoutError

        client, js = _client_with_js()
        entered = asyncio.Event()

        async def _swallows_the_first_cancellation(*_args: Any, **_kwargs: Any) -> None:
            entered.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                # Precisely what `Client._flush_pending` does: catch, and carry on.
                pass
            # Bounded rather than a `while True`, so the loop can still close at teardown. One
            # swallowed cancellation is all it takes to strand a caller's `wait_for`, which is
            # the property under test; an unkillable task would additionally hang this suite's
            # own shutdown -- true of the real defect, and not something to prove twice.
            await asyncio.sleep(3600)

        js.publish = _swallows_the_first_cancellation

        with pytest.raises(PublishTimeoutError):
            await asyncio.wait_for(
                client.jetstream_publish(subject=Subjects.channels_deliver("slack"), payload=b"x", timeout=0.05),
                timeout=10,
            )
        assert entered.is_set()

    @pytest.mark.asyncio
    async def test_an_abandoned_publish_is_held_rather_than_dropped(self) -> None:
        """A still-running orphan keeps a reference, so the loop cannot GC it mid-flight.

        Dropping the last reference to a live task makes asyncio warn about a task that was
        "destroyed but it is pending" -- noise in exactly the incident where the log matters.

        After its swallowed cancellation the orphan waits on a future nothing else references, so
        the event loop holds no strong reference to it either: if the client let go of the task,
        a collection would reclaim it here. It must survive the collection, still running.

        :return: nothing
        :rtype: None
        """
        import gc
        import weakref

        from threetears.nats.errors import PublishTimeoutError

        client, js = _client_with_js()
        orphans: list[weakref.ref[asyncio.Task[Any]]] = []

        async def _swallows_the_first_cancellation(*_args: Any, **_kwargs: Any) -> None:
            task = asyncio.current_task()
            assert task is not None
            orphans.append(weakref.ref(task))
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                pass
            await asyncio.get_running_loop().create_future()

        js.publish = _swallows_the_first_cancellation

        with pytest.raises(PublishTimeoutError):
            await client.jetstream_publish(subject=Subjects.channels_deliver("slack"), payload=b"x", timeout=0.05)

        await asyncio.sleep(0)  # the cancellation lands; the orphan swallows it and waits again
        gc.collect()

        orphan = orphans[0]()
        assert orphan is not None, "the abandoned publish was garbage-collected while still pending"
        assert not orphan.done()
        orphan.cancel()
        await asyncio.wait({orphan})

    @pytest.mark.asyncio
    async def test_a_broker_rejection_is_still_a_plain_publish_error(self) -> None:
        """Bounding the call must not reclassify an ordinary failure as a timeout.

        :return: nothing
        :rtype: None
        """
        from threetears.nats.errors import PublishError, PublishTimeoutError

        client, js = _client_with_js()
        js.publish.side_effect = RuntimeError("stream not found")

        with pytest.raises(PublishError) as caught:
            await client.jetstream_publish(subject=Subjects.channels_deliver("slack"), payload=b"x")

        assert not isinstance(caught.value, PublishTimeoutError)

    @pytest.mark.asyncio
    async def test_the_native_bound_is_handed_to_nats_py(self) -> None:
        """Layer 1: nats-py bounds the ack wait itself rather than us relying on cancellation.

        The abandon path frees the caller but leaks a task, so it must stay the backstop and
        never the ordinary route. That only holds if the native timeout is actually passed.

        :return: nothing
        :rtype: None
        """
        client, js = _client_with_js()

        await client.jetstream_publish(subject=Subjects.channels_deliver("slack"), payload=b"x", timeout=2.5)

        assert js.publish.await_args.kwargs["timeout"] == 2.5


def _fake_js_msg(*, data: bytes = b"answer", num_delivered: int = 1) -> Any:
    """build a fake nats-py JetStream message for the bounded-cb tests."""
    msg = MagicMock()
    msg.data = data
    msg.metadata = MagicMock()
    msg.metadata.num_delivered = num_delivered
    msg.ack = AsyncMock()
    msg.nak = AsyncMock()
    return msg


@pytest.mark.asyncio
async def test_jetstream_subscribe_durable_binds_manual_ack_and_max_deliver() -> None:
    """the durable consumer binds manual-ack with a bounded max_deliver config."""
    from threetears.nats import JetStreamPushConsumer

    client, js = _client_with_js()
    subject = Subjects.channels_deliver("slack")
    cb = AsyncMock()

    handle = await client.jetstream_subscribe_durable(
        subject=subject,
        durable="slack-delivery",
        cb=cb,
        max_deliver=5,
        dead_letter_subject=Subjects.channels_deliver("deadletter"),
        stream="3tears-channels-deliver",
    )

    # the returned handle wraps the raw nats-py subscription rather than
    # exposing it directly -- see JetStreamPushConsumer's docstring for
    # why: the raw object is NOT compatible with NatsClient.unsubscribe()
    # (a real bug this wrapping fixes; a caller following the pattern
    # documented on subscribe()/unsubscribe() hit an AttributeError the
    # first time it actually stopped a durable push consumer).
    assert isinstance(handle, JetStreamPushConsumer)
    assert handle.raw_subscription == "sub-handle"
    assert handle.subject == subject
    assert handle.durable == "slack-delivery"
    assert handle.is_closed is False
    kwargs = js.subscribe.await_args.kwargs
    assert js.subscribe.await_args.args[0] == subject.path
    assert kwargs["durable"] == "slack-delivery"
    assert kwargs["manual_ack"] is True
    assert kwargs["stream"] == "3tears-channels-deliver"
    # the consumer config carries the bounded redelivery policy.
    assert kwargs["config"].max_deliver == 5
    assert kwargs["config"].durable_name == "slack-delivery"
    # the cb is WRAPPED (not the raw cb) so the factory owns redelivery.
    assert kwargs["cb"] is not cb


@pytest.mark.asyncio
async def test_jetstream_push_consumer_stop_unsubscribes_raw_subscription() -> None:
    """stop() drops the underlying nats-py subscription directly -- the fix's whole point.

    regression test for the bug this shard fixes: jetstream_subscribe_durable()
    used to return the raw nats-py subscription object directly, which callers
    following subscribe()'s documented pattern passed to
    NatsClient.unsubscribe() -- raising AttributeError, since that method
    expects a Subscription (.is_closed / .mark_closed()), not the raw
    object. JetStreamPushConsumer.stop() is the correct, documented
    teardown path instead.
    """
    client, js = _client_with_js()
    raw_sub = AsyncMock()
    js.subscribe = AsyncMock(return_value=raw_sub)

    handle = await client.jetstream_subscribe_durable(
        subject=Subjects.channels_deliver("slack"),
        durable="slack-delivery",
        cb=AsyncMock(),
        max_deliver=5,
    )

    await handle.stop()

    raw_sub.unsubscribe.assert_awaited_once()
    assert handle.is_closed is True


@pytest.mark.asyncio
async def test_jetstream_push_consumer_stop_is_idempotent() -> None:
    """a second stop() call is a no-op, matching Subscription.unsubscribe()'s own contract."""
    client, js = _client_with_js()
    raw_sub = AsyncMock()
    js.subscribe = AsyncMock(return_value=raw_sub)

    handle = await client.jetstream_subscribe_durable(
        subject=Subjects.channels_deliver("slack"),
        durable="slack-delivery",
        cb=AsyncMock(),
        max_deliver=5,
    )

    await handle.stop()
    await handle.stop()

    raw_sub.unsubscribe.assert_awaited_once()


@pytest.mark.asyncio
async def test_jetstream_push_consumer_stop_swallows_raw_unsubscribe_failure() -> None:
    """a raw nats-py unsubscribe failure is logged, not raised -- best-effort cleanup."""
    client, js = _client_with_js()
    raw_sub = AsyncMock()
    raw_sub.unsubscribe = AsyncMock(side_effect=RuntimeError("connection already closed"))
    js.subscribe = AsyncMock(return_value=raw_sub)

    handle = await client.jetstream_subscribe_durable(
        subject=Subjects.channels_deliver("slack"),
        durable="slack-delivery",
        cb=AsyncMock(),
        max_deliver=5,
    )

    await handle.stop()  # must not raise

    assert handle.is_closed is True


@pytest.mark.asyncio
async def test_durable_requires_positive_max_deliver() -> None:
    """max_deliver < 1 is rejected: a durable consumer cannot redeliver forever."""
    client, _js = _client_with_js()
    with pytest.raises(ValueError, match="max_deliver"):
        await client.jetstream_subscribe_durable(
            subject=Subjects.channels_deliver("slack"),
            durable="d",
            cb=AsyncMock(),
            max_deliver=0,
        )


@pytest.mark.asyncio
async def test_durable_cb_success_defers_ack_to_handler() -> None:
    """on success the wrapper just runs the handler (which owns the ack)."""
    client, js = _client_with_js()
    cb = AsyncMock()
    await client.jetstream_subscribe_durable(
        subject=Subjects.channels_deliver("slack"),
        durable="d",
        cb=cb,
        max_deliver=5,
    )
    wrapped = js.subscribe.await_args.kwargs["cb"]
    msg = _fake_js_msg()
    await wrapped(msg)
    cb.assert_awaited_once_with(msg)
    msg.nak.assert_not_awaited()
    msg.ack.assert_not_awaited()  # the handler acks, not the wrapper


@pytest.mark.asyncio
async def test_durable_cb_naks_with_backoff_before_budget() -> None:
    """a retryable raise on an early attempt naks with a backoff delay."""
    client, js = _client_with_js()
    cb = AsyncMock(side_effect=RuntimeError("slack 429"))
    await client.jetstream_subscribe_durable(
        subject=Subjects.channels_deliver("slack"),
        durable="d",
        cb=cb,
        max_deliver=5,
        dead_letter_subject=Subjects.channels_deliver("deadletter"),
    )
    wrapped = js.subscribe.await_args.kwargs["cb"]
    msg = _fake_js_msg(num_delivered=1)
    await wrapped(msg)
    msg.nak.assert_awaited_once()
    assert msg.nak.await_args.kwargs.get("delay", 0) > 0
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()  # not yet at the budget -> no dead-letter


@pytest.mark.asyncio
async def test_durable_cb_dead_letters_at_budget() -> None:
    """a retryable raise on the LAST attempt parks the payload + acks (one alert)."""
    client, js = _client_with_js()
    cb = AsyncMock(side_effect=RuntimeError("channel deleted"))
    dlq = Subjects.channels_deliver("deadletter")
    await client.jetstream_subscribe_durable(
        subject=Subjects.channels_deliver("slack"),
        durable="d",
        cb=cb,
        max_deliver=5,
        dead_letter_subject=dlq,
    )
    wrapped = js.subscribe.await_args.kwargs["cb"]
    msg = _fake_js_msg(data=b"poison", num_delivered=5)
    await wrapped(msg)
    # parked on the dead-letter subject, then acked so it leaves the live consumer.
    js.publish.assert_awaited_once_with(dlq.path, b"poison", timeout=DEFAULT_JETSTREAM_PUBLISH_TIMEOUT.total_seconds())
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()


# ---------------------------------------------------------------------------
# JetStream SHARED PULL consumer (horizontally-scalable delivery worker)
# ---------------------------------------------------------------------------


def _pull_js(*, psub: Any) -> tuple[NatsClient, Any]:
    """build a client whose JetStream context returns a mock with pull_subscribe."""
    client, js = _client_with_js()
    js.pull_subscribe = AsyncMock(return_value=psub)
    return client, js


@pytest.mark.asyncio
async def test_pull_subscribe_binds_shared_durable_filtered_manual_ack() -> None:
    """the pull consumer binds the shared durable with a filter subject + bounded max_deliver."""
    psub = MagicMock()
    client, js = _pull_js(psub=psub)
    subject = Subjects.channels_deliver("slack")

    consumer = await client.jetstream_pull_subscribe(
        subject=subject,
        durable="channel-delivery-slack",
        cb=AsyncMock(),
        max_deliver=5,
        dead_letter_subject=Subjects.channels_deliver("deadletter"),
        stream="3tears-channels-deliver",
    )

    kwargs = js.pull_subscribe.await_args.kwargs
    assert js.pull_subscribe.await_args.args[0] == subject.path
    assert kwargs["durable"] == "channel-delivery-slack"
    assert kwargs["stream"] == "3tears-channels-deliver"
    config = kwargs["config"]
    assert config.durable_name == "channel-delivery-slack"
    assert config.max_deliver == 5
    # FILTER on the exact subject so the sibling deadletter subject on the same
    # stream is not re-drained by this consumer.
    assert config.filter_subject == subject.path
    from threetears.nats import JetStreamPullConsumer

    assert isinstance(consumer, JetStreamPullConsumer)


@pytest.mark.asyncio
async def test_pull_subscribe_requires_positive_max_deliver() -> None:
    """max_deliver < 1 is rejected: a durable consumer cannot redeliver forever."""
    psub = MagicMock()
    client, _js = _pull_js(psub=psub)
    with pytest.raises(ValueError, match="max_deliver"):
        await client.jetstream_pull_subscribe(
            subject=Subjects.channels_deliver("slack"),
            durable="d",
            cb=AsyncMock(),
            max_deliver=0,
        )


@pytest.mark.asyncio
async def test_pull_fetch_dispatches_each_message_success() -> None:
    """fetch_and_process runs the handler for every fetched message (handler acks)."""
    m1 = _fake_js_msg(data=b"a")
    m2 = _fake_js_msg(data=b"b")
    psub = MagicMock()
    psub.fetch = AsyncMock(return_value=[m1, m2])
    client, _js = _pull_js(psub=psub)
    cb = AsyncMock()

    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.channels_deliver("slack"),
        durable="d",
        cb=cb,
        max_deliver=5,
    )
    processed = await consumer.fetch_and_process()

    assert processed == 2
    assert cb.await_count == 2
    # the wrapper does not ack on success -- the handler owns the ack.
    m1.ack.assert_not_awaited()


def _nats_timeout() -> BaseException:
    from nats.errors import TimeoutError as NatsTimeoutError

    return NatsTimeoutError()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timeout",
    [_nats_timeout, asyncio.TimeoutError],
    ids=["nats-timeout", "bare-asyncio-timeout"],
)
async def test_pull_fetch_timeout_is_idle_zero(timeout: Callable[[], BaseException]) -> None:
    """a fetch that times out with no message is the idle case: returns 0, not an error.

    nats-py's fetch raises a bare asyncio.TimeoutError when its deadline runs out between the
    no-wait probe and the lingering request, so both shapes must read as idle.
    """
    psub = MagicMock()
    psub.fetch = AsyncMock(side_effect=timeout())
    client, _js = _pull_js(psub=psub)

    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.channels_deliver("slack"),
        durable="d",
        cb=AsyncMock(),
        max_deliver=5,
    )
    processed = await consumer.fetch_and_process()

    assert processed == 0


@pytest.mark.asyncio
async def test_pull_handler_raise_naks_with_backoff_before_budget() -> None:
    """a handler raise on an early attempt naks-with-backoff (shared policy), never propagates."""
    msg = _fake_js_msg(num_delivered=1)
    psub = MagicMock()
    psub.fetch = AsyncMock(return_value=[msg])
    client, js = _pull_js(psub=psub)
    cb = AsyncMock(side_effect=RuntimeError("discord 500"))

    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.channels_deliver("discord"),
        durable="d",
        cb=cb,
        max_deliver=5,
        dead_letter_subject=Subjects.channels_deliver("deadletter"),
    )
    await consumer.fetch_and_process()

    msg.nak.assert_awaited_once()
    assert msg.nak.await_args.kwargs.get("delay", 0) > 0
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_pull_handler_raise_dead_letters_at_budget() -> None:
    """a handler raise on the LAST attempt parks the payload + acks (shared policy)."""
    msg = _fake_js_msg(data=b"poison", num_delivered=5)
    psub = MagicMock()
    psub.fetch = AsyncMock(return_value=[msg])
    client, js = _pull_js(psub=psub)
    dlq = Subjects.channels_deliver("deadletter")

    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.channels_deliver("discord"),
        durable="d",
        cb=AsyncMock(side_effect=RuntimeError("channel gone")),
        max_deliver=5,
        dead_letter_subject=dlq,
    )
    await consumer.fetch_and_process()

    js.publish.assert_awaited_once_with(dlq.path, b"poison", timeout=DEFAULT_JETSTREAM_PUBLISH_TIMEOUT.total_seconds())
    msg.ack.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer_kind", ["push", "pull"])
async def test_a_dead_letter_carries_the_subject_the_message_arrived_on(consumer_kind: str) -> None:
    """the dead letter keeps the original subject in a header, not only the bytes.

    A consumer that binds what an envelope claims to the subject it arrived on (the hub's audit
    collector) cannot re-check a replayed dead letter against a subject it no longer has. The
    header is written by this wrapper from the message the broker delivered, so it names the
    subject the broker authorised, not one the payload asserts.
    """
    from threetears.nats import DEAD_LETTER_ORIGINAL_SUBJECT_HEADER

    msg = _fake_js_msg(data=b"poison", num_delivered=5)
    msg.subject = "3tears.audit.tool_pod.0192a0b4-0000-7000-8000-000000000001.collector.promoted"
    dlq = Subjects.audit_deadletter()
    cb = AsyncMock(side_effect=RuntimeError("row refused"))
    if consumer_kind == "push":
        client, js = _client_with_js()
        await client.jetstream_subscribe_durable(
            subject=Subjects.audit_wildcard(), durable="d", cb=cb, max_deliver=5, dead_letter_subject=dlq
        )
        await js.subscribe.await_args.kwargs["cb"](msg)
    else:
        psub = MagicMock()
        psub.fetch = AsyncMock(return_value=[msg])
        client, js = _pull_js(psub=psub)
        consumer = await client.jetstream_pull_subscribe(
            subject=Subjects.audit_wildcard(), durable="d", cb=cb, max_deliver=5, dead_letter_subject=dlq
        )
        await consumer.fetch_and_process()

    js.publish.assert_awaited_once_with(
        dlq.path,
        b"poison",
        timeout=DEFAULT_JETSTREAM_PUBLISH_TIMEOUT.total_seconds(),
        headers={DEAD_LETTER_ORIGINAL_SUBJECT_HEADER: msg.subject},
    )
    msg.ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_jetstream_publish_passes_headers_through() -> None:
    """headers reach the JetStream publish as given; none are sent when none are given."""
    client, js = _client_with_js()
    subject = Subjects.audit_deadletter()
    await client.jetstream_publish(subject=subject, payload=b"x", headers={"A-Header": "v"})
    await client.jetstream_publish(subject=subject, payload=b"y")
    first, second = js.publish.await_args_list
    assert first.kwargs["headers"] == {"A-Header": "v"}
    assert "headers" not in second.kwargs


@pytest.mark.asyncio
async def test_pull_stop_unsubscribes_and_halts_run() -> None:
    """stop() unsubscribes the pull consumer and ends the run loop."""
    psub = MagicMock()
    psub.fetch = AsyncMock(return_value=[])
    psub.unsubscribe = AsyncMock()
    client, _js = _pull_js(psub=psub)

    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.channels_deliver("slack"),
        durable="d",
        cb=AsyncMock(),
        max_deliver=5,
    )
    await consumer.stop()
    await consumer.run()  # already stopped -> returns immediately

    psub.unsubscribe.assert_awaited_once()


@asynccontextmanager
async def _stopping_pull_consumer(
    *,
    leftovers: list[bytes],
    cb: AsyncMock,
    redeliver: AsyncMock,
    unsubscribe: AsyncMock,
    connection: _FakeNatsPyClient | None = None,
) -> AsyncIterator[tuple[Any, _FakeNatsPyClient, int]]:
    """a pull consumer whose fetch inbox holds ``leftovers``, as the server left them at stop.

    the inbox is a real nats-py subscription on a real connection, and the leftovers reach it the
    way they do in production: a server delivers them and nats-py's read loop queues them. the
    pull subscription carrying it is nats-py's own, built through its constructor, so the stop's
    release reads exactly what it reads in production.

    :return: the consumer, the connection it is bound to, and the inbox's sid on the wire
    :rtype: AsyncIterator[tuple[Any, _FakeNatsPyClient, int]]
    """
    from nats.aio.client import Client as NatsPyClient
    from nats.js.client import JetStreamContext

    from threetears.nats import JetStreamPullConsumer

    fake = connection if connection is not None else _FakeNatsPyClient()
    async with wire_server() as server:
        delivering = NatsPyClient()
        await delivering.connect(server.url, allow_reconnect=False)
        try:
            inbox = await delivering.subscribe("_INBOX.pull")
            await delivering.flush()
            for data in leftovers:
                await server.deliver("_INBOX.pull", data)
            async with asyncio.timeout(2.0):
                while inbox.pending_msgs < len(leftovers):
                    await asyncio.sleep(0.01)
            psub = JetStreamContext.PullSubscription(JetStreamContext(delivering), inbox, "stream", "d", b"_INBOX.pull")
            psub.unsubscribe = unsubscribe  # type: ignore[method-assign]
            consumer = JetStreamPullConsumer(
                psub=psub,
                cb=cb,
                redeliver=redeliver,
                durable="d",
                subject=Subjects.channels_deliver("slack"),
                batch=1,
                fetch_timeout_seconds=0.01,
                ack_wait_seconds=60.0,
                bound_to=fake,
                current_connection=lambda: fake,
                resubscribe=AsyncMock(),
            )
            yield consumer, fake, server.sid_for("_INBOX.pull")
        finally:
            await delivering.close()


@pytest.mark.asyncio
async def test_pull_stop_handles_every_leftover_when_one_redelivery_fails(caplog: pytest.LogCaptureFixture) -> None:
    """a redelivery that raises is logged; the later leftovers are still handled, and the inbox removed."""
    cb = AsyncMock(side_effect=RuntimeError("handler failed"))
    redeliver = AsyncMock(side_effect=[ConnectionError("nak on a failing transport"), None, None])
    unsubscribe = AsyncMock()
    async with _stopping_pull_consumer(
        leftovers=[b"a", b"b", b"c"], cb=cb, redeliver=redeliver, unsubscribe=unsubscribe
    ) as (consumer, fake, inbox_sid):
        with caplog.at_level(logging.WARNING, logger="threetears.nats.client"):
            await consumer.stop()

    assert [call.args[0].data for call in cb.await_args_list] == [b"a", b"b", b"c"]
    assert redeliver.await_count == 3
    unsubscribe.assert_awaited_once()
    assert f"UNSUB {inbox_sid}" in fake.wire, "the server was told to drop the inbox before the leftovers were taken"
    assert any("neither handled nor redelivered" in r.getMessage() and "d" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_pull_stop_does_not_raise_when_the_final_unsubscribe_fails(caplog: pytest.LogCaptureFixture) -> None:
    """a closed connection's unsubscribe raises; stop() logs it with the durable and returns."""
    from nats.errors import ConnectionClosedError

    unsubscribe = AsyncMock(side_effect=ConnectionClosedError())
    async with _stopping_pull_consumer(
        leftovers=[], cb=AsyncMock(), redeliver=AsyncMock(), unsubscribe=unsubscribe
    ) as (consumer, _fake, _sid):
        with caplog.at_level(logging.WARNING, logger="threetears.nats.client"):
            await consumer.stop()

    unsubscribe.assert_awaited_once()
    assert any("final unsubscribe failed" in r.getMessage() and "durable=d" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_pull_stop_on_a_closed_connection_takes_the_plain_fallback_without_raising() -> None:
    """the docstring's fallback: release refused by a closed connection, unsubscribe refused too; no raise."""
    from nats.errors import ConnectionClosedError

    closed = _FakeNatsPyClient()
    closed.is_closed = True
    cb = AsyncMock()
    unsubscribe = AsyncMock(side_effect=ConnectionClosedError())
    async with _stopping_pull_consumer(
        leftovers=[b"never-released"], cb=cb, redeliver=AsyncMock(), unsubscribe=unsubscribe, connection=closed
    ) as (consumer, _fake, _sid):
        await consumer.stop()

    unsubscribe.assert_awaited_once()
    cb.assert_not_awaited()


@pytest.mark.asyncio
async def test_pull_stop_is_idempotent() -> None:
    """a second stop() sends no second UNSUB and unsubscribes nothing again."""
    unsubscribe = AsyncMock()
    async with _stopping_pull_consumer(
        leftovers=[], cb=AsyncMock(), redeliver=AsyncMock(), unsubscribe=unsubscribe
    ) as (consumer, fake, _sid):
        await consumer.stop()
        wire_after_first = list(fake.wire)
        await consumer.stop()

    unsubscribe.assert_awaited_once()
    assert fake.wire == wire_after_first


@pytest.mark.asyncio
async def test_a_pull_handler_holds_its_message_while_it_runs() -> None:
    """a handler running longer than ack_wait keeps its message with in-progress acks, then stops.

    ack_wait is the durable's crash detector: a fetcher that dies mid-handle hands the message
    to another after it. Without a heartbeat it is also a ceiling on every handler, so a slow but
    live one is redelivered under it and runs twice -- which forces ack_wait long, and a long
    ack_wait is how long a crashed fetcher's message waits for anyone else.
    """
    msg = _fake_js_msg()
    msg.in_progress = AsyncMock()
    psub = MagicMock()
    psub.fetch = AsyncMock(return_value=[msg])
    client, _js = _pull_js(psub=psub)

    async def slow(_msg: Any) -> None:
        await asyncio.sleep(0.2)
        await _msg.ack()

    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.audit_wildcard(), durable="d", cb=slow, max_deliver=5, ack_wait_seconds=0.06
    )
    await consumer.fetch_and_process()
    held = msg.in_progress.await_count
    await asyncio.sleep(0.1)

    assert held >= 3, f"a 0.2s handler under a 0.06s ack_wait sent {held} in-progress acks"
    assert msg.in_progress.await_count == held, "in-progress acks continued after the handler finished"
    msg.ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failing_in_progress_ack_is_logged_and_the_handler_still_finishes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """an in-progress ack the transport refuses is logged with the durable; the handler is not disturbed."""
    msg = _fake_js_msg()
    msg.in_progress = AsyncMock(side_effect=ConnectionError("transport closed"))
    psub = MagicMock()
    psub.fetch = AsyncMock(return_value=[msg])
    client, _js = _pull_js(psub=psub)

    async def slow(_msg: Any) -> None:
        await asyncio.sleep(0.1)
        await _msg.ack()

    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.audit_wildcard(), durable="d", cb=slow, max_deliver=5, ack_wait_seconds=0.03
    )
    with caplog.at_level(logging.WARNING, logger="threetears.nats.client"):
        await consumer.fetch_and_process()

    msg.ack.assert_awaited_once()
    msg.in_progress.assert_awaited_once()
    assert any("in-progress ack failed" in r.getMessage() and "durable=d" in r.getMessage() for r in caplog.records)


def _live_durable(*, ack_wait: float, max_deliver: int) -> Any:
    """the consumer_info a server answers for a durable that already exists."""
    info = MagicMock()
    info.config = NatsConsumerConfig(
        name="d", durable_name="d", ack_wait=ack_wait, max_deliver=max_deliver, filter_subject="3tears.audit.>"
    )
    return info


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer_kind", ["push", "pull"])
async def test_an_existing_durable_takes_the_ack_wait_and_budget_the_code_now_asks_for(consumer_kind: str) -> None:
    """a durable created under an older config is updated on bind, never silently kept.

    nats-py's subscribe and pull_subscribe create a durable only when it is missing, and bind to an
    existing one as it is. A changed ack_wait or max_deliver then reached no deployed stream at
    all: the hub's audit durable kept a 60-second ack_wait after the code asked for 20.
    """
    client, js = _pull_js(psub=MagicMock())
    js.consumer_info = AsyncMock(return_value=_live_durable(ack_wait=60.0, max_deliver=5))
    kwargs: dict[str, Any] = {
        "subject": Subjects.audit_wildcard(),
        "durable": "d",
        "cb": AsyncMock(),
        "max_deliver": 4,
        "ack_wait_seconds": 20.0,
        "stream": "3tears-audit",
    }
    if consumer_kind == "push":
        await client.jetstream_subscribe_durable(**kwargs)
    else:
        await client.jetstream_pull_subscribe(**kwargs)

    js.add_consumer.assert_awaited_once()
    (stream,) = js.add_consumer.await_args.args
    sent = js.add_consumer.await_args.kwargs["config"]
    assert stream == "3tears-audit"
    assert (sent.durable_name, sent.ack_wait, sent.max_deliver) == ("d", 20.0, 4)
    assert sent.filter_subject == "3tears.audit.>", "the update keeps every field it was not asked to change"


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer_kind", ["push", "pull"])
async def test_a_durable_already_as_asked_is_left_alone(consumer_kind: str) -> None:
    """no update is sent when the live durable already carries the config asked for."""
    client, js = _pull_js(psub=MagicMock())
    js.consumer_info = AsyncMock(return_value=_live_durable(ack_wait=20.0, max_deliver=4))
    kwargs: dict[str, Any] = {
        "subject": Subjects.audit_wildcard(),
        "durable": "d",
        "cb": AsyncMock(),
        "max_deliver": 4,
        "ack_wait_seconds": 20.0,
        "stream": "3tears-audit",
    }
    if consumer_kind == "push":
        await client.jetstream_subscribe_durable(**kwargs)
    else:
        await client.jetstream_pull_subscribe(**kwargs)

    js.add_consumer.assert_not_awaited()


@pytest.mark.asyncio
async def test_pull_run_survives_transport_error_and_retries() -> None:
    """REGRESSION: a non-timeout transport error from fetch must NOT kill run(); it retries.

    run() had no guard, so a ConnectionClosedError from fetch (or from nak/ack/publish inside
    redelivery) during a NATS reconnect escaped and silently killed the unsupervised consumer task --
    channel delivery then stopped until the pod restarted. run() must catch, pace, and retry instead.
    """
    from nats.errors import ConnectionClosedError

    calls = {"n": 0}
    stopping: list[asyncio.Task[None]] = []
    psub = MagicMock()
    psub.unsubscribe = AsyncMock()

    async def _fetch(_batch: int, timeout: float) -> list[Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionClosedError()  # the reconnect-window transport error
        if not stopping:
            # second cycle: a shutdown stops the consumer while this fetch is in flight, which is
            # how the loop ends in production
            stopping.append(asyncio.create_task(consumer.stop()))
        await asyncio.sleep(0)
        return []

    psub.fetch = _fetch
    client, _js = _pull_js(psub=psub)

    consumer = await client.jetstream_pull_subscribe(
        subject=Subjects.channels_deliver("slack"),
        durable="d",
        cb=AsyncMock(),
        max_deliver=5,
        error_backoff_seconds=0.0,  # the production 1s pace, shortened so the test is fast
    )

    # run() must return normally (not propagate the transport error) after retrying past it.
    await asyncio.wait_for(consumer.run(), timeout=5.0)
    await stopping[0]
    assert calls["n"] >= 2  # it retried after the transport error rather than dying


# ---------------------------------------------------------------------------
# reconnect callback fan-out (consumer-registered post-reconnect hooks)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_add_reconnect_callback_runs_on_reconnect() -> None:
    """a callback registered via ``add_reconnect_callback`` fires when nats-py reconnects.

    nats-py exposes a single ``reconnected_cb`` slot; the wrapper installs a dispatcher there at
    connect time and fans each reconnect out to consumer-registered callbacks. this is the seam the
    agent SDK uses to re-handshake (re-mint its short-lived identity token + re-establish the Hub
    session) after an outage, so tool calls resume immediately instead of failing until the next
    scheduled refresh.
    """

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    client = await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        verify_jetstream=False,
    )

    hook = AsyncMock()
    client.add_reconnect_callback(hook)

    # the dispatcher nats-py would invoke on reconnect is whatever reached the connect options.
    dispatcher = captured["options"]["reconnected_cb"]
    await dispatcher()

    hook.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_reconnect_dispatcher_isolates_failing_callback() -> None:
    """a callback that raises is logged but does not abort the others or the reconnect path."""

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    client = await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        verify_jetstream=False,
    )

    boom = AsyncMock(side_effect=RuntimeError("hook blew up"))
    after = AsyncMock()
    client.add_reconnect_callback(boom)
    client.add_reconnect_callback(after)

    dispatcher = captured["options"]["reconnected_cb"]
    # must not raise even though the first hook does.
    await dispatcher()

    boom.assert_awaited_once_with()
    after.assert_awaited_once_with()


async def _connect_capturing_error_callback() -> tuple[NatsClient, Callable[[Exception], Awaitable[None]]]:
    """a client connected over a stand-in connection, and the ``error_cb`` nats-py would call on it.

    The error callback is the front door both the wedged-auth health signal and the rate-limited
    error log sit behind: nats-py hands it every error the connection raises. Each call builds a new
    client, so each test starts with its own rate-limit window and its own violation count.

    :return: the connected client and the ``error_cb`` that reached its connect options
    :rtype: tuple[NatsClient, Callable[[Exception], Awaitable[None]]]
    """
    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    client = await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        verify_jetstream=False,
    )
    error_cb: Callable[[Exception], Awaitable[None]] = captured["options"]["error_cb"]
    return client, error_cb


async def _trips_health(*errors: Exception) -> bool:
    """whether a fresh client reports unhealthy after its connection raises each of ``errors`` in turn.

    :param errors: the errors nats-py hands ``error_cb``, in order
    :ptype errors: Exception
    :return: ``True`` when the client is no longer healthy afterwards
    :rtype: bool
    """
    client, error_cb = await _connect_capturing_error_callback()
    for error in errors:
        await error_cb(error)
    return not client.is_healthy


@pytest.mark.asyncio
async def test_a_server_authorization_rejection_trips_the_wedged_auth_signal() -> None:
    """the wedged-auth signal is matched on the server's -ERR text, robust across nats-py versions."""
    assert await _trips_health(*[Exception("nats: 'Authorization Violation'")] * 3)
    assert await _trips_health(*[Exception("AUTHORIZATION VIOLATION")] * 3)
    assert not await _trips_health(*[OSError("connection reset by peer")] * 3)


@pytest.mark.asyncio
async def test_a_typed_authorization_error_trips_the_wedged_auth_signal() -> None:
    """nats-py's typed AuthorizationError (str: 'nats: authorization failed') must also trip the signal.

    Its message shares no substring with 'authorization violation', so the reconnect-loop -ERR match
    alone would miss it — detecting it by type (and its own text) keeps the wedge signal alive if a
    future nats-py routes the typed error to error_cb instead of the generic -ERR string."""
    from nats.errors import AuthorizationError

    assert await _trips_health(*[AuthorizationError()] * 3)
    assert await _trips_health(*[Exception("nats: authorization failed")] * 3)


@pytest.mark.asyncio
async def test_is_healthy_trips_on_persistent_auth_violation() -> None:
    """a persistent Authorization-Violation reconnect loop flips is_healthy False (so a /healthz keyed
    on it trips and k8s restarts the pod); a successful reconnect clears it; a network drop never does."""

    captured: dict[str, Any] = {}

    async def _fake_establish(servers: list[str], options: dict[str, Any], nats_url: str) -> Any:
        captured["options"] = options
        return MagicMock()

    client = await NatsClient.connect(
        establish_connection=_fake_establish,
        nats_url="nats://localhost:4222",
        nats_subject_namespace="3tears",
        client_name="agent-x",
        verify_jetstream=False,
    )
    error_cb = captured["options"]["error_cb"]
    reconnected_cb = captured["options"]["reconnected_cb"]

    assert client.is_healthy  # a fresh connection is healthy

    # a network drop (non-auth error) never trips health, no matter how many land.
    for _ in range(5):
        await error_cb(OSError("connection reset"))
    assert client.is_healthy

    auth_violation = Exception("nats: 'Authorization Violation'")
    # below the threshold (3): still healthy.
    await error_cb(auth_violation)
    await error_cb(auth_violation)
    assert client.is_healthy

    # crossing the threshold: unhealthy -- the connection is stuck being auth-rejected.
    await error_cb(auth_violation)
    assert not client.is_healthy

    # a successful reconnect clears the wedged-auth signal.
    await reconnected_cb()
    assert client.is_healthy


# "nobody is subscribed" and "somebody is, but did not answer" are different
# operational facts: the first points at a service that never started or is on
# another subject/namespace, the second at one that is present and wedged. Both
# used to arrive as a bare RequestError carrying only a message string, so a
# caller wanting to tell them apart had to match on that text.
#
# The caller that forced this: an agent registering with the agent router at boot.
# On a cold rollout the router may not have subscribed yet -- an ordinary race
# worth waiting out -- whereas a transport failure is not. Both subclasses still
# ARE RequestError, so every existing `except RequestError` is unaffected.


@pytest.mark.asyncio
async def test_no_responders_raises_the_no_responders_subclass() -> None:
    from nats.errors import NoRespondersError as NatsNoResponders

    class _NoRespondersClient(_FakeNatsPyClient):
        async def request(
            self, subject: str, payload: bytes, timeout: float, headers: dict[str, str] | None = None
        ) -> _FakeMsg:
            raise NatsNoResponders()

    client = NatsClient(raw=_NoRespondersClient(), namespace="3tears", client_name="t")  # type: ignore[arg-type]
    with pytest.raises(NoRespondersError) as exc_info:
        await client.request_raw(
            subject=Subjects.tools_call(),
            payload=b"x",
            timeout=timedelta(seconds=1),
        )
    assert "no responders" in str(exc_info.value)


@pytest.mark.asyncio
async def test_timeout_raises_the_timeout_subclass() -> None:
    from nats.errors import TimeoutError as NatsTimeout

    class _TimeoutClient(_FakeNatsPyClient):
        async def request(
            self, subject: str, payload: bytes, timeout: float, headers: dict[str, str] | None = None
        ) -> _FakeMsg:
            raise NatsTimeout()

    client = NatsClient(raw=_TimeoutClient(), namespace="3tears", client_name="t")  # type: ignore[arg-type]
    with pytest.raises(RequestTimeoutError):
        await client.request_raw(
            subject=Subjects.tools_call(),
            payload=b"x",
            timeout=timedelta(seconds=1),
        )


@pytest.mark.asyncio
async def test_a_request_whose_publish_never_returns_times_out_within_its_deadline() -> None:
    """nats-py bounds only the wait for the reply, after its publish: a publish that never returns (a flush past the
    pending buffer's size with no flush timeout, a renewal's publish gate) held the request for ever, with nothing in
    the log. The request's deadline covers the whole of it."""

    class _StuckPublishClient(_FakeNatsPyClient):
        async def request(
            self, subject: str, payload: bytes, timeout: float, headers: dict[str, str] | None = None
        ) -> _FakeMsg:
            await asyncio.Event().wait()  # the publish half, which nats-py does not bound
            raise AssertionError("unreachable")

    client = NatsClient(raw=_StuckPublishClient(), namespace="3tears", client_name="t")  # type: ignore[arg-type]
    started = time.monotonic()
    with pytest.raises(RequestTimeoutError):
        await client.request_raw(subject=Subjects.tools_call(), payload=b"x", timeout=timedelta(seconds=0.2))
    assert time.monotonic() - started < 2.0, "the deadline did not bound the request"


@pytest.mark.asyncio
async def test_the_two_conditions_are_distinguishable_from_each_other() -> None:
    """The whole point: catching one must not catch the other."""
    from nats.errors import NoRespondersError as NatsNoResponders

    class _NoRespondersClient(_FakeNatsPyClient):
        async def request(
            self, subject: str, payload: bytes, timeout: float, headers: dict[str, str] | None = None
        ) -> _FakeMsg:
            raise NatsNoResponders()

    client = NatsClient(raw=_NoRespondersClient(), namespace="3tears", client_name="t")  # type: ignore[arg-type]
    with pytest.raises(NoRespondersError):
        await client.request_raw(subject=Subjects.tools_call(), payload=b"x", timeout=timedelta(seconds=1))
    # and it is NOT a timeout
    try:
        await client.request_raw(subject=Subjects.tools_call(), payload=b"x", timeout=timedelta(seconds=1))
    except RequestTimeoutError:  # pragma: no cover - would be the regression
        pytest.fail("no-responders must not surface as RequestTimeoutError")
    except NoRespondersError:
        pass


@pytest.mark.asyncio
async def test_both_subclasses_remain_catchable_as_request_error() -> None:
    """Existing `except RequestError` call sites must be unaffected -- this is a
    refinement of the hierarchy, not a breaking rename."""
    from nats.errors import NoRespondersError as NatsNoResponders

    class _NoRespondersClient(_FakeNatsPyClient):
        async def request(
            self, subject: str, payload: bytes, timeout: float, headers: dict[str, str] | None = None
        ) -> _FakeMsg:
            raise NatsNoResponders()

    client = NatsClient(raw=_NoRespondersClient(), namespace="3tears", client_name="t")  # type: ignore[arg-type]
    with pytest.raises(RequestError):
        await client.request_raw(subject=Subjects.tools_call(), payload=b"x", timeout=timedelta(seconds=1))
    assert issubclass(NoRespondersError, RequestError)
    assert issubclass(RequestTimeoutError, RequestError)


@pytest.mark.asyncio
async def test_the_typed_request_path_also_raises_the_subclasses() -> None:
    """`request(subject=, message=, response_type=)` goes through request_raw, so
    it must carry the same distinction -- that is the path agent registration uses."""
    from nats.errors import NoRespondersError as NatsNoResponders

    class _NoRespondersClient(_FakeNatsPyClient):
        async def request(
            self, subject: str, payload: bytes, timeout: float, headers: dict[str, str] | None = None
        ) -> _FakeMsg:
            raise NatsNoResponders()

    client = NatsClient(raw=_NoRespondersClient(), namespace="3tears", client_name="t")  # type: ignore[arg-type]
    with pytest.raises(NoRespondersError):
        await client.request(
            subject=Subjects.tools_call(),
            message=_Hello(greeting="x", count=1),
            response_type=_Reply,
        )


# ---------------------------------------------------------------------------
# permissions violations (the silent capability loss)
# ---------------------------------------------------------------------------
#
# A NATS permissions violation is the one error on this callback that the server
# does NOT close the connection for (nats-py's ``_process_err`` returns before
# ``_close``), and that no caller ever sees: a refused SUBSCRIBE leaves a live
# client-side subscription that receives nothing forever and raises nothing. Logged
# as one more "NATS error: ..." it states neither which capability died nor that
# anything died at all. These tests pin the three things the line must carry --
# the operation, the subject, and the consequence -- and that per-subject
# rate-limiting never suppresses a SECOND dead subject behind the first.


#: the wrapper's own logger. caplog is scoped to it BY NAME, and its records are filtered by name:
#: ``threetears.observe`` sets an explicit level on the ``threetears`` logger, so a bare
#: ``caplog.at_level(DEBUG)`` (which raises the ROOT level) leaves that level in force and the
#: rate-limited debug line is never captured -- a whole-suite-only failure that passes in isolation.
_CLIENT_LOGGER = "threetears.nats.client"


def _client_records(caplog: pytest.LogCaptureFixture, level: int) -> list[logging.LogRecord]:
    """the records THIS module emitted at exactly ``level`` (never another package's)."""
    return [rec for rec in caplog.records if rec.name == _CLIENT_LOGGER and rec.levelno == level]


def _permission_error(text: str) -> Exception:
    """the exception shape nats-py hands ``error_cb`` for a server ``-ERR`` permissions violation.

    nats-py lowercases the whole server error text in its protocol parser before dispatching
    (``nats/protocol/parser.py`` -> ``Client._process_err``), then wraps it as a plain
    ``nats.errors.Error`` prefixed with ``nats: ``. Both are reproduced here so the matcher is
    exercised against the real bytes rather than an idealized string.
    """
    from nats.errors import Error as NatsError

    return NatsError(f"nats: {text}".lower())


@pytest.mark.asyncio
async def test_subscribe_permissions_violation_names_subject_operation_and_consequence(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a refused SUBSCRIBE must log the subject, that it was a subscribe, and that it now receives nothing."""

    _client, on_error = await _connect_capturing_error_callback()
    exc = _permission_error('Permissions Violation for Subscription to "3tears.forward.deadbeef.*"')

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(exc)

    records = _client_records(caplog, logging.ERROR)
    assert len(records) == 1
    line = records[0].getMessage()
    assert "3tears.forward.deadbeef.*" in line, "the violated subject must be named"
    assert "subscribe of subject" in line.lower(), "the line must say the refused operation was a subscribe"
    assert "permissions violation" in line.lower()
    # the consequence, not just the fact: a dead subscription is silent forever.
    assert "receive nothing" in line.lower()


@pytest.mark.asyncio
async def test_publish_permissions_violation_names_subject_operation_and_consequence(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a refused PUBLISH must log the subject, that it was a publish, and that the message was dropped."""

    _client, on_error = await _connect_capturing_error_callback()
    exc = _permission_error('Permissions Violation for Publish to "3tears.tools.result.pod-7.abc"')

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(exc)

    records = _client_records(caplog, logging.ERROR)
    assert len(records) == 1
    line = records[0].getMessage()
    assert "3tears.tools.result.pod-7.abc" in line
    assert "publish of subject" in line.lower()
    assert "dropped" in line.lower()
    assert "subscribe of subject" not in line.lower(), "a publish violation must not read as a subscribe"


@pytest.mark.asyncio
async def test_permissions_violations_on_distinct_subjects_are_never_collapsed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """two subjects dying inside the rate-limit window are two capabilities lost, so two lines.

    The rate limiter exists to stop one repeating error flooding the log. A permissions violation
    is not that: each distinct subject is a DIFFERENT capability going dead, and suppressing the
    second behind the first hides the very thing the log is for.
    """

    _client, on_error = await _connect_capturing_error_callback()
    first = _permission_error('Permissions Violation for Subscription to "3tears.forward.aaaa.*"')
    second = _permission_error('Permissions Violation for Subscription to "3tears.pipe.bbbb.pod-1.*.up"')

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(first)
        await on_error(second)
        await on_error(first)  # the SAME subject repeating is still suppressed

    lines = [rec.getMessage() for rec in _client_records(caplog, logging.ERROR)]
    assert len(lines) == 2, f"expected one line per distinct subject, got {lines}"
    assert any("3tears.forward.aaaa.*" in line for line in lines)
    assert any("3tears.pipe.bbbb.pod-1.*.up" in line for line in lines)


@pytest.mark.asyncio
async def test_permissions_violation_of_an_unrecognised_shape_still_says_permissions_violation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a server wording this parser cannot decompose must still be reported as a permissions loss.

    The subject/operation are extracted by matching the server's text; a future NATS release that
    rewords it must degrade to "something was refused, here is the raw error", never back to an
    anonymous "NATS error".
    """

    _client, on_error = await _connect_capturing_error_callback()
    exc = _permission_error("Permissions Violation on this connection")

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(exc)

    records = _client_records(caplog, logging.ERROR)
    assert len(records) == 1
    line = records[0].getMessage()
    assert "permissions violation" in line.lower()
    assert "permissions violation on this connection" in line.lower(), "the raw error must be preserved"


@pytest.mark.asyncio
async def test_non_permissions_errors_keep_their_existing_shape_and_rate_limiting(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """every other non-transient error keeps its shape: same "NATS error: %s" line, same collapse of duplicates.

    Reconnect and degrade paths depend on this callback logging and CONTINUING; nothing here may
    start raising or change what an ordinary server error looks like. The error used is one the
    server CLOSES the connection for (nats-py's ``_process_err``), so it is a real failure, not a
    connection loss the client is already recovering from.
    """

    _client, on_error = await _connect_capturing_error_callback()

    with caplog.at_level(logging.DEBUG, logger=_CLIENT_LOGGER):
        await on_error(_server_error("maximum payload violation"))
        await on_error(_server_error("maximum payload violation"))

    errors = [rec.getMessage() for rec in _client_records(caplog, logging.ERROR)]
    debugs = [rec.getMessage() for rec in _client_records(caplog, logging.DEBUG)]
    assert errors == ["NATS error: nats: maximum payload violation"]
    assert any("rate-limited duplicate" in line for line in debugs)


def _server_error(text: str) -> Exception:
    """the exception nats-py hands ``error_cb`` for a server ``-ERR`` it closes the connection over.

    :param text: the server's error text, without the ``nats: `` prefix nats-py adds
    :ptype text: str
    :return: the error as nats-py raises it
    :rtype: Exception
    """
    from nats.errors import Error as NatsError

    return NatsError(f"nats: {text}")


# ---------------------------------------------------------------------------
# connection loss the client is reconnecting from
# ---------------------------------------------------------------------------
#
# Every NatsClient connection reconnects forever (RUNTIME_MAX_RECONNECT_ATTEMPTS = -1), so a
# broker restart -- the read loop's "unexpected EOF", then each refused attempt's "Connect call
# failed" until the broker is back -- is an outage the client is already recovering from. nats-py
# reports each one through error_cb BEFORE it starts reconnecting, and logging them at ERROR made
# every service in a stack page on a routine broker restart that healed itself seconds later.


@pytest.mark.asyncio
async def test_a_broker_closing_the_connection_is_a_warning_naming_the_reconnect(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """the read loop's EOF when the broker restarts is logged at WARNING, with its detail, never ERROR."""
    from nats.errors import UnexpectedEOF

    _client, on_error = await _connect_capturing_error_callback()

    with caplog.at_level(logging.DEBUG, logger=_CLIENT_LOGGER):
        await on_error(UnexpectedEOF())

    assert _client_records(caplog, logging.ERROR) == []
    warnings = _client_records(caplog, logging.WARNING)
    assert len(warnings) == 1
    line = warnings[0].getMessage()
    assert "unexpected eof" in line.lower(), "the error's own detail must survive"
    assert "reconnect" in line.lower(), "the line must say the client is reconnecting"


@pytest.mark.asyncio
async def test_a_refused_reconnect_attempt_is_a_warning_naming_the_refusal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """each attempt the broker is not yet back for is part of the same recovery, so WARNING too."""

    _client, on_error = await _connect_capturing_error_callback()
    refused = ConnectionRefusedError(61, "Connect call failed ('127.0.0.1', 4222)")

    with caplog.at_level(logging.DEBUG, logger=_CLIENT_LOGGER):
        await on_error(refused)

    assert _client_records(caplog, logging.ERROR) == []
    line = _client_records(caplog, logging.WARNING)[0].getMessage()
    assert "Connect call failed ('127.0.0.1', 4222)" in line
    assert "ConnectionRefusedError" in line, "the error's type must be named; some carry no text at all"


@pytest.mark.asyncio
async def test_a_reconnect_attempt_timing_out_is_a_warning_naming_the_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a connect attempt timing out carries no text, so the line must name its type to say anything."""

    _client, on_error = await _connect_capturing_error_callback()

    with caplog.at_level(logging.DEBUG, logger=_CLIENT_LOGGER):
        await on_error(TimeoutError())

    assert _client_records(caplog, logging.ERROR) == []
    assert "TimeoutError" in _client_records(caplog, logging.WARNING)[0].getMessage()


@pytest.mark.asyncio
async def test_a_repeated_connection_loss_is_collapsed_like_any_other_repeat(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a broker down for a minute refuses an attempt every few seconds: one line per window, not one per try."""

    _client, on_error = await _connect_capturing_error_callback()
    refused = ConnectionRefusedError(61, "Connect call failed ('127.0.0.1', 4222)")

    with caplog.at_level(logging.DEBUG, logger=_CLIENT_LOGGER):
        await on_error(refused)
        await on_error(refused)

    assert len(_client_records(caplog, logging.WARNING)) == 1
    assert any("rate-limited duplicate" in rec.getMessage() for rec in _client_records(caplog, logging.DEBUG))


@pytest.mark.asyncio
async def test_an_authorization_violation_while_reconnecting_stays_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """a refused credential is not an outage that heals: reconnecting cannot fix it, so it stays ERROR."""

    _client, on_error = await _connect_capturing_error_callback()

    with caplog.at_level(logging.DEBUG, logger=_CLIENT_LOGGER):
        await on_error(_server_error("'authorization violation'"))

    assert _client_records(caplog, logging.WARNING) == []
    assert _client_records(caplog, logging.ERROR)[0].getMessage() == "NATS error: nats: 'authorization violation'"


@pytest.mark.asyncio
async def test_a_flush_timeout_is_not_mistaken_for_a_connection_loss(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """nats-py's own timeouts are TimeoutErrors too, but they report a stalled connection, not a lost one."""
    from nats.errors import FlushTimeoutError

    _client, on_error = await _connect_capturing_error_callback()

    with caplog.at_level(logging.DEBUG, logger=_CLIENT_LOGGER):
        await on_error(FlushTimeoutError())

    assert _client_records(caplog, logging.WARNING) == []
    assert len(_client_records(caplog, logging.ERROR)) == 1


def _extra_data(record: logging.LogRecord) -> dict[str, Any] | None:
    """the structured payload the platform formatter serialises, or ``None`` when absent.

    :param record: a captured log record
    :ptype record: logging.LogRecord
    :return: the ``extra_data`` mapping attached to ``record``, or ``None``
    :rtype: dict[str, Any] | None
    """
    return getattr(record, "extra_data", None)


@pytest.mark.asyncio
async def test_permissions_violation_carries_structured_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """the violation must be QUERYABLE, not only readable: subject, operation and raw error as fields.

    the platform logs structurally via ``extra={"extra_data": {...}}`` -- the formatter serialises that
    dict to JSON alongside the message -- and this line interpolated everything into prose instead. a
    dead subject that only exists inside a sentence cannot be alerted on, grouped by, or extracted by
    a log pipeline, which is most of what naming the subject was for.
    """

    _client, on_error = await _connect_capturing_error_callback()
    exc = _permission_error('Permissions Violation for Subscription to "3tears.forward.deadbeef.*"')

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(exc)

    records = _client_records(caplog, logging.ERROR)
    assert len(records) == 1
    data = _extra_data(records[0])
    assert data is not None, "the violation must carry extra_data, not prose alone"
    assert data["subject"] == "3tears.forward.deadbeef.*"
    assert data["operation"] == "subscribe"
    assert "permissions violation" in data["error"].lower(), "the raw server error must survive as a field"


@pytest.mark.asyncio
async def test_publish_permissions_violation_structured_operation_is_publish(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """the structured ``operation`` must discriminate publish from subscribe, not merely repeat prose."""

    _client, on_error = await _connect_capturing_error_callback()
    exc = _permission_error('Permissions Violation for Publish to "3tears.tools.result.pod-7.abc"')

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(exc)

    data = _extra_data(_client_records(caplog, logging.ERROR)[0])
    assert data is not None
    assert data["operation"] == "publish"
    assert data["subject"] == "3tears.tools.result.pod-7.abc"


@pytest.mark.asyncio
async def test_a_lowercased_payload_declares_the_subject_case_untrustworthy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """when the whole payload arrived lowercase the subject MAY be mangled, and the field must say so.

    nats-py lowercases the entire ``-ERR`` payload in its protocol parser before dispatch, so a subject
    recovered from an all-lowercase payload cannot be distinguished from one the server really sent in
    lowercase. for ``$KV.``/``$JS.API.``/``_INBOX_`` subjects the difference decides whether an operator
    pasting it into a grant list gets a subject that matches. the field must not present a possibly
    mangled subject as verbatim.
    """

    _client, on_error = await _connect_capturing_error_callback()
    # _permission_error lowercases, exactly as nats-py's parser does.
    exc = _permission_error('Permissions Violation for Subscription to "$KV.3tears-Display.>"')

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(exc)

    record = _client_records(caplog, logging.ERROR)[0]
    data = _extra_data(record)
    assert data is not None
    assert data["subject"] == "$kv.3tears-display.>", "the subject is reported as received, not invented"
    assert data["subject_case"] == "lowercased-by-nats-py-parser"
    # a human reading the line, not the JSON, must also be warned before pasting it into a grant list.
    assert "lowercas" in record.getMessage().lower()


@pytest.mark.asyncio
async def test_a_payload_carrying_uppercase_declares_the_subject_verbatim(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """uppercase ANYWHERE in the payload proves the parser did not lowercase it, so the subject is exact.

    the flag is derived rather than hardcoded so a nats-py that stops lowercasing (or a server error
    surfaced by some other path) is reported as trustworthy instead of permanently caveated.
    """

    from nats.errors import Error as NatsError

    _client, on_error = await _connect_capturing_error_callback()
    exc = NatsError('nats: Permissions Violation for Subscription to "$KV.3tears-Display.>"')

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(exc)

    record = _client_records(caplog, logging.ERROR)[0]
    data = _extra_data(record)
    assert data is not None
    assert data["subject"] == "$KV.3tears-Display.>"
    assert data["subject_case"] == "verbatim"
    assert "lowercas" not in record.getMessage().lower(), "a verbatim subject must carry no false caveat"


@pytest.mark.asyncio
async def test_an_undecomposable_violation_does_not_claim_a_subject_it_never_recovered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """no subject recovered means no subject CASE either; the fields must not fabricate one."""

    _client, on_error = await _connect_capturing_error_callback()

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(_permission_error("Permissions Violation on this connection"))

    data = _extra_data(_client_records(caplog, logging.ERROR)[0])
    assert data is not None
    assert data["subject"] is None, "an unrecovered subject must be null, never a placeholder masquerading as one"
    assert data["subject_case"] == "not-reported"
    assert data["operation"] is None
    assert "permissions violation on this connection" in data["error"].lower()


@pytest.mark.asyncio
async def test_non_permissions_errors_gain_no_structured_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """every other error path is untouched -- same line, and no new fields on it."""

    _client, on_error = await _connect_capturing_error_callback()

    with caplog.at_level(logging.ERROR, logger=_CLIENT_LOGGER):
        await on_error(_server_error("maximum payload violation"))

    record = _client_records(caplog, logging.ERROR)[0]
    assert record.getMessage() == "NATS error: nats: maximum payload violation"
    assert _extra_data(record) is None


@pytest.mark.asyncio
async def test_permissions_violation_is_not_an_authorization_violation() -> None:
    """the wedged-auth health signal must not be tripped by a permissions violation.

    They are different facts: an authorization violation is "this connection was rejected"
    (is_healthy trips, k8s restarts the pod); a permissions violation is "this connection is up
    and one subject on it is refused" -- restarting cannot fix it, only a grant can.
    """
    exc = _permission_error('Permissions Violation for Subscription to "3tears.forward.aaaa.*"')
    assert not await _trips_health(exc, exc, exc, exc)
