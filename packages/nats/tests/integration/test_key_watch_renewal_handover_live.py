"""Integration: a key watch rides a credential renewal on its own consumer, with no moment unwatched.

A renewal opens a successor connection and retires the old one once its hold is over
(:meth:`threetears.nats.NatsClient.renew_connection`). A key watch's consumer pushes to an inbox subscribed on a
connection, so a watch left on the old connection hears nothing from the moment that connection drains until it
notices the close -- which nats-py reports only when the wait for the next frame runs out, up to three heartbeats
later (scriob on 0.74.0: about 14 s with the default 5 s heartbeat, five watches a pod, at every renewal). The
renewal moves each watch's inbox onto the successor before the old connection drains, so the consumer never
stops having a listener, and every write reaches the watcher once, in order.

What a double cannot show: that the server delivers a push consumer's messages to an inbox subscribed on two
connections at once, that the consumer's own delivery numbers tell the copies apart, and that a write landing at
any moment of a real handover reaches the watcher exactly once. And for the path that still replaces a consumer
(one lost any other way than a renewal): that its replacement redelivers the key's latest message, which the
watch does not yield twice.

Uses the session-scoped ``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import timedelta
from typing import Any

import nats.aio.client
import pytest

from threetears.nats import NatsClient, NatsKvBucket, set_default_namespace
from threetears.nats.kv_watch import KvKeyUpdate
from threetears.nats.subject_permissions import kv_stream_name

from .nats_support import until

pytestmark = pytest.mark.integration

_KEY = "watched"
#: how long the replaced connection is held, its subscriptions' old halves first and the connection after them
_RETIRE_AFTER = timedelta(seconds=0.5)
#: the watch's heartbeat. A watch left on the retired connection notices only after three of these go missing, so
#: a write after the retirement would wait out that silence; every bound below is far shorter than it
_HEARTBEAT = timedelta(seconds=3)
#: a write after the old connection closed arrives within this when the watch is on the successor -- it is a
#: round trip -- and a watch still on the old connection waits out the silence (9 s) instead
_PROMPT = 4.0
#: the failure-only bound on everything else
_WAIT = 20.0
#: how often the writer writes while a renewal runs
_WRITE_EVERY = 0.02


class _Watcher:
    """runs one ``watch_key`` in the background and keeps every update it yields.

    :param bucket: the bucket watched
    :ptype bucket: NatsKvBucket
    :param heartbeat: the watch's heartbeat
    :ptype heartbeat: timedelta
    """

    def __init__(self, bucket: NatsKvBucket, *, heartbeat: timedelta) -> None:
        self.seen: list[KvKeyUpdate] = []
        self._bucket = bucket
        self._heartbeat = heartbeat
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        async with aclosing(self._bucket.watch_key(key=_KEY, heartbeat=self._heartbeat)) as updates:
            async for update in updates:
                self.seen.append(update)

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="watcher")

    def values(self) -> list[bytes | None]:
        return [update.value for update in self.seen]

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        # bounded: a watch that took its cancellation for a closed connection would otherwise run on forever
        await asyncio.wait({self._task}, timeout=_WAIT)
        assert self._task.done(), "the watch did not end when it was cancelled"
        with contextlib.suppress(asyncio.CancelledError):
            await self._task


@contextlib.asynccontextmanager
async def _pod_and_writer(nats_url: str) -> AsyncIterator[tuple[NatsClient, NatsKvBucket, NatsKvBucket, list[float]]]:
    """a pod whose connection is renewed, the bucket it watches, a writer's handle on the same bucket, and the times
    the pod opened each of its connections.

    :param nats_url: the server
    :ptype nats_url: str
    :return: the pod, its bucket, the writer's bucket and the open times, yielded
    :rtype: AsyncIterator[tuple[NatsClient, NatsKvBucket, NatsKvBucket, list[float]]]
    """
    namespace = f"kwr{uuid.uuid4().hex[:6]}"
    set_default_namespace(namespace)
    opened: list[float] = []

    async def _establish(servers: list[str], options: dict[str, object], url: str) -> Any:
        connection = nats.aio.client.Client()
        await connection.connect(servers, **options)  # type: ignore[arg-type]
        opened.append(time.monotonic())
        return connection

    async with (
        await NatsClient.connect(
            nats_url=nats_url,
            nats_subject_namespace=namespace,
            client_name="watch-renewal-pod",
            establish_connection=_establish,
        ) as pod,
        await NatsClient.connect(
            nats_url=nats_url, nats_subject_namespace=namespace, client_name="watch-renewal-writer"
        ) as writer,
    ):
        writer_bucket = await writer.kv_bucket(name="acl")
        pod_bucket = await pod.kv_bucket(name="acl")
        yield pod, pod_bucket, writer_bucket, opened


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """the WARNING-and-above lines this package logged.

    :param caplog: the capture
    :ptype caplog: pytest.LogCaptureFixture
    :return: their messages
    :rtype: list[str]
    """
    return [
        f"{record.name}: {record.getMessage()}"
        for record in caplog.records
        if record.name.startswith("threetears.nats") and record.levelno >= logging.WARNING
    ]


async def test_a_renewal_leaves_the_watch_no_moment_unwatched_and_warns_of_nothing(
    nats_container: str, caplog: pytest.LogCaptureFixture
) -> None:
    """a write made as soon as the replaced connection is closed arrives at once, and the handover logs no
    WARNING. Before the move the watch sat on the closed connection until its silence ran out (three heartbeats),
    and then its unsubscribe on that connection raised "nats: connection closed" into a contained WARNING."""
    caplog.set_level(logging.INFO, logger="threetears.nats")
    async with _pod_and_writer(nats_container) as (pod, pod_bucket, writer_bucket, _opened):
        await writer_bucket.put(key=_KEY, value=b"before")
        watcher = _Watcher(pod_bucket, heartbeat=_HEARTBEAT)
        watcher.start()
        try:
            await until(lambda: watcher.values() == [b"before"], within=_WAIT, what="the watch's first value")
            replaced = pod.raw

            await pod.renew_connection(retire_after=_RETIRE_AFTER)
            await until(lambda: replaced.is_closed, within=_WAIT, what="the replaced connection's retirement")
            await writer_bucket.put(key=_KEY, value=b"after-retirement")

            await until(
                lambda: b"after-retirement" in watcher.values(),
                within=_PROMPT,
                what="a write made once the replaced connection closed reaching the watch at once",
            )
        finally:
            await watcher.stop()
        # before the clients shut down, whose own disconnect is logged at WARNING
        warned = _warnings(caplog)

    assert watcher.values() == [b"before", b"after-retirement"]
    assert not warned, warned
    # positive control: the capture hears this package, so the absence of a WARNING is evidence
    assert "NATS connection handed over to a successor" in caplog.text


async def test_every_write_across_a_renewal_arrives_once_and_in_order(
    nats_container: str, caplog: pytest.LogCaptureFixture
) -> None:
    """a writer writes every few milliseconds from before the renewal until after the old connection closed --
    so writes land while the successor connects, while both connections hold the inbox, while the old one is
    held, drained and closed -- and the watcher hears each of them exactly once, in the order written."""
    caplog.set_level(logging.INFO, logger="threetears.nats")
    async with _pod_and_writer(nats_container) as (pod, pod_bucket, writer_bucket, opened):
        await writer_bucket.put(key=_KEY, value=b"start")
        watcher = _Watcher(pod_bucket, heartbeat=_HEARTBEAT)
        watcher.start()
        written: list[bytes] = []
        written_at: list[float] = []
        stop = asyncio.Event()

        async def _write() -> None:
            for index in itertools.count():
                if stop.is_set():
                    return
                value = f"w-{index}".encode()
                await writer_bucket.put(key=_KEY, value=value)
                written.append(value)
                written_at.append(time.monotonic())
                await asyncio.sleep(_WRITE_EVERY)

        writing: asyncio.Task[None] | None = None
        try:
            await until(lambda: watcher.values() == [b"start"], within=_WAIT, what="the watch's first value")
            replaced = pod.raw
            writing = asyncio.create_task(_write(), name="writer")
            await until(lambda: len(written) >= 10, within=_WAIT, what="writes before the renewal")

            await pod.renew_connection(retire_after=_RETIRE_AFTER)
            await until(lambda: replaced.is_closed, within=_WAIT, what="the replaced connection's retirement")
            closed_at = time.monotonic()
            await asyncio.sleep(0.5)
            stop.set()
            await writing
            last = written[-1]
            await until(lambda: last in watcher.values(), within=_WAIT, what="the last write reaching the watch")
        finally:
            stop.set()
            if writing is not None and not writing.done():
                await writing
            await watcher.stop()
        warned = _warnings(caplog)

    successor_opened = opened[1]
    during = [at for at in written_at if successor_opened <= at <= closed_at]
    assert during, "no write landed between the successor's connect and the old connection's close"
    heard = watcher.values()[1:]
    missing = [value for value in written if value not in heard]
    doubled = sorted({value for value in heard if value is not None and heard.count(value) > 1})
    assert not missing, f"{len(missing)} of {len(written)} writes never reached the watch: {missing[:5]}"
    assert not doubled, f"writes the watch heard more than once: {doubled[:5]}"
    assert heard == written, "the watch heard the writes out of order"
    revisions = [update.revision for update in watcher.seen]
    assert revisions == sorted(set(revisions)), "a revision was yielded twice or out of order"
    assert not warned, warned


async def test_a_write_just_before_a_renewal_is_neither_lost_nor_doubled(
    nats_container: str, caplog: pytest.LogCaptureFixture
) -> None:
    """a write the renewal begins straight after -- the watch has not yet been handed it -- reaches the watch
    once: the consumer may push it to the old inbox alone, or to both once the successor's holds it too."""
    caplog.set_level(logging.INFO, logger="threetears.nats")
    async with _pod_and_writer(nats_container) as (pod, pod_bucket, writer_bucket, _opened):
        await writer_bucket.put(key=_KEY, value=b"first")
        watcher = _Watcher(pod_bucket, heartbeat=_HEARTBEAT)
        watcher.start()
        try:
            await until(lambda: watcher.values() == [b"first"], within=_WAIT, what="the watch's first value")
            replaced = pod.raw

            await writer_bucket.put(key=_KEY, value=b"just-before")
            await pod.renew_connection(retire_after=_RETIRE_AFTER)
            await until(lambda: replaced.is_closed, within=_WAIT, what="the replaced connection's retirement")
            await writer_bucket.put(key=_KEY, value=b"after")
            await until(lambda: b"after" in watcher.values(), within=_WAIT, what="the write after the renewal")
            # room for a late copy of either write to show up as a double
            await asyncio.sleep(0.5)
        finally:
            await watcher.stop()
        warned = _warnings(caplog)

    assert watcher.values() == [b"first", b"just-before", b"after"]
    assert not warned, warned


async def test_a_consumer_lost_another_way_is_replaced_by_one_that_redelivers_the_latest_value_once(
    nats_container: str, caplog: pytest.LogCaptureFixture
) -> None:
    """the fallback a renewal no longer needs, for a consumer lost any other way (here the server deleted it): the
    watch replaces it, and the replacement's first delivery is the key's latest message -- the one the watch
    already yielded, which it does not yield again. A write made with no consumer on the key is the latest
    message the next replacement delivers: it arrives, once.

    The watch's contract is the key's latest message, then every later one (``watch_key``): a replacement
    delivers the latest at its create, so writes made while no consumer existed reach the watch as the last of
    them, not each."""
    caplog.set_level(logging.INFO, logger="threetears.nats")
    heartbeat = timedelta(seconds=0.5)
    async with _pod_and_writer(nats_container) as (pod, pod_bucket, writer_bucket, _opened):
        await writer_bucket.put(key=_KEY, value=b"v0")
        stream = kv_stream_name(pod_bucket.name)
        js = pod.jetstream_context()

        async def _watch_consumers() -> list[str]:
            return [info.name for info in await js.consumers_info(stream) if info.name.startswith("kw_")]

        async def _replaced(gone: str) -> bool:
            names = await _watch_consumers()
            return bool(names) and gone not in names

        watcher = _Watcher(pod_bucket, heartbeat=heartbeat)
        watcher.start()
        try:
            await until(lambda: watcher.values() == [b"v0"], within=_WAIT, what="the watch's first value")
            (first,) = await _watch_consumers()

            await js.delete_consumer(stream, first)
            await until(lambda: _replaced(first), within=_WAIT, what="the deleted consumer's replacement")
            (second,) = await _watch_consumers()
            # the replacement delivered the key's latest message: its own first delivery
            await until(
                lambda: _delivered(js, stream, second, at_least=1),
                within=_WAIT,
                what="the replacement's redelivery of the latest message",
            )
            await asyncio.sleep(0.3)
            assert watcher.values() == [b"v0"], "the redelivered latest message was yielded again"

            await js.delete_consumer(stream, second)
            await writer_bucket.put(key=_KEY, value=b"v1")
            await until(lambda: b"v1" in watcher.values(), within=_WAIT, what="the write made with no consumer")
            await asyncio.sleep(0.3)
        finally:
            await watcher.stop()

    assert watcher.values() == [b"v0", b"v1"]
    revisions = [update.revision for update in watcher.seen]
    assert revisions == sorted(set(revisions))
    assert "replacing it" in caplog.text


async def _delivered(js: Any, stream: str, consumer: str, *, at_least: int) -> bool:
    """whether ``consumer`` has delivered at least ``at_least`` messages.

    :param js: a JetStream context
    :ptype js: Any
    :param stream: the consumer's stream
    :ptype stream: str
    :param consumer: the consumer's name
    :ptype consumer: str
    :param at_least: how many
    :ptype at_least: int
    :return: whether it has
    :rtype: bool
    """
    info = await js.consumer_info(stream, consumer)
    return int(info.delivered.consumer_seq or 0) >= at_least
