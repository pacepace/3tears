"""``NatsChangeLog.records_after`` never waits forever and never drops a record (cobalt dev, 2026-12-16).

Two pods each read ~100k records (~64 MiB) of one key range at once. The server pushed them all, cut both connections
at its per-connection ``max_pending`` (64 MiB, "Slow Consumer Detected"), and the clients reconnected in 0.5 s. The
records in flight were lost (the read's consumer acknowledges nothing, so nothing is sent again); the consumer
outlived the cut, and its idle heartbeats kept the read's silence from ever running out, so the read waited forever.

These tests script the read's consumers against stand-ins for the nats-py client: some records, then only heartbeats
(the server saying it sent more than arrived), a reconnect, a skipped delivery number, a stall, a flow control
request. Each is bounded by ``asyncio.timeout``: before, the read waited past it; now it reads on from just past the
last record it took and returns every record, or raises ``KvError`` naming how far it read.
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import nats.errors
import pytest
from nats.aio.msg import Msg
from nats.js.api import ConsumerConfig

from threetears.nats import KvError, NatsChangeLog
from threetears.nats import kv as kv_module
from threetears.nats.change_log import ChangeLogEntry
from threetears.nats.kv import ReconnectSignal
from threetears.nats.read_windows import SERVER_MAX_PENDING_BYTES, ReadWindows

_BUCKET = "ns-epoch_changes"
_STREAM = f"KV_{_BUCKET}"
_KEY = "t"
_SUBJECT = f"$KV.{_BUCKET}.{_KEY}"

#: the read's heartbeat in these tests, so a stall ends in three of them (0.15 s), not in 15 s
_HEARTBEAT = timedelta(milliseconds=50)

#: how often a scripted inbox with nothing left to deliver hears a heartbeat: far more often than the silence that
#: ends a quiet consumer, as a live consumer's heartbeats are
_HEARTBEAT_EVERY = 0.01

#: the bound each read runs under: well past what a read that reads on needs (three refused reopens pause 1 s
#: before each of the two after the first), and far short of forever
_BOUND = 10.0

#: the server's flow control windows (nats-server v2.14.2 consumer.go): JsFlowControlMaxPending, and a sixteenth of
#: it for a consumer's first window, doubled by each answered request
_WIDEST_WINDOW = 32 * 1024 * 1024
_FIRST_WINDOW = _WIDEST_WINDOW // 16


def _record(seq: int) -> ChangeLogEntry:
    return ChangeLogEntry(seq=seq, key=_KEY, value=f"v{seq}".encode())


def _delivery(record: ChangeLogEntry, *, consumer: str, delivery: int) -> Msg:
    """a record as the server pushes it: its stream sequence and its delivery number in the consumer's ack reply."""
    reply = f"$JS.ACK.{_STREAM}.{consumer}.1.{record.seq}.{delivery}.1700000000000000000.0"
    return Msg(_client=None, subject=_SUBJECT, reply=reply, data=record.value, headers=None)  # type: ignore[arg-type]


def _heartbeat(last_delivery: int, *, stalled: str | None = None) -> Msg:
    """an idle heartbeat naming the last delivery the server sent, and the flow control reply it is stalled on."""
    headers = {"Status": "100", "Description": "Idle Heartbeat", "Nats-Last-Consumer": str(last_delivery)}
    if stalled is not None:
        headers["Nats-Consumer-Stalled"] = stalled
    return Msg(_client=None, subject="", reply="", data=b"", headers=headers)  # type: ignore[arg-type]


def _flow_control(reply: str) -> Msg:
    """a flow control request: a status frame whose reply the read answers with an empty publish."""
    headers = {"Status": "100", "Description": "FlowControl Request"}
    return Msg(_client=None, subject="", reply=reply, data=b"", headers=headers)  # type: ignore[arg-type]


@dataclass(frozen=True)
class _Reconnect:
    """a script step: the client reconnects here (its reconnect hook fires the signal)."""


@dataclass(frozen=True)
class _Plan:
    """what one consumer the read opens does.

    :ivar records: how many of the records it holds it delivers, in order, before going quiet
    :ivar skip: how many deliveries after the first are lost on the wire (sent, never arrived), 0 for none
    :ivar reconnect_after: deliver this many records, then the client reconnects; -1 for no reconnect
    :ivar heartbeat_says_sent: the last delivery its heartbeats name: ``None`` for the last one it delivered; more
        than that is the server saying it sent deliveries that never arrived
    :ivar flow_control_after: send a flow control request after this many records; -1 for none
    :ivar flow_control_every: send a flow control request after every this many records, as a big read's consumer
        does each time half its window is out; 0 for none
    :ivar flow_control_reply: the reply the request names; ``None`` for this consumer's own
    :ivar stalled: heartbeats name this consumer's own flow control reply as stalled
    :ivar refused: the create is never answered (the client still reconnecting): no consumer at all
    :ivar late: the create is answered only after the read's deadline for it: abandoned, it may land later
    """

    records: int
    skip: int = 0
    reconnect_after: int = -1
    heartbeat_says_sent: int | None = None
    flow_control_after: int = -1
    flow_control_every: int = 0
    flow_control_reply: str | None = None
    stalled: bool = False
    refused: bool = False
    late: bool = False


# parity-exempt: stands in for a nats-py core Subscription on a deliver inbox; the read calls only next_msg and unsubscribe
class _Inbox:
    def __init__(self, subject: str, signal: ReconnectSignal) -> None:
        self.subject = subject
        self._signal = signal
        self._script: list[Msg | _Reconnect] = []
        self._tail: Msg | None = None
        self.unsubscribed = False

    def load(self, script: list[Msg | _Reconnect], tail: Msg) -> None:
        self._script = script
        self._tail = tail

    async def next_msg(self, timeout: float) -> Msg:
        # one turn of the loop a frame, as a socket read gives: concurrent reads interleave
        await asyncio.sleep(0)
        while self._script:
            step = self._script.pop(0)
            if isinstance(step, _Reconnect):
                self._signal.reconnected()
                continue
            return step
        # nothing left to deliver: the consumer lives on and heartbeats, as the one cobalt dev's read waited on did
        await asyncio.sleep(min(timeout, _HEARTBEAT_EVERY))
        if timeout < _HEARTBEAT_EVERY or self._tail is None:
            raise nats.errors.TimeoutError
        return self._tail

    async def unsubscribe(self) -> None:
        self.unsubscribed = True


# parity-exempt: stands in for the nats-py client behind NatsClient.raw; the read calls new_inbox, subscribe, publish
class _Raw:
    def __init__(self, signal: ReconnectSignal) -> None:
        self._signal = signal
        self._names = itertools.count()
        self.is_closed = False
        self.is_connected = True
        self.inboxes: dict[str, _Inbox] = {}
        self.published: list[tuple[str, bytes]] = []
        # the server's side of flow control: each consumer's window by its deliver inbox (its first when created,
        # doubled by each answer, nats-server v2.14.2 consumer.go), and the most the connection's consumers left
        # unread together
        self.windows: dict[str, int] = {}
        self.fc_inboxes: dict[str, str] = {}
        self.most_in_flight = 0

    def opened(self, inbox: str, consumer: str) -> None:
        self.windows[inbox] = _FIRST_WINDOW
        self.fc_inboxes[consumer] = inbox
        self._measure()

    def _measure(self) -> None:
        live = sum(window for inbox, window in self.windows.items() if not self.inboxes[inbox].unsubscribed)
        self.most_in_flight = max(self.most_in_flight, live)

    def new_inbox(self) -> str:
        return f"_INBOX.read.{next(self._names)}"

    async def subscribe(self, subject: str) -> _Inbox:
        inbox = _Inbox(subject, self._signal)
        self.inboxes[subject] = inbox
        return inbox

    async def publish(self, subject: str, payload: bytes = b"") -> None:
        self.published.append((subject, payload))
        inbox = self.fc_inboxes.get(subject.split(".")[-2]) if subject.startswith("$JS.FC.") else None
        if inbox is not None:
            self.windows[inbox] = min(self.windows[inbox] * 2, _WIDEST_WINDOW)
            self._measure()


# parity-exempt: stands in for nats-py's ConsumerInfo; the read takes only num_pending
@dataclass(frozen=True)
class _ConsumerInfo:
    num_pending: int


# parity-exempt: stands in for the nats-py JetStream context; each consumer create scripts that consumer's inbox
@dataclass
class _JetStream:
    raw: _Raw
    held: list[ChangeLogEntry]
    plans: list[_Plan]
    creates: list[ConsumerConfig] = field(default_factory=list)
    created_at: list[float] = field(default_factory=list)
    deletes: list[tuple[str, str, bool]] = field(default_factory=list)

    async def add_consumer(self, stream: str, config: ConsumerConfig) -> _ConsumerInfo:
        assert stream == _STREAM and config.name is not None and config.deliver_subject is not None
        assert config.opt_start_seq is not None
        self.creates.append(config)
        self.created_at.append(asyncio.get_running_loop().time())
        from_start = [record for record in self.held if record.seq >= config.opt_start_seq]
        plan = self.plans.pop(0) if self.plans else _Plan(records=len(from_start))
        if plan.refused:
            raise nats.errors.TimeoutError
        if plan.late:
            await asyncio.sleep(_BOUND)
        script: list[Msg | _Reconnect] = []
        delivery = 0
        own_fc = f"$JS.FC.{_STREAM}.{config.name}.Ab3x"
        for index, record in enumerate(from_start[: plan.records]):
            delivery = index + 1
            if 1 <= index <= plan.skip:
                continue  # sent, and lost on the wire: the next delivery that arrives carries a later number
            script.append(_delivery(record, consumer=config.name, delivery=delivery))
            if index + 1 == plan.reconnect_after:
                script.append(_Reconnect())
            if index + 1 == plan.flow_control_after or (
                plan.flow_control_every and (index + 1) % plan.flow_control_every == 0
            ):
                script.append(_flow_control(plan.flow_control_reply or own_fc))
        said = delivery if plan.heartbeat_says_sent is None else plan.heartbeat_says_sent
        tail = _heartbeat(said, stalled=own_fc if plan.stalled else None)
        self.raw.inboxes[config.deliver_subject].load(script, tail)
        self.raw.opened(config.deliver_subject, config.name)
        return _ConsumerInfo(num_pending=len(from_start))

    async def delete_consumer(self, stream: str, consumer: str) -> bool:
        # whether the connection was up when the delete was sent
        self.deletes.append((stream, consumer, self.raw.is_connected))
        return True


# parity-exempt: stands in for NatsClient; the read calls raw, is_closed, jetstream_context, reconnect_signal and
# read_windows
class _Client:
    def __init__(self, held: list[ChangeLogEntry], plans: list[_Plan]) -> None:
        self.reconnect_signal = ReconnectSignal()
        self.read_windows = ReadWindows()
        self.raw = _Raw(self.reconnect_signal)
        self.js = _JetStream(self.raw, held, plans)

    @property
    def is_closed(self) -> bool:
        return False

    def jetstream_context(self) -> _JetStream:
        return self.js


def _log(
    held: int, plans: list[_Plan], monkeypatch: pytest.MonkeyPatch, **options: Any
) -> tuple[NatsChangeLog, _Client]:
    monkeypatch.setattr(kv_module, "DEFAULT_KEY_WATCH_HEARTBEAT", _HEARTBEAT)
    client = _Client([_record(seq) for seq in range(1, held + 1)], plans)
    change_log = NatsChangeLog(client, "epoch_changes", _BUCKET, **options)  # type: ignore[arg-type]

    async def present() -> object:
        return object()

    monkeypatch.setattr(change_log, "state", present)
    return change_log, client


async def _read(change_log: NatsChangeLog, upto: int) -> list[ChangeLogEntry]:
    async with asyncio.timeout(_BOUND):
        return await change_log.records_after(_KEY, 0, upto)


_ALL = [_record(seq) for seq in range(1, 11)]


async def test_records_the_server_sent_but_that_never_arrived_are_read_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cobalt dev read: 4 of 10 records arrive, then only heartbeats saying all 10 were sent. Flips if the read
    waits on those heartbeats (before: past the bound, forever) or returns fewer than the 10, or out of order."""
    change_log, client = _log(10, [_Plan(records=4, heartbeat_says_sent=10)], monkeypatch)

    assert await _read(change_log, 10) == _ALL
    assert [config.opt_start_seq for config in client.js.creates] == [1, 5]


async def test_a_reconnect_reads_on_past_the_last_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """3 records arrive, the client reconnects, and the surviving consumer heartbeats on with nothing more. Flips if
    the read does not take the client's reconnect signal (before: it waited on the heartbeats forever)."""
    change_log, client = _log(10, [_Plan(records=3, reconnect_after=3)], monkeypatch)

    assert await _read(change_log, 10) == _ALL
    assert [config.opt_start_seq for config in client.js.creates] == [1, 4]


async def test_a_skipped_delivery_number_reads_on_past_the_last_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deliveries 1, then 4: deliveries 2 and 3 were lost on the wire. Flips if the read runs on past the gap and never
    reads the two records it lost (before: it waited forever for the two)."""
    change_log, client = _log(10, [_Plan(records=10, skip=2)], monkeypatch)

    assert await _read(change_log, 10) == _ALL
    assert [config.opt_start_seq for config in client.js.creates] == [1, 2]


async def test_a_consumer_that_only_heartbeats_is_replaced_after_three_heartbeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4 records arrive, then heartbeats that name only those 4 (a stall: a flow control answer the server never
    heard, records purged under the read). Flips if heartbeats keep the read waiting (before: forever)."""
    change_log, client = _log(10, [_Plan(records=4)], monkeypatch)

    assert await _read(change_log, 10) == _ALL
    assert [config.opt_start_seq for config in client.js.creates] == [1, 5]


async def test_a_read_that_never_gets_further_raises_naming_how_far_it_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every consumer delivers nothing and heartbeats that it sent more. Flips if the read waits forever, reopens
    without end, or raises without the bucket, the key range and how far it read."""
    stuck = _Plan(records=0, heartbeat_says_sent=5)
    change_log, client = _log(10, [_Plan(records=2, heartbeat_says_sent=5), stuck, stuck, stuck], monkeypatch)

    with pytest.raises(KvError, match="ended early") as raised:
        await _read(change_log, 10)

    message = str(raised.value)
    assert _STREAM in message and f"read of {_KEY} after 0" in message
    assert "2 records read through sequence 2" in message
    assert "v1" not in message, "no record's value rides in the error"
    assert [config.opt_start_seq for config in client.js.creates] == [1, 3, 3, 3]


async def test_a_refused_reopen_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """4 records arrive, the connection is cut, and the first reopen is never answered (the client still
    reconnecting). Flips if the refused reopen ends the read rather than counting as one that took nothing."""
    change_log, client = _log(
        10, [_Plan(records=4, heartbeat_says_sent=10), _Plan(records=0, refused=True)], monkeypatch
    )

    assert await _read(change_log, 10) == _ALL
    assert [config.opt_start_seq for config in client.js.creates] == [1, 5, 5]


async def test_reopens_refused_in_a_row_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if reopens that are never answered are tried without end, or raise without how far the read got."""
    refused = _Plan(records=0, refused=True)
    change_log, client = _log(10, [_Plan(records=4, heartbeat_says_sent=10), refused, refused, refused], monkeypatch)

    with pytest.raises(KvError, match="ended early: 4 records read through sequence 4"):
        await _read(change_log, 10)
    assert [config.opt_start_seq for config in client.js.creates] == [1, 5, 5, 5]


async def test_every_consumer_is_flow_controlled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The byte bound: the server holds no more unread for the read than its flow control window. Flips if a consumer
    the read opens, first or reopened, is not flow controlled, or loses its heartbeat (flow control needs one)."""
    change_log, client = _log(10, [_Plan(records=4, heartbeat_says_sent=10)], monkeypatch)

    await _read(change_log, 10)

    assert len(client.js.creates) == 2
    assert all(config.flow_control is True for config in client.js.creates)
    assert all(config.idle_heartbeat == _HEARTBEAT.total_seconds() for config in client.js.creates)


async def test_a_flow_control_request_is_answered_after_the_records_before_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the read leaves the server's flow control request unanswered (the server stops sending at its window:
    the read would stall), or answers anything but an empty publish to the request's own reply."""
    change_log, client = _log(10, [_Plan(records=10, flow_control_after=6)], monkeypatch)

    assert await _read(change_log, 10) == _ALL
    name = client.js.creates[0].name
    assert client.raw.published == [(f"$JS.FC.{_STREAM}.{name}.Ab3x", b"")]


async def test_a_heartbeat_stalled_on_flow_control_is_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """A heartbeat naming the flow control reply the consumer is stalled on gets that reply answered. Flips if the
    read ignores it."""
    change_log, client = _log(10, [_Plan(records=4, stalled=True)], monkeypatch)

    assert await _read(change_log, 10) == _ALL
    name = client.js.creates[0].name
    assert (f"$JS.FC.{_STREAM}.{name}.Ab3x", b"") in client.raw.published


async def test_a_flow_control_request_for_another_consumer_is_not_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request whose reply names some other subject is not this consumer's: the read publishes nothing to it. Flips
    if a frame on the inbox can make the read publish where it names."""
    forged = _Plan(records=10, flow_control_after=3, flow_control_reply="$JS.FC.KV_other.someone.Ab3x")
    change_log, client = _log(10, [forged], monkeypatch)

    assert await _read(change_log, 10) == _ALL
    assert client.raw.published == []


async def test_a_read_past_upto_stops_there_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unchanged: the read stops at the first record past ``upto`` and returns those up to it; an empty range is
    no read at all."""
    change_log, client = _log(10, [], monkeypatch)

    assert await _read(change_log, 6) == _ALL[:6]
    assert await change_log.records_after(_KEY, 6, 6) == []
    assert len(client.js.creates) == 1


async def test_concurrent_big_reads_on_one_connection_never_leave_more_than_its_bound_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cobalt dev 2026-12-16 11:35:39Z: reads on one connection, each flow controlled under the server's 64 MiB
    ``max_pending``, together passed it and the server cut the connection. Here 30 reads at once on one client, each
    a big read (a flow control request after every record, so each answer doubles its consumer's window to 32 MiB).
    Flips if their consumers' windows together ever pass the server's limit less the quarter kept for the
    connection's other traffic (before: each read answered at once, 30 x 32 MiB), or any read loses a record."""
    plans = [_Plan(records=10, flow_control_every=1) for _ in range(30)]
    change_log, client = _log(10, plans, monkeypatch)

    async with asyncio.timeout(_BOUND):
        reads = await asyncio.gather(*(change_log.records_after(_KEY, 0, 10) for _ in range(30)))

    assert all(read == _ALL for read in reads)
    assert len(client.js.creates) == 30, "every read took one consumer: none was cut short"
    assert client.raw.most_in_flight > 8 * _FIRST_WINDOW, "the reads ran together and grew"
    assert client.raw.most_in_flight <= SERVER_MAX_PENDING_BYTES - SERVER_MAX_PENDING_BYTES // 4, (
        f"{client.raw.most_in_flight / 2**20:.0f} MiB left unread at once on one connection"
    )


async def test_every_consumer_is_one_replica_in_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cobalt dev 2026-12-16: 279 bounded-read consumers on KV_aibots-epoch-changes, each naming no replicas and so
    inheriting the stream's R3: each its own 3-peer raft group, made through the meta leader, which pinned nats-0.
    Flips if a consumer the read opens, first or reopened, is not R1 in memory (before: ``num_replicas`` None)."""
    change_log, client = _log(10, [_Plan(records=4, heartbeat_says_sent=10)], monkeypatch)

    await _read(change_log, 10)

    assert len(client.js.creates) == 2
    assert [config.num_replicas for config in client.js.creates] == [1, 1]
    assert all(config.mem_storage is True for config in client.js.creates)


async def test_reopens_are_spaced_by_a_growing_pause_and_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every consumer ends short after one record (the server says it sent more). Before: the read reopened at once,
    30 consumers in a burst, the shape that made 127 consumers in 10 s on cobalt dev 2026-12-16. Flips if two of the
    read's consumers are opened closer than the pause, the pause does not grow to its cap, or the read opens more
    than its cap of reopens rather than raising ``KvError``."""
    cap = 6
    plans = [_Plan(records=1, heartbeat_says_sent=30) for _ in range(30)]
    change_log, client = _log(
        30, plans, monkeypatch, reopen_pause_seconds=0.05, reopen_pause_max_seconds=0.2, max_reopens=cap
    )

    with pytest.raises(KvError, match=f"ended short {cap} times"):
        async with asyncio.timeout(_BOUND):
            await change_log.records_after(_KEY, 0, 30)

    assert len(client.js.creates) == cap + 1, "the first consumer and its cap of reopens, then it raises"
    gaps = [later - earlier for earlier, later in itertools.pairwise(client.js.created_at)]
    pauses = [min(0.05 * 2**index, 0.2) for index in range(cap)]
    assert all(gap >= pause * 0.95 for gap, pause in zip(gaps, pauses, strict=True)), (gaps, pauses)


async def test_an_abandoned_create_is_deleted_once_the_connection_is_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A create the read gives up on at its deadline was sent, and may land later as a consumer nothing reads: cobalt
    dev 2026-12-16 still held 206 such short-lived consumers 3 minutes past their 30 s inactive threshold. Flips if
    the abandoned consumer is not deleted by its name, or the delete is sent before the connection is back."""
    change_log, client = _log(10, [_Plan(records=0, late=True)], monkeypatch, op_timeout_seconds=0.2)
    client.raw.is_connected = False

    def back() -> None:
        client.raw.is_connected = True

    asyncio.get_running_loop().call_later(0.3, back)

    with pytest.raises(KvError, match="could not be read"):
        await _read(change_log, 10)

    name = client.js.creates[0].name
    assert client.js.deletes == [(_STREAM, name, True)]
