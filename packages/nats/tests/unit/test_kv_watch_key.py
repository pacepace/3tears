"""unit tests for :meth:`threetears.nats.NatsKvBucket.watch_key`.

A grant narrowed to one key admits one consumer shape: a NAMED push consumer whose filter rides in
the create subject. nats-py's ``KeyValue.watch`` creates an unnamed one and is refused -- silently,
by blocking to its deadline -- so the watch must build its own consumer, name each one afresh, and
notice by missed heartbeats when the server has lost it. These tests pin that shape against a
scripted stand-in for the nats-py client; the live-broker proof under the real grant is
``tests/integration/test_kv_watch_key_grant_live.py``.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import nats.errors
import nats.js.errors
import pytest
from nats.aio.msg import Msg
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy

from threetears.nats import KvError, NatsClient, NatsClientError, NatsKvBucket
from threetears.nats.kv import KeyWatchMove, ReconnectSignal
from threetears.nats.kv_watch import KvKeyUpdate, KvKeyWatching

_BUCKET = "3tears-dv"
_STREAM = f"KV_{_BUCKET}"
_KEY = "019470a8b5c37def8123456789abcdef"
_SUBJECT = f"$KV.{_BUCKET}.{_KEY}"
_FAST = timedelta(milliseconds=20)
#: a heartbeat far longer than any test's budget: only what the test drives replaces a consumer
_SLOW = timedelta(seconds=30)

#: stands for the name of the consumer pushing to the inbox a scripted message is delivered on;
#: the server puts that consumer's name in the ack reply of every delivery it makes for it.
_OWN = "OWN-CONSUMER"

#: every scripted inbox name is unique, so the consumer pushing to it is known from the name alone.
_INBOX_SEQ = itertools.count()

#: the consumer the server pushes to each inbox, as recorded by ``_JetStream.add_consumer``.
_CONSUMER_BY_INBOX: dict[str, str] = {}


def _delivered(
    data: bytes,
    *,
    sequence: int,
    operation: str | None = None,
    stream: str = _STREAM,
    consumer: str = _OWN,
    delivery: int | None = None,
) -> Msg:
    """a message as a push consumer delivers it, its stream sequence and delivery number in the ack reply.

    :param data: the payload
    :ptype data: bytes
    :param sequence: the stream sequence -- the key's revision
    :ptype sequence: int
    :param operation: the ``KV-Operation`` header, for a delete or purge marker
    :ptype operation: str | None
    :param stream: the stream the ack reply names
    :ptype stream: str
    :param consumer: the consumer the ack reply names; :data:`_OWN` is the watch's own
    :ptype consumer: str
    :param delivery: the consumer's number for this delivery (1, 2, 3 ...); ``None`` numbers it ``sequence``
    :ptype delivery: int | None
    :return: the message
    :rtype: Msg
    """
    headers = {"KV-Operation": operation} if operation is not None else None
    numbered = sequence if delivery is None else delivery
    reply = f"$JS.ACK.{stream}.{consumer}.1.{sequence}.{numbered}.1700000000000000000.0"
    return Msg(_client=None, subject=_SUBJECT, reply=reply, data=data, headers=headers)  # type: ignore[arg-type]


def _forged(data: bytes, *, reply: str = "") -> Msg:
    """bytes some other client got delivered onto the watch's inbox, with the reply it chose.

    :param data: the payload
    :ptype data: bytes
    :param reply: the reply subject, empty for a plain publish
    :ptype reply: str
    :return: the message
    :rtype: Msg
    """
    return Msg(_client=None, subject=_SUBJECT, reply=reply, data=data, headers=None)  # type: ignore[arg-type]


def _heartbeat(*, last_delivery: int | None = None) -> Msg:
    """an idle heartbeat: no payload, a ``Status: 100`` header.

    :param last_delivery: the last delivery the consumer says it sent (``Nats-Last-Consumer``); ``None`` names none
    :ptype last_delivery: int | None
    :return: the heartbeat
    :rtype: Msg
    """
    headers = {"Status": "100", "Description": "Idle Heartbeat"}
    if last_delivery is not None:
        headers["Nats-Last-Consumer"] = str(last_delivery)
    return Msg(_client=None, subject="", reply="", data=b"", headers=headers)  # type: ignore[arg-type]


# parity-exempt: stands in for a nats-py core Subscription on a deliver inbox; the watch calls only next_msg and unsubscribe
class _Inbox:
    def __init__(self, subject: str, script: list[Msg], *, closed_after: bool = False) -> None:
        self.subject = subject
        self._script = list(script)
        self._closed_after = closed_after
        self.unsubscribed = False

    async def next_msg(self, timeout: float) -> Msg:
        if self._script:
            return self._as_delivered(self._script.pop(0))
        if self._closed_after:
            raise nats.errors.ConnectionClosedError
        await asyncio.sleep(timeout)
        raise nats.errors.TimeoutError

    def take_queued(self) -> list[Msg]:
        """what the inbox holds and has not handed over, taken at once, as a move takes nats-py's queue."""
        taken = [self._as_delivered(msg) for msg in self._script]
        self._script.clear()
        return taken

    def _as_delivered(self, msg: Msg) -> Msg:
        own = f".{_OWN}."
        if own not in msg.reply:
            return msg
        reply = msg.reply.replace(own, f".{_CONSUMER_BY_INBOX[self.subject]}.")
        return Msg(_client=None, subject=msg.subject, reply=reply, data=msg.data, headers=msg.headers)  # type: ignore[arg-type]

    async def unsubscribe(self) -> None:
        self.unsubscribed = True


# parity-exempt: stands in for the nats-py client behind NatsClient.raw; the watch reads is_closed and calls new_inbox and subscribe
class _Raw:
    def __init__(self, scripts: list[list[Msg]], log: list[str], *, closed_after_scripts: bool = False) -> None:
        self._scripts = scripts
        self._log = log
        self._closed_after_scripts = closed_after_scripts
        self.is_closed = False
        self.inboxes: list[_Inbox] = []
        self._count = 0
        #: set by a test to hold every subscribe until it opens the gate; ``subscribing`` counts those begun
        self.gate: asyncio.Event | None = None
        self.subscribing = 0

    def new_inbox(self) -> str:
        self._count += 1
        return f"_INBOX_pod.{next(_INBOX_SEQ)}"

    async def subscribe(self, subject: str) -> _Inbox:
        self._log.append(f"subscribe {subject}")
        self.subscribing += 1
        if self.gate is not None:
            await self.gate.wait()
        script = self._scripts.pop(0) if self._scripts else []
        inbox = _Inbox(subject, script, closed_after=self._closed_after_scripts and not self._scripts)
        self.inboxes.append(inbox)
        return inbox


# parity-exempt: stands in for the nats-py JetStream context; records add_consumer and refuses the stock KV watch path outright
class _JetStream:
    def __init__(
        self,
        log: list[str],
        *,
        failures: int = 0,
        pending: int = 0,
        failure: type[Exception] | Exception = nats.errors.TimeoutError,
    ) -> None:
        self._log = log
        self._failures = failures
        self._pending = pending
        self._failure = failure
        self.creates: list[tuple[str, ConsumerConfig]] = []

    async def add_consumer(self, stream: str, config: ConsumerConfig) -> object:
        self._log.append(f"create {config.name}")
        if self._failures:
            self._failures -= 1
            raise self._failure
        self.creates.append((stream, config))
        assert config.deliver_subject is not None and config.name is not None
        _CONSUMER_BY_INBOX[config.deliver_subject] = config.name
        return _ConsumerInfo(num_pending=self._pending)

    async def key_value(self, bucket: str) -> Any:
        raise AssertionError("watch_key must not open nats-py's KeyValue: its watch() is refused under a key grant")


# parity-exempt: stands in for nats-py's ConsumerInfo; the key listing reads only num_pending
class _ConsumerInfo:
    def __init__(self, *, num_pending: int) -> None:
        self.num_pending = num_pending


# parity-exempt: stands in for NatsClient; the watch calls only raw, is_closed and jetstream_context
class _Client:
    def __init__(self, raw: _Raw, js: _JetStream) -> None:
        # the CURRENT connection: a credential renewal replaces it, as NatsClient.raw is replaced
        self.raw = raw
        self._js = js

    @property
    def is_closed(self) -> bool:
        # as NatsClient.is_closed: the client is closed when its current connection is
        return self.raw.is_closed

    def jetstream_context(self) -> _JetStream:
        return self._js


# parity-exempt: stands in for nats-py's KeyValue handle; watch_key must never reach it
class _ForbiddenKv:
    async def watch(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("watch_key must not call KeyValue.watch")


def _bucket(
    scripts: list[list[Msg]],
    *,
    failures: int = 0,
    closed_after_scripts: bool = False,
    failure: type[Exception] | Exception = nats.errors.TimeoutError,
) -> tuple[NatsKvBucket, _Raw, _JetStream, list[str]]:
    """a bucket over scripted deliveries, one script per consumer the watch creates.

    :param scripts: the messages each successive consumer delivers
    :ptype scripts: list[list[Msg]]
    :param failures: how many consumer creates fail first
    :ptype failures: int
    :param closed_after_scripts: close the connection once the last script is drained
    :ptype closed_after_scripts: bool
    :param failure: what each failing create raises
    :ptype failure: type[Exception] | Exception
    :return: the bucket, the raw client, the JetStream context and the call log
    :rtype: tuple[NatsKvBucket, _Raw, _JetStream, list[str]]
    """
    log: list[str] = []
    raw = _Raw(scripts, log, closed_after_scripts=closed_after_scripts)
    js = _JetStream(log, failures=failures, failure=failure)
    bucket = NatsKvBucket(
        client=_Client(raw, js),  # type: ignore[arg-type]
        full_name=_BUCKET,
        kv=_ForbiddenKv(),  # type: ignore[arg-type]
        ttl=None,
    )
    return bucket, raw, js, log


async def _take(watch: AsyncGenerator[KvKeyUpdate], count: int) -> list[KvKeyUpdate]:
    """the first ``count`` updates a watch yields, then close it.

    :param watch: the watch
    :ptype watch: AsyncGenerator[KvKeyUpdate]
    :param count: how many
    :ptype count: int
    :return: the updates
    :rtype: list[KvKeyUpdate]
    """
    taken: list[KvKeyUpdate] = []
    async with aclosing(watch) as updates:
        async for update in updates:
            taken.append(update)
            if len(taken) == count:
                break
    return taken


class TestTheConsumer:
    """every consumer is named, filtered in its subject, last-per-subject, unacknowledged."""

    async def test_the_consumer_is_named_filtered_on_the_key_and_delivers_to_a_fresh_inbox(self) -> None:
        bucket, raw, js, log = _bucket([[_delivered(b"3", sequence=7)]])

        await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 1), timeout=2)

        stream, config = js.creates[0]
        assert stream == _STREAM
        assert config.name is not None and config.name.startswith("kw_")
        assert config.filter_subject == _SUBJECT
        assert config.deliver_subject == raw.inboxes[0].subject
        assert config.deliver_policy is DeliverPolicy.LAST_PER_SUBJECT
        assert config.ack_policy is AckPolicy.NONE
        assert config.idle_heartbeat == _FAST.total_seconds()
        assert config.durable_name is None
        # the inbox listens before the consumer exists, so nothing it delivers can be missed
        assert log[0] == f"subscribe {raw.inboxes[0].subject}"
        assert log[1] == f"create {config.name}"

    async def test_the_consumer_is_one_replica_in_memory(self) -> None:
        """Cobalt dev 2026-12-16: short-lived consumers naming no replicas inherit the stream's R3, each its own
        3-peer raft group; 279 of them pinned nats-0. Flips if a watch's consumer is not R1 in memory (before:
        ``num_replicas`` None)."""
        bucket, _raw, js, _log = _bucket([[_delivered(b"3", sequence=7)]])

        await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 1), timeout=2)

        _stream, config = js.creates[0]
        assert config.num_replicas == 1
        assert config.mem_storage is True

    async def test_closing_the_watch_drops_the_inbox(self) -> None:
        bucket, raw, _js, _log = _bucket([[_delivered(b"3", sequence=7)]])

        await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 1), timeout=2)

        assert raw.inboxes[0].unsubscribed

    async def test_a_bucket_satisfies_the_watching_protocol(self) -> None:
        bucket, _raw, _js, _log = _bucket([])

        assert isinstance(bucket, KvKeyWatching)


class TestWhatItYields:
    """the key's latest message, then every later one, with its revision; removals as ``None``."""

    async def test_the_current_value_then_an_update(self) -> None:
        bucket, _raw, _js, _log = _bucket([[_delivered(b"3", sequence=7), _delivered(b"4", sequence=9)]])

        updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 2), timeout=2)

        assert updates == [
            KvKeyUpdate(key=_KEY, value=b"3", revision=7),
            KvKeyUpdate(key=_KEY, value=b"4", revision=9),
        ]

    async def test_a_delete_and_a_purge_arrive_as_removals(self) -> None:
        bucket, _raw, _js, _log = _bucket(
            [[_delivered(b"", sequence=4, operation="DEL"), _delivered(b"", sequence=5, operation="PURGE")]]
        )

        updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 2), timeout=2)

        assert [(u.value, u.revision, u.deleted) for u in updates] == [(None, 4, True), (None, 5, True)]

    async def test_a_heartbeat_is_proof_of_life_not_an_update(self) -> None:
        bucket, _raw, js, _log = _bucket([[_heartbeat(), _heartbeat(), _delivered(b"3", sequence=7)]])

        updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 1), timeout=2)

        assert updates == [KvKeyUpdate(key=_KEY, value=b"3", revision=7)]
        assert len(js.creates) == 1


class TestReplacingAConsumer:
    """a consumer that stops heartbeating is replaced under a fresh name, and nothing repeats."""

    async def test_missed_heartbeats_replace_the_consumer_under_a_fresh_name(self) -> None:
        bucket, raw, js, _log = _bucket(
            [
                [_delivered(b"3", sequence=7)],
                # the replacement redelivers the latest message, then a new one arrives
                [_delivered(b"3", sequence=7), _delivered(b"4", sequence=8)],
            ]
        )

        updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 2), timeout=2)

        assert [u.value for u in updates] == [b"3", b"4"]
        names = [config.name for _stream, config in js.creates]
        assert len(names) == 2
        assert len(set(names)) == 2
        assert raw.inboxes[0].unsubscribed

    async def test_a_consumer_the_server_deleted_is_replaced_without_waiting_out_its_heartbeats(self) -> None:
        deleted = Msg(_client=None, data=b"", headers={"Status": "409", "Description": "Consumer Deleted"})  # type: ignore[arg-type]
        bucket, raw, js, _log = _bucket([[_delivered(b"3", sequence=7), deleted], [_delivered(b"4", sequence=8)]])

        # a heartbeat far longer than the test's budget: only the status can trigger the replacement
        updates = await asyncio.wait_for(
            _take(bucket.watch_key(key=_KEY, heartbeat=timedelta(seconds=30)), 2), timeout=2
        )

        assert [u.value for u in updates] == [b"3", b"4"]
        assert len(js.creates) == 2
        assert raw.inboxes[0].unsubscribed

    async def test_a_redelivery_after_a_wipe_that_changed_the_value_is_yielded(self) -> None:
        bucket, _raw, _js, _log = _bucket([[_delivered(b"3", sequence=7)], [_delivered(b"5", sequence=1)]])

        updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 2), timeout=2)

        assert updates[1] == KvKeyUpdate(key=_KEY, value=b"5", revision=1)

    async def test_a_message_whose_sequence_cannot_be_read_replaces_the_consumer(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """the message was dropped and the consumer ran on, so the watcher never heard of the gap.

        the replacement redelivers the key's latest message with its real revision.
        """
        unsequenced = _delivered(b"3", sequence=7)
        unsequenced = Msg(
            _client=None,  # type: ignore[arg-type]
            subject=unsequenced.subject,
            reply=unsequenced.reply.replace(".1.7.7.", ".1.not-a-sequence.7."),
            data=unsequenced.data,
            headers=None,
        )
        bucket, raw, js, _log = _bucket([[unsequenced], [_delivered(b"3", sequence=7)]])

        # a heartbeat far longer than the test's budget: only the unreadable sequence can trigger the replacement
        with caplog.at_level(logging.WARNING, logger="threetears.nats.kv"):
            updates = await asyncio.wait_for(
                _take(bucket.watch_key(key=_KEY, heartbeat=timedelta(seconds=30), retry=_FAST), 1), timeout=2
            )

        assert updates == [KvKeyUpdate(key=_KEY, value=b"3", revision=7)]
        assert len(js.creates) == 2
        assert raw.inboxes[0].unsubscribed
        assert any("carries no stream sequence; replacing the consumer" in r.getMessage() for r in caplog.records)

    async def test_unsequenced_messages_from_five_consumers_in_a_row_end_the_watch_with_an_error(self) -> None:
        """each replacement waits ``retry``, and the fifth consumer in a row ending this way raises KvError
        rather than replacing consumers forever; a readable message in between resets the run."""

        def _unsequenced() -> Msg:
            msg = _delivered(b"3", sequence=7)
            reply = msg.reply.replace(".1.7.7.", ".1.not-a-sequence.7.")
            return Msg(_client=None, subject=msg.subject, reply=reply, data=msg.data, headers=None)  # type: ignore[arg-type]

        retry = timedelta(milliseconds=100)
        scripts = [[_unsequenced()] for _ in range(4)] + [[_delivered(b"3", sequence=7), _unsequenced()]]
        scripts += [[_unsequenced()] for _ in range(4)]
        bucket, _raw, js, _log = _bucket(scripts)

        seen: list[KvKeyUpdate] = []
        started = time.monotonic()

        async def _watch_until_it_ends() -> None:
            async with aclosing(bucket.watch_key(key=_KEY, heartbeat=timedelta(seconds=30), retry=retry)) as watch:
                async for update in watch:
                    seen.append(update)

        with pytest.raises(KvError, match="5 consumers in a row"):
            await asyncio.wait_for(_watch_until_it_ends(), timeout=10)
        elapsed = time.monotonic() - started

        assert seen == [KvKeyUpdate(key=_KEY, value=b"3", revision=7)]
        # four unsequenced endings, then the readable message resets the run: the consumer that
        # delivered it and ended unsequenced is the run's first, and the ninth consumer its fifth
        assert len(js.creates) == 9
        # every replacement but the one the bound refuses waited ``retry``
        assert elapsed >= 8 * retry.total_seconds()

    async def test_a_prefix_watch_still_catches_up_past_a_message_whose_sequence_cannot_be_read(self) -> None:
        """the dropped message was never counted against the consumer's pending, so the watch never said it had caught up."""

        def _on(key: str, data: bytes, *, sequence: str) -> Msg:
            reply = f"$JS.ACK.{_STREAM}.{_OWN}.1.{sequence}.1.1700000000000000000.0"
            return Msg(_client=None, subject=f"$KV.{_BUCKET}.snap.{key}", reply=reply, data=data, headers=None)  # type: ignore[arg-type]

        log: list[str] = []
        raw = _Raw(
            [
                [_on("a", b"1", sequence="1"), _on("b", b"2", sequence="?")],
                [_on("a", b"1", sequence="1"), _on("b", b"2", sequence="2")],
            ],
            log,
        )
        js = _JetStream(log, pending=2)
        bucket = NatsKvBucket(client=_Client(raw, js), full_name=_BUCKET, kv=_ForbiddenKv(), ttl=None)  # type: ignore[arg-type]

        seen: list[KvKeyUpdate | None] = []
        async with aclosing(bucket.watch_prefix(prefix="snap.", heartbeat=timedelta(seconds=30), retry=_FAST)) as watch:

            async def _until_caught_up() -> None:
                async for update in watch:
                    seen.append(update)
                    if update is None:
                        return

            await asyncio.wait_for(_until_caught_up(), timeout=2)

        assert seen == [
            KvKeyUpdate(key="snap.a", value=b"1", revision=1),
            KvKeyUpdate(key="snap.b", value=b"2", revision=2),
            None,
        ]
        assert len(js.creates) == 2

    async def test_a_failed_create_is_logged_naming_the_grant_and_retried(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        bucket, raw, js, _log = _bucket([[], [_delivered(b"3", sequence=7)]], failures=1)

        with caplog.at_level(logging.WARNING, logger="threetears.nats.kv"):
            updates = await asyncio.wait_for(
                _take(bucket.watch_key(key=_KEY, heartbeat=_FAST, retry=_FAST), 1), timeout=2
            )

        assert updates == [KvKeyUpdate(key=_KEY, value=b"3", revision=7)]
        assert raw.inboxes[0].unsubscribed
        assert len(js.creates) == 1
        assert f"$JS.API.CONSUMER.CREATE.{_STREAM}.*.{_SUBJECT}" in caplog.text

    async def test_a_stream_not_yet_recreated_is_said_once_without_a_traceback_and_waited_out(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """After a broker restart the bucket's stream is gone until its declarer creates it again, and
        every create in between answers "stream not found" (err_code 10059). That is the bucket being
        absent, not a refused grant: one INFO line for the watch, no traceback, no grant hint, and the
        watch delivers once the stream is back (2026-11-05: ~296 tracebacks per worker in 45 s)."""
        absent = nats.js.errors.NotFoundError(code=404, err_code=10059, description="stream not found")
        bucket, raw, js, _log = _bucket([[], [], [], [_delivered(b"3", sequence=7)]], failures=3, failure=absent)

        with caplog.at_level(logging.INFO, logger="threetears.nats.kv"):
            updates = await asyncio.wait_for(
                _take(bucket.watch_key(key=_KEY, heartbeat=_FAST, retry=_FAST), 1), timeout=2
            )

        assert updates == [KvKeyUpdate(key=_KEY, value=b"3", revision=7)]
        assert all(inbox.unsubscribed for inbox in raw.inboxes[:3])
        assert len(js.creates) == 1
        waits = [r for r in caplog.records if "does not exist" in r.getMessage()]
        assert len(waits) == 1, f"three absent creates must log one wait, got {len(waits)}"
        assert waits[0].levelno == logging.INFO
        assert not any(r.exc_info for r in caplog.records), "an absent stream is no traceback"
        assert "CONSUMER.CREATE" not in caplog.text, "an absent stream must not blame the grant"
        assert any("exists again" in r.getMessage() for r in caplog.records)

    async def test_a_prefix_watch_says_an_absent_stream_once_too(self, caplog: pytest.LogCaptureFixture) -> None:
        absent = nats.js.errors.NotFoundError(code=404, err_code=10059, description="stream not found")
        log: list[str] = []
        raw = _Raw([[], [], []], log)
        js = _JetStream(log, failures=3, failure=absent)
        bucket = NatsKvBucket(client=_Client(raw, js), full_name=_BUCKET, kv=_ForbiddenKv(), ttl=None)  # type: ignore[arg-type]

        with caplog.at_level(logging.INFO, logger="threetears.nats.kv"):
            async with aclosing(bucket.watch_prefix(prefix="snap.", heartbeat=_FAST, retry=_FAST)) as watch:
                caught_up = await asyncio.wait_for(anext(watch), timeout=2)

        assert caught_up is None
        assert len(js.creates) == 1
        assert len([r for r in caplog.records if "does not exist" in r.getMessage()]) == 1

    async def test_a_stream_absent_past_the_bound_is_warned_once(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bucket nobody recreates leaves the watch deaf; that is the operator's to hear, once."""
        monkeypatch.setattr("threetears.nats.kv_watch.KEY_WATCH_ABSENT_WARN_AFTER", timedelta(0))
        absent = nats.js.errors.NotFoundError(code=404, err_code=10059, description="stream not found")
        bucket, _raw, _js, _log = _bucket([[], [], [], [_delivered(b"3", sequence=7)]], failures=3, failure=absent)

        with caplog.at_level(logging.INFO, logger="threetears.nats.kv"):
            await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST, retry=_FAST), 1), timeout=2)

        warned = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warned) == 1 and "has not existed" in warned[0].getMessage()

    async def test_a_key_that_is_absent_but_a_stream_that_exists_still_names_the_grant(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Only the stream's absence (10059) is the quiet case; any other not-found keeps the grant hint."""
        other = nats.js.errors.NotFoundError(code=404, err_code=10014, description="consumer not found")
        bucket, _raw, _js, _log = _bucket([[], [_delivered(b"3", sequence=7)]], failures=1, failure=other)

        with caplog.at_level(logging.WARNING, logger="threetears.nats.kv"):
            await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST, retry=_FAST), 1), timeout=2)

        assert f"$JS.API.CONSUMER.CREATE.{_STREAM}.*.{_SUBJECT}" in caplog.text

    async def test_a_bug_in_the_create_ends_the_watch_rather_than_retrying_forever(self) -> None:
        bucket, _raw, js, log = _bucket([[], [_delivered(b"3", sequence=7)]])

        async def _buggy(stream: str, config: ConsumerConfig) -> object:
            del stream, config
            raise TypeError("a bug in the call")

        js.add_consumer = _buggy  # type: ignore[method-assign]
        with pytest.raises(TypeError, match="a bug in the call"):
            await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST, retry=_FAST), 1), timeout=2)
        assert [entry for entry in log if entry.startswith("subscribe")] == log[:1], "the create was retried"


class TestRefusals:
    """a key that is not one literal key, and a closed connection, are refused."""

    @pytest.mark.parametrize("key", ["", "a.*", "a.>", ">", "a b"])
    async def test_a_key_that_is_not_literal_is_refused(self, key: str) -> None:
        bucket, _raw, _js, _log = _bucket([])

        with pytest.raises(ValueError, match="literal key"):
            await anext(bucket.watch_key(key=key))

    async def test_a_closed_connection_ends_the_watch_with_an_error(self) -> None:
        bucket, raw, _js, _log = _bucket([])
        raw.is_closed = True

        with pytest.raises(KvError, match="closed"):
            await anext(bucket.watch_key(key=_KEY))

    async def test_a_connection_closed_mid_watch_ends_it_with_an_error(self) -> None:
        bucket, raw, _js, _log = _bucket([[_delivered(b"3", sequence=7)]], closed_after_scripts=True)
        watch = bucket.watch_key(key=_KEY, heartbeat=_FAST)

        async with aclosing(watch) as updates:
            assert await anext(updates) == KvKeyUpdate(key=_KEY, value=b"3", revision=7)
            raw.is_closed = True  # the client's own connection: nothing will ever deliver again
            with pytest.raises(KvError, match="closed"):
                await anext(updates)


class TestDroppingAnInbox:
    """a consumer's inbox is dropped when its watch ends or replaces it. On a connection that is already closed or
    draining there is nothing left to drop -- the server forgot the inbox with the connection, or the drain is
    unsubscribing it -- so that is done, said at DEBUG; any other failure is still contained, which an operator
    sees."""

    @pytest.mark.parametrize(
        "error", [nats.errors.ConnectionClosedError(), nats.errors.ConnectionDrainingError()], ids=type
    )
    async def test_an_inbox_on_a_closed_or_draining_connection_is_dropped_at_debug(
        self, error: Exception, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contained: list[BaseException] = []
        monkeypatch.setattr("threetears.nats.kv.contain", lambda exc, **_kwargs: contained.append(exc))
        bucket, raw, _js, _log = _bucket([[_delivered(b"3", sequence=7)]])

        async def _refuse() -> None:
            raise error

        with caplog.at_level(logging.DEBUG, logger="threetears.nats.kv"):
            watch = bucket.watch_key(key=_KEY, heartbeat=_FAST)
            async with aclosing(watch) as updates:
                assert await asyncio.wait_for(anext(updates), timeout=2) == KvKeyUpdate(
                    key=_KEY, value=b"3", revision=7
                )
                raw.inboxes[0].unsubscribe = _refuse  # type: ignore[method-assign]

        assert contained == []
        dropped = [r for r in caplog.records if "already closed" in r.getMessage()]
        assert [r.levelno for r in dropped] == [logging.DEBUG], caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING], caplog.text

    async def test_any_other_unsubscribe_failure_is_still_contained(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contained: list[BaseException] = []
        monkeypatch.setattr("threetears.nats.kv.contain", lambda exc, **_kwargs: contained.append(exc))
        bucket, raw, _js, _log = _bucket([[_delivered(b"3", sequence=7)]])
        error = nats.errors.BadSubscriptionError()

        async def _refuse() -> None:
            raise error

        with caplog.at_level(logging.DEBUG, logger="threetears.nats.kv"):
            watch = bucket.watch_key(key=_KEY, heartbeat=_FAST)
            async with aclosing(watch) as updates:
                await asyncio.wait_for(anext(updates), timeout=2)
                raw.inboxes[0].unsubscribe = _refuse  # type: ignore[method-assign]

        assert contained == [error]
        assert not [r for r in caplog.records if "already closed" in r.getMessage()]


class TestACredentialRenewal:
    """a renewal retires the watch's connection while the client lives on a successor."""

    async def test_the_watch_moves_to_the_successor_and_misses_nothing(self) -> None:
        """the consumer's connection closing is a replacement, not the end of the watch.

        the replacement redelivers the key's latest message, which the watch has already yielded
        and does not yield again; the write after it arrives.
        """
        log: list[str] = []
        old_raw = _Raw([[_delivered(b"3", sequence=7)]], log, closed_after_scripts=True)
        successor = _Raw([[_delivered(b"3", sequence=7), _delivered(b"4", sequence=8)]], log)
        js = _JetStream(log)
        client = _Client(old_raw, js)
        bucket = NatsKvBucket(
            client=client,  # type: ignore[arg-type]
            full_name=_BUCKET,
            kv=_ForbiddenKv(),  # type: ignore[arg-type]
            ttl=None,
        )
        watch = bucket.watch_key(key=_KEY, heartbeat=_FAST, retry=_FAST)

        async with aclosing(watch) as updates:
            assert await anext(updates) == KvKeyUpdate(key=_KEY, value=b"3", revision=7)
            # the renewal: the client now uses the successor, and the old connection is retired
            client.raw = successor
            old_raw.is_closed = True
            assert await asyncio.wait_for(anext(updates), timeout=2) == KvKeyUpdate(key=_KEY, value=b"4", revision=8)

        assert len(js.creates) == 2
        assert len(successor.inboxes) == 1

    async def test_a_watch_cancelled_on_a_closed_connection_ends(self) -> None:
        """nats-py answers the cancel of a wait on a closed connection with ``ConnectionClosedError`` rather than the
        cancellation. A watch that took that for its connection closing replaced its consumer and ran on, and whoever
        cancelled it -- a pod shutting down -- waited on it forever."""

        # parity-exempt: as _Inbox, with nats-py's answer to a cancel while its connection is closed
        class _ClosedOnCancel(_Inbox):
            def __init__(self, subject: str, script: list[Msg], *, raw: _Raw) -> None:
                super().__init__(subject, script)
                self._raw = raw

            async def next_msg(self, timeout: float) -> Msg:
                if self._script:
                    return await super().next_msg(timeout)
                try:
                    await asyncio.sleep(timeout)
                except asyncio.CancelledError:
                    if self._raw.is_closed:
                        raise nats.errors.ConnectionClosedError from None
                    raise
                raise nats.errors.TimeoutError

        log: list[str] = []
        old_raw = _Raw([], log)
        inbox = _ClosedOnCancel("_INBOX_pod.cancel", [_delivered(b"3", sequence=7)], raw=old_raw)

        async def _subscribe(subject: str) -> _Inbox:
            inbox.subject = subject
            old_raw.inboxes.append(inbox)
            return inbox

        old_raw.subscribe = _subscribe  # type: ignore[method-assign]
        js = _JetStream(log)
        client = _Client(old_raw, js)
        bucket = NatsKvBucket(
            client=client,  # type: ignore[arg-type]
            full_name=_BUCKET,
            kv=_ForbiddenKv(),  # type: ignore[arg-type]
            ttl=None,
            reconnects=ReconnectSignal(),
        )
        first = asyncio.Event()

        async def _watch() -> None:
            async with aclosing(bucket.watch_key(key=_KEY, heartbeat=timedelta(seconds=30))) as updates:
                async for _update in updates:
                    first.set()

        task = asyncio.create_task(_watch())
        await asyncio.wait_for(first.wait(), timeout=2)
        # a renewal retired the watch's connection; the client lives on a successor
        client.raw = _Raw([], log)
        old_raw.is_closed = True
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait({task}, timeout=2)

        assert task.done(), "the cancelled watch ran on"
        assert task.cancelled()
        assert len(js.creates) == 1


@pytest.fixture
def _queued_on_the_doubles(monkeypatch: pytest.MonkeyPatch) -> None:
    """a move takes what the old inbox still holds from nats-py's queue (``take_queued_messages``, proved against a
    real client in ``test_nats_py_internals.py``); a scripted inbox hands over what it has not delivered."""
    monkeypatch.setattr("threetears.nats.kv.take_queued_messages", _Inbox.take_queued)


@dataclass
class _Renewal:
    """a watch's bucket, its client's reconnect signal, and the connections a renewal moves it between."""

    bucket: NatsKvBucket
    signal: ReconnectSignal
    client: _Client
    old: _Raw
    successor: _Raw
    js: _JetStream
    log: list[str]

    async def subscribe_successor(self) -> list[KeyWatchMove]:
        """the renewal's first half: every live watch's inbox subscribed on the successor, which becomes current."""
        moves: list[KeyWatchMove] = []
        await self.signal.move_watches_onto(self.successor, moves)  # type: ignore[arg-type]
        self.client.raw = self.successor
        return moves


def _renewal(old: list[list[Msg]], successor: list[list[Msg]]) -> _Renewal:
    """a bucket on ``old`` whose watches a renewal can move to ``successor``, one script per inbox on each.

    :param old: what each inbox on the current connection delivers
    :ptype old: list[list[Msg]]
    :param successor: what each inbox on the successor delivers, a move's first
    :ptype successor: list[list[Msg]]
    :return: the renewal's parts
    :rtype: _Renewal
    """
    log: list[str] = []
    js = _JetStream(log)
    client = _Client(_Raw(old, log), js)
    signal = ReconnectSignal()
    bucket = NatsKvBucket(
        client=client,  # type: ignore[arg-type]
        full_name=_BUCKET,
        kv=_ForbiddenKv(),  # type: ignore[arg-type]
        ttl=None,
        reconnects=signal,
    )
    return _Renewal(bucket, signal, client, client.raw, _Raw(successor, log), js, log)


@pytest.mark.usefixtures("_queued_on_the_doubles")
class TestAMoveAcrossARenewal:
    """a renewal subscribes each watch's inbox on its successor, then moves the watch there. Both inboxes hear every
    delivery while the move overlaps them, and the consumer numbers its deliveries 1, 2, 3 ...: a copy is skipped,
    and a delivery numbered past the next one is a delivery neither inbox kept."""

    @staticmethod
    async def _first(watch: AsyncGenerator[KvKeyUpdate]) -> KvKeyUpdate:
        return await asyncio.wait_for(anext(watch), timeout=2)

    async def test_a_delivery_numbered_past_the_next_after_a_move_replaces_the_consumer(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """delivery 2 reached neither inbox: the watch must not run on past it, so the consumer ends and its
        replacement delivers the key's latest message."""
        renewal = _renewal(
            [[_delivered(b"3", sequence=7, delivery=1)]],
            [[_delivered(b"4", sequence=9, delivery=3)], [_delivered(b"5", sequence=10, delivery=1)]],
        )

        with caplog.at_level(logging.INFO, logger="threetears.nats.kv"):
            async with aclosing(renewal.bucket.watch_key(key=_KEY, heartbeat=_SLOW)) as watch:
                assert await self._first(watch) == KvKeyUpdate(key=_KEY, value=b"3", revision=7)
                moves = await renewal.subscribe_successor()
                await moves[0].move_to(hold=0.0)
                assert await self._first(watch) == KvKeyUpdate(key=_KEY, value=b"5", revision=10)

        assert len(renewal.js.creates) == 2
        lost = [r.getMessage() for r in caplog.records if "lost a delivery across" in r.getMessage()]
        assert ["delivery 3 came after 1" in message for message in lost] == [True], caplog.text

    async def test_a_heartbeat_naming_an_untaken_delivery_after_a_move_replaces_the_consumer(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """the server says it sent delivery 2, and neither inbox handed it over: only this ends the consumer, since
        the heartbeat is far longer than the test."""
        renewal = _renewal(
            [[_delivered(b"3", sequence=7, delivery=1)]],
            [[_heartbeat(last_delivery=2)], [_delivered(b"5", sequence=10, delivery=1)]],
        )

        with caplog.at_level(logging.INFO, logger="threetears.nats.kv"):
            async with aclosing(renewal.bucket.watch_key(key=_KEY, heartbeat=_SLOW)) as watch:
                assert await self._first(watch) == KvKeyUpdate(key=_KEY, value=b"3", revision=7)
                moves = await renewal.subscribe_successor()
                await moves[0].move_to(hold=0.0)
                assert await self._first(watch) == KvKeyUpdate(key=_KEY, value=b"5", revision=10)

        assert len(renewal.js.creates) == 2
        lost = [r.getMessage() for r in caplog.records if "lost a delivery across" in r.getMessage()]
        assert ["the server sent delivery 2, the last taken is 1" in message for message in lost] == [True], caplog.text

    async def test_a_move_while_the_caller_holds_the_last_update_drops_the_old_inbox_at_once(self) -> None:
        """the reader is not waiting, so the move switches the watch itself: the old inbox is gone before its
        connection drains, however long the caller takes."""
        renewal = _renewal([[_delivered(b"3", sequence=7, delivery=1)]], [[_delivered(b"4", sequence=8, delivery=2)]])

        async with aclosing(renewal.bucket.watch_key(key=_KEY, heartbeat=_SLOW)) as watch:
            assert await self._first(watch) == KvKeyUpdate(key=_KEY, value=b"3", revision=7)
            moves = await renewal.subscribe_successor()
            await moves[0].move_to(hold=0.0)
            assert renewal.old.inboxes[0].unsubscribed, "the old inbox outlived the move"
            assert await self._first(watch) == KvKeyUpdate(key=_KEY, value=b"4", revision=8)

        assert len(renewal.js.creates) == 1

    async def test_a_watch_whose_move_is_pending_is_not_subscribed_again(self) -> None:
        """the earlier renewal's successor is the one it moves to; a second inbox would be one nothing reads."""
        renewal = _renewal([[_delivered(b"3", sequence=7, delivery=1)]], [])
        later = _Raw([], renewal.log)

        async with aclosing(renewal.bucket.watch_key(key=_KEY, heartbeat=_SLOW)) as watch:
            await self._first(watch)
            assert len(await renewal.subscribe_successor()) == 1
            again: list[KeyWatchMove] = []
            await renewal.signal.move_watches_onto(later, again)  # type: ignore[arg-type]

            assert again == []
            assert later.inboxes == []

    async def test_a_watch_closed_while_its_inbox_is_subscribed_keeps_nothing_on_the_successor(self) -> None:
        """two watches close while the first one's SUB is in flight: that inbox is dropped when it lands, and the
        second, closed by its turn, is never subscribed."""
        renewal = _renewal([[_delivered(b"3", sequence=7, delivery=1)], [_delivered(b"3", sequence=7, delivery=1)]], [])
        renewal.successor.gate = asyncio.Event()
        first = renewal.bucket.watch_key(key=_KEY, heartbeat=_SLOW)
        second = renewal.bucket.watch_key(key=_KEY, heartbeat=_SLOW)
        await self._first(first)
        await self._first(second)
        moves: list[KeyWatchMove] = []
        walk = asyncio.create_task(renewal.signal.move_watches_onto(renewal.successor, moves))  # type: ignore[arg-type]
        for _ in range(100):
            if renewal.successor.subscribing:
                break
            await asyncio.sleep(0)
        assert renewal.successor.subscribing == 1

        await first.aclose()
        await second.aclose()
        renewal.successor.gate.set()
        await asyncio.wait_for(walk, timeout=2)

        assert moves == []
        assert [inbox.unsubscribed for inbox in renewal.successor.inboxes] == [True]

    async def test_closing_a_watch_with_a_move_pending_drops_both_inboxes(self) -> None:
        renewal = _renewal([[_delivered(b"3", sequence=7, delivery=1)]], [])

        async with aclosing(renewal.bucket.watch_key(key=_KEY, heartbeat=_SLOW)) as watch:
            await self._first(watch)
            moves = await renewal.subscribe_successor()
        await moves[0].move_to(hold=0.0)  # the watch is gone: nothing is left to move

        assert [inbox.unsubscribed for inbox in renewal.old.inboxes] == [True]
        assert [inbox.unsubscribed for inbox in renewal.successor.inboxes] == [True]
        assert len(renewal.js.creates) == 1


# parity-exempt: a nats-py connection a NatsClient opens and renews: the scripted inboxes of _Raw, plus the fields a round trip, a renewal's settle and retirement, and a shutdown touch
class _Connection(_Raw):
    def __init__(self, scripts: list[list[Msg]], log: list[str], js: _JetStream, *, connected: bool = True) -> None:
        super().__init__(scripts, log)
        self.is_connected = connected
        # nats-py's connect options, which a renewal changes on the connection it replaces
        self.options: dict[str, Any] = {"allow_reconnect": True}
        self._js = js
        # the fields of nats-py's own a round trip reads and writes; its transport is this connection, and every
        # PING is answered at once
        self._pongs: list[asyncio.Future[bool]] = []
        self._pending: list[bytes] = []
        self._pending_data_size = 0
        self._transport = self
        self._flush_queue: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()

    def writelines(self, payload: list[bytes]) -> None:
        return None

    def write(self, payload: bytes) -> None:
        self._pongs.pop(0).set_result(True)

    async def publish(self, subject: str, payload: bytes, reply: str = "", headers: Any = None) -> None:
        return None

    async def drain(self) -> None:
        self.is_closed = True

    async def close(self) -> None:
        self.is_closed = True

    def jetstream(self) -> _JetStream:
        return self._js


async def _bound_without_jetstream(
    *, client: Any, full_name: str, reconnects: ReconnectSignal | None, **_config: Any
) -> NatsKvBucket:
    """``NatsKvBucket.open`` with no JetStream to bind: the bucket over the client, on the client's own signal."""
    return NatsKvBucket(client=client, full_name=full_name, kv=_ForbiddenKv(), ttl=None, reconnects=reconnects)  # type: ignore[arg-type]


@pytest.mark.usefixtures("_queued_on_the_doubles")
class TestARenewalThatFailsGivesTheInboxUp:
    """``NatsClient.renew_connection`` subscribes each watch's inbox on its successor before the round trip that
    proves the successor took them. When that fails, the inbox is given up -- or the watch would count its move as
    pending at every later renewal and never be moved again."""

    async def test_the_inbox_is_dropped_and_the_next_renewal_moves_the_watch(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(NatsKvBucket, "open", _bound_without_jetstream)
        log: list[str] = []
        js = _JetStream(log)
        current = _Connection([[_delivered(b"3", sequence=7, delivery=1)]], log, js)
        # takes the inbox's SUB, then fails the round trip: it is not connected
        stranded = _Connection([], log, js, connected=False)
        successor = _Connection([[_delivered(b"4", sequence=8, delivery=2)]], log, js)
        connections = [current, stranded, successor]

        async def _establish(servers: list[str], options: dict[str, Any], url: str) -> Any:
            return connections.pop(0)

        client = await NatsClient.connect(
            establish_connection=_establish,
            nats_url="nats://localhost:4222",
            nats_subject_namespace="3tears",
            client_name="key-watch-renewal-test",
            verify_jetstream=False,
        )
        bucket = await client.kv_bucket(name="dv")
        try:
            async with aclosing(bucket.watch_key(key=_KEY, heartbeat=_SLOW)) as watch:
                assert await asyncio.wait_for(anext(watch), timeout=2) == KvKeyUpdate(key=_KEY, value=b"3", revision=7)
                with pytest.raises(NatsClientError, match="not currently connected"):
                    await client.renew_connection(retire_after=timedelta(seconds=30))
                assert [inbox.unsubscribed for inbox in stranded.inboxes] == [True]

                with caplog.at_level(logging.INFO, logger="threetears.nats.client"):
                    await client.renew_connection(retire_after=timedelta(seconds=0.05))
                assert len(successor.inboxes) == 1, "the next renewal did not subscribe the watch's inbox"
                assert await asyncio.wait_for(anext(watch), timeout=2) == KvKeyUpdate(key=_KEY, value=b"4", revision=8)
        finally:
            await client.shutdown()

        # moved, not replaced: one consumer throughout
        assert len(js.creates) == 1
        handed = [r for r in caplog.records if r.getMessage().startswith("NATS connection handed over")]
        assert [r.extra_data["key_watches_moved"] for r in handed] == [1]  # type: ignore[attr-defined]


class TestOnlyItsOwnConsumer:
    """any client can get bytes delivered onto the watch's inbox; only its own consumer's count."""

    @pytest.mark.parametrize(
        "forged",
        [
            _forged(b"forged: a plain publish"),
            _forged(b"forged: a reply that is no ack", reply="_INBOX_tool_pod_forger.x"),
            _delivered(b"forged: another stream", sequence=99, stream="OBJ_forger", consumer="c1"),
            _delivered(b"forged: another consumer here", sequence=99, consumer="kw_someone_else"),
        ],
        ids=["no-reply", "not-an-ack", "other-stream", "other-consumer"],
    )
    async def test_a_delivery_not_from_its_own_consumer_is_never_applied(
        self, forged: Msg, caplog: pytest.LogCaptureFixture
    ) -> None:
        bucket, _raw, _js, _log = _bucket([[forged, _delivered(b"3", sequence=7)]])

        with caplog.at_level(logging.WARNING, logger="threetears.nats.own_consumer"):
            updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 1), timeout=2)

        assert updates == [KvKeyUpdate(key=_KEY, value=b"3", revision=7)]
        refusals = [r for r in caplog.records if "refused a delivery not made by its own consumer" in r.getMessage()]
        assert len(refusals) == 1
        assert "key watch" in refusals[0].getMessage()

    async def test_a_message_with_no_jetstream_metadata_is_no_longer_delivered_with_revision_zero(self) -> None:
        bucket, _raw, _js, _log = _bucket([[_forged(b"forged config"), _delivered(b"real", sequence=3)]])

        updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 1), timeout=2)

        assert updates == [KvKeyUpdate(key=_KEY, value=b"real", revision=3)]

    async def test_every_consumer_name_is_random(self) -> None:
        """a forger who can name the consumer can forge its ack reply; names share nothing past the prefix."""
        names: list[str] = []
        for _ in range(50):
            bucket, _raw, js, _log = _bucket([[_delivered(b"3", sequence=7)]])
            await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 1), timeout=2)
            name = js.creates[0][1].name
            assert name is not None
            names.append(name.removeprefix("kw_"))
        assert all(len(name) == 32 for name in names)
        assert len({name[:8] for name in names}) > 40


# parity-exempt: the JetStream context an object read meets: the metadata read by subject, and the chunks' named consumer
class _ObjectJetStream(_JetStream):
    """answers the object's metadata by direct read, and records the consumer its chunk read creates."""

    def __init__(self, log: list[str], metadata: bytes, *, pending: int) -> None:
        super().__init__(log, pending=pending)
        self._metadata = metadata

    async def get_last_msg(self, stream: str, subject: str, *, direct: bool = False) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(data=self._metadata, subject=subject, seq=1, headers=None)


class TestAnObjectReadTakesOnlyItsOwnConsumersChunks:
    """an object's chunks are read through a named consumer, onto an inbox any client can get bytes delivered to:
    only what the read's own consumer delivered counts, or a forged chunk would become the object's bytes."""

    async def test_forged_chunks_are_refused_and_the_object_is_its_own_bytes(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import base64
        import hashlib
        import json

        from threetears.nats import NatsObjectStore

        stream = "OBJ_pods"
        chunks = [b"the object's ", b"own bytes"]
        data = b"".join(chunks)
        digest = "SHA-256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii")
        metadata = json.dumps(
            {"name": "a/b", "bucket": "pods", "nuid": "n1", "size": len(data), "chunks": len(chunks), "digest": digest}
        ).encode()
        forged = [
            _delivered(b"forged by another stream", sequence=1, stream="OBJ_forger"),
            _delivered(b"forged by another consumer", sequence=2, stream=stream, consumer="og_someone_else"),
        ]
        own = [_delivered(chunk, sequence=3 + n, stream=stream) for n, chunk in enumerate(chunks)]
        log: list[str] = []
        raw = _Raw([[forged[0], own[0], forged[1], own[1]]], log)
        js = _ObjectJetStream(log, metadata, pending=len(chunks))
        store = NatsObjectStore(client=_Client(raw, js), full_name="pods")  # type: ignore[arg-type]

        with caplog.at_level(logging.WARNING, logger="threetears.nats.own_consumer"):
            read = await asyncio.wait_for(store.get("a/b"), timeout=2)

        assert read == data
        refusals = [r for r in caplog.records if "refused a delivery not made by its own consumer" in r.getMessage()]
        assert len(refusals) == len(forged)
        assert all(r.getMessage().startswith("object store read ") for r in refusals)


class TestForgeriesAreNoProofOfLife:
    """a consumer the broker lost is replaced even while forgeries keep arriving on its inbox."""

    async def test_a_stream_of_forgeries_does_not_hold_a_dead_consumer_in_place(self) -> None:
        forgeries = [_forged(b"forged config") for _ in range(2000)]  # outlasts the test's budget

        class _Trickle(_Inbox):
            async def next_msg(self, timeout: float) -> Msg:
                await asyncio.sleep(0.002)
                return await super().next_msg(timeout)

        log: list[str] = []
        raw = _Raw([forgeries, [_delivered(b"3", sequence=7)]], log)
        trickle = _Trickle(raw.new_inbox(), forgeries)

        async def subscribe(subject: str) -> _Inbox:
            inbox = trickle if not raw.inboxes else _Inbox(subject, [_delivered(b"3", sequence=7)])
            inbox.subject = subject
            raw.inboxes.append(inbox)
            return inbox

        raw.subscribe = subscribe  # type: ignore[method-assign]
        js = _JetStream(log)
        bucket = NatsKvBucket(
            client=_Client(raw, js),  # type: ignore[arg-type]
            full_name=_BUCKET,
            kv=_ForbiddenKv(),  # type: ignore[arg-type]
            ttl=None,
        )

        updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 1), timeout=2)

        assert updates == [KvKeyUpdate(key=_KEY, value=b"3", revision=7)]
        assert len(js.creates) == 2, "the dead consumer was not replaced while forgeries arrived"


def _server_marker(reason: str, *, sequence: int, subject: str = _SUBJECT) -> Msg:
    """a marker the SERVER placed, as a push consumer delivers it (NATS ADR-43 "Limit Markers").

    No body and no ``KV-Operation``: ``Nats-Marker-Reason`` names why, and ``Nats-TTL`` is the stream's
    ``subject_delete_marker_ttl`` as a Go duration.

    :param reason: ``MaxAge``, ``Purge`` or ``Remove``
    :ptype reason: str
    :param sequence: the marker's stream sequence
    :ptype sequence: int
    :param subject: the key's subject
    :ptype subject: str
    :return: the message
    :rtype: Msg
    """
    reply = f"$JS.ACK.{_STREAM}.{_OWN}.1.{sequence}.{sequence}.1700000000000000000.0"
    headers = {"Nats-Marker-Reason": reason, "Nats-TTL": "1m0s"}
    return Msg(_client=None, subject=subject, reply=reply, data=b"", headers=headers)  # type: ignore[arg-type]


def _prefixed(key: str, data: bytes, *, sequence: int) -> Msg:
    reply = f"$JS.ACK.{_STREAM}.{_OWN}.1.{sequence}.{sequence}.1700000000000000000.0"
    return Msg(_client=None, subject=f"$KV.{_BUCKET}.snap.{key}", reply=reply, data=data, headers=None)  # type: ignore[arg-type]


class TestAServerMarkerIsARemoval:
    """a key that went by age reaches a watcher as a marker the server placed (``Nats-Marker-Reason``), with no
    ``KV-Operation``. ADR-48 "Retrieving Values": ``MaxAge`` and ``Purge`` read as a purge, ``Remove`` as a delete
    -- never a live key holding an empty value, which is how a watch reading only ``KV-Operation`` took it."""

    @pytest.mark.parametrize("reason", ["MaxAge", "Purge", "Remove", "SomeFutureReason"])
    async def test_watch_key_yields_it_as_deleted(self, reason: str) -> None:
        bucket, _raw, _js, _log = _bucket([[_delivered(b"held", sequence=7), _server_marker(reason, sequence=9)]])

        updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 2), timeout=2)

        assert updates[0] == KvKeyUpdate(key=_KEY, value=b"held", revision=7)
        assert (updates[1].value, updates[1].revision, updates[1].deleted) == (None, 9, True)

    @pytest.mark.parametrize("reason", ["MaxAge", "Purge", "Remove"])
    async def test_watch_prefix_yields_an_expired_key_it_had_yielded_as_deleted(self, reason: str) -> None:
        log: list[str] = []
        raw = _Raw(
            [
                [
                    _prefixed("a", b"held", sequence=1),
                    _server_marker(reason, sequence=5, subject=f"$KV.{_BUCKET}.snap.a"),
                ]
            ],
            log,
        )
        js = _JetStream(log, pending=1)
        bucket = NatsKvBucket(client=_Client(raw, js), full_name=_BUCKET, kv=_ForbiddenKv(), ttl=None)  # type: ignore[arg-type]

        async with aclosing(bucket.watch_prefix(prefix="snap.", heartbeat=_FAST, retry=_FAST)) as watch:
            seen = [await asyncio.wait_for(anext(watch), timeout=2) for _ in range(3)]

        assert seen[0] == KvKeyUpdate(key="snap.a", value=b"held", revision=1)
        assert seen[1] is None
        update = seen[2]
        assert update is not None
        assert (update.key, update.value, update.revision, update.deleted) == ("snap.a", None, 5, True)

    async def test_watch_prefix_drops_a_marker_of_a_key_it_never_yielded_and_still_catches_up(self) -> None:
        """the consumer's first delivery is each key's latest message, a marker among them: counted towards caught
        up, never yielded, as a client's delete marker is."""
        log: list[str] = []
        raw = _Raw(
            [
                [
                    _prefixed("a", b"held", sequence=1),
                    _server_marker("MaxAge", sequence=2, subject=f"$KV.{_BUCKET}.snap.b"),
                    _prefixed("c", b"new", sequence=3),
                ]
            ],
            log,
        )
        js = _JetStream(log, pending=2)
        bucket = NatsKvBucket(client=_Client(raw, js), full_name=_BUCKET, kv=_ForbiddenKv(), ttl=None)  # type: ignore[arg-type]

        async with aclosing(bucket.watch_prefix(prefix="snap.", heartbeat=_FAST, retry=_FAST)) as watch:
            seen = [await asyncio.wait_for(anext(watch), timeout=2) for _ in range(3)]

        assert seen == [
            KvKeyUpdate(key="snap.a", value=b"held", revision=1),
            None,
            KvKeyUpdate(key="snap.c", value=b"new", revision=3),
        ]

    async def test_a_value_written_empty_is_still_a_value(self) -> None:
        """only the headers make a marker: a key written with no bytes and no marker header is live."""
        bucket, _raw, _js, _log = _bucket([[_delivered(b"", sequence=7)]])

        updates = await asyncio.wait_for(_take(bucket.watch_key(key=_KEY, heartbeat=_FAST), 1), timeout=2)

        assert updates == [KvKeyUpdate(key=_KEY, value=b"", revision=7)]
        assert not updates[0].deleted


# parity-exempt: the scripted JetStream context above, each consumer created reporting its own pending count
class _PendingPerConsumer(_JetStream):
    def __init__(self, log: list[str], pendings: list[int]) -> None:
        super().__init__(log)
        self.pendings = list(pendings)

    async def add_consumer(self, stream: str, config: ConsumerConfig) -> object:
        await super().add_consumer(stream, config)
        return _ConsumerInfo(num_pending=self.pendings.pop(0))


class TestAReconnectCatchesTheWatchUp:
    """a consumer acknowledges nothing, so what the server pushed while the connection was down is never sent again,
    and a blip short enough to keep the consumer brings its heartbeats back: the watch would never notice. The
    client's reconnect ends the consumer at once -- no heartbeat waited out, no timer -- and the replacement
    redelivers each key's latest message."""

    async def test_watch_key_hears_the_write_the_blip_lost(self) -> None:
        signal = ReconnectSignal()
        log: list[str] = []
        # the first consumer delivers the value, then nothing: the write of b"4" was pushed while the connection was
        # down, and its heartbeats carry on after it, so nothing but the reconnect says anything was lost
        raw = _Raw([[_delivered(b"3", sequence=7)], [_delivered(b"4", sequence=8)]], log)
        js = _JetStream(log)
        bucket = NatsKvBucket(
            client=_Client(raw, js),  # type: ignore[arg-type]
            full_name=_BUCKET,
            kv=_ForbiddenKv(),  # type: ignore[arg-type]
            ttl=None,
            reconnects=signal,
        )

        # a heartbeat far longer than the test's budget: only the reconnect can replace the consumer
        async with aclosing(bucket.watch_key(key=_KEY, heartbeat=timedelta(seconds=30))) as watch:
            assert await asyncio.wait_for(anext(watch), timeout=2) == KvKeyUpdate(key=_KEY, value=b"3", revision=7)
            signal.reconnected()
            assert await asyncio.wait_for(anext(watch), timeout=2) == KvKeyUpdate(key=_KEY, value=b"4", revision=8)

        assert len(js.creates) == 2
        assert raw.inboxes[0].unsubscribed

    async def test_watch_prefix_hears_a_key_that_went_during_the_blip(self) -> None:
        """the key expired and its marker lapsed while the connection was down: the replacement no longer delivers
        it, and the watch says it went once it has caught up again."""
        signal = ReconnectSignal()
        log: list[str] = []
        raw = _Raw(
            [
                [_prefixed("a", b"1", sequence=1), _prefixed("b", b"2", sequence=2)],
                [_prefixed("a", b"1", sequence=1)],
            ],
            log,
        )
        js = _PendingPerConsumer(log, [2, 1])
        bucket = NatsKvBucket(
            client=_Client(raw, js),  # type: ignore[arg-type]
            full_name=_BUCKET,
            kv=_ForbiddenKv(),  # type: ignore[arg-type]
            ttl=None,
            reconnects=signal,
        )

        async with aclosing(bucket.watch_prefix(prefix="snap.", heartbeat=timedelta(seconds=30))) as watch:
            first = [await asyncio.wait_for(anext(watch), timeout=2) for _ in range(3)]
            signal.reconnected()
            after = [await asyncio.wait_for(anext(watch), timeout=2) for _ in range(2)]

        assert first == [
            KvKeyUpdate(key="snap.a", value=b"1", revision=1),
            KvKeyUpdate(key="snap.b", value=b"2", revision=2),
            None,
        ]
        # a's redelivery is the message already yielded, and is not yielded again
        assert after == [KvKeyUpdate(key="snap.b", value=None, revision=0), None]
        assert len(js.creates) == 2

    async def test_a_reconnect_before_any_watch_ends_nothing(self) -> None:
        """the signal resolves the reconnect it was taken for: a consumer made after it waits for the next one."""
        signal = ReconnectSignal()
        signal.reconnected()
        log: list[str] = []
        js = _JetStream(log)
        bucket = NatsKvBucket(
            client=_Client(_Raw([[_delivered(b"3", sequence=7)]], log), js),  # type: ignore[arg-type]
            full_name=_BUCKET,
            kv=_ForbiddenKv(),  # type: ignore[arg-type]
            ttl=None,
            reconnects=signal,
        )

        updates = await asyncio.wait_for(
            _take(bucket.watch_key(key=_KEY, heartbeat=timedelta(seconds=30)), 1), timeout=2
        )

        assert updates == [KvKeyUpdate(key=_KEY, value=b"3", revision=7)]
        assert len(js.creates) == 1
