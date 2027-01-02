"""Integration test: a ReplayGuard refuses a replay across a wipe of its memory-backed bucket.

Against a real broker, because the property under test is one no double can witness: after one
connection's self-heal recreates a wiped stream, every OTHER connection's bucket handle keeps
working against the new, empty stream without raising. The nonce that would have refused the
replay is gone, and the guard never saw an error. Only the stream's server-side creation time,
read after the write, still tells it the truth.

Two ``NatsClient.connect()`` connections stand in for two replicas. Uses the session-scoped
``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from nats.js.errors import NotFoundError

from threetears.core.coordination import ReplayGuard
from threetears.core.coordination.replay_guard import CLOCK_DRIFT_ALLOWANCE
from threetears.nats import NatsClient, set_default_namespace

pytestmark = pytest.mark.integration

_NAMESPACE = "replaywipe"
_BUCKET = "wipe_nonces"
# a zero-leeway verifier, like the tool pod's; the guard's refusal reach is then the drift allowance.
_TOLERANCE = timedelta(0)
_REACH = _TOLERANCE + CLOCK_DRIFT_ALLOWANCE


async def test_date_created_is_server_time_and_moves_forward_on_recreate(nats_container: str) -> None:
    set_default_namespace(_NAMESPACE)
    async with await NatsClient.connect(
        nats_url=nats_container, nats_subject_namespace=_NAMESPACE, client_name="created-probe"
    ) as nc:
        bucket = await nc.kv_bucket(name="created_probe", ttl=timedelta(seconds=60))
        first = await bucket.date_created()
        assert first.tzinfo is not None
        await bucket.put(key="k", value=b"v")
        assert await bucket.date_created() == first  # a write does not move it

        await nc.jetstream_context().delete_stream(f"KV_{bucket.name}")
        # the read self-heals like every other operation, and describes the recreated stream.
        second = await bucket.date_created()
        assert second > first


async def test_date_begun_is_the_first_message_s_time_while_the_bucket_holds_it(nats_container: str) -> None:
    """what tells an emptied bucket from one that was never lost, when its creation time does not."""
    set_default_namespace(_NAMESPACE)
    async with await NatsClient.connect(
        nats_url=nats_container, nats_subject_namespace=_NAMESPACE, client_name="begun-probe"
    ) as nc:
        bucket = await nc.ensure_kv_bucket(name="begun_probe", ttl=timedelta(seconds=2), max_bytes=65536)
        created = await bucket.date_created()
        await asyncio.sleep(0.5)
        assert await bucket.date_begun() > created  # nothing was written yet: it vouches for nothing
        await bucket.create(key="first", value=b"1")
        begun = await bucket.date_begun()
        assert created + timedelta(seconds=0.5) <= begun
        await bucket.create(key="second", value=b"1")
        assert await bucket.date_begun() == begun
        async with asyncio.timeout(20):
            while await bucket.date_begun() != created:  # the first message expired
                await asyncio.sleep(0.2)
        await nc.jetstream_context().delete_stream(f"KV_{bucket.name}")
        assert await bucket.date_begun() > begun


async def test_a_replay_through_a_handle_that_never_saw_the_wipe_is_refused(nats_container: str) -> None:
    set_default_namespace(_NAMESPACE)
    async with (
        await NatsClient.connect(
            nats_url=nats_container, nats_subject_namespace=_NAMESPACE, client_name="replica-a"
        ) as a,
        await NatsClient.connect(
            nats_url=nats_container, nats_subject_namespace=_NAMESPACE, client_name="replica-b"
        ) as b,
    ):
        guard_a = ReplayGuard(a, bucket_name=_BUCKET, ttl_seconds=120, verifier_future_tolerance=_TOLERANCE)
        guard_b = ReplayGuard(b, bucket_name=_BUCKET, ttl_seconds=120, verifier_future_tolerance=_TOLERANCE)

        # replica A admits a proof on a bucket that already existed well before it was issued. the
        # proof is stamped "now": an issue time leading the clock by more than the verifier's
        # tolerance breaks the guard's contract, and would -- correctly -- be admitted after a wipe.
        bucket_a = await a.kv_bucket(name=_BUCKET, ttl=timedelta(seconds=120))
        await guard_a.bind()  # as a service does at its start
        await asyncio.sleep((_REACH + timedelta(milliseconds=500)).total_seconds())
        issued_at = datetime.now(UTC)
        assert issued_at >= (await bucket_a.date_created()) + _REACH
        assert await guard_a.record_unique("proof-1", issued_at=issued_at) is True
        assert await guard_a.record_unique("proof-1", issued_at=issued_at) is False  # plain replay

        # the broker loses the stream. replica B heals it first, recording something else.
        await a.jetstream_context().delete_stream(f"KV_{bucket_a.name}")
        bucket_b = await b.kv_bucket(name=_BUCKET, ttl=timedelta(seconds=120))
        recreated = datetime.now(UTC) + timedelta(seconds=10)
        assert await guard_b.record_unique("other", issued_at=recreated) is True

        # replica A's handle never raised: the nonce write lands in the new empty stream. the
        # replay is refused anyway, because the proof predates that stream.
        assert await guard_a.record_unique("proof-1", issued_at=issued_at) is False

        # a proof issued after the new stream exists, beyond the reach, is admitted on either replica.
        after = (await bucket_b.date_created()) + _REACH + timedelta(seconds=1)
        assert await guard_a.record_unique("proof-2", issued_at=after) is True


async def test_a_guard_bound_at_start_admits_what_an_unbound_one_refuses(nats_container: str) -> None:
    # two services come up on a broker whose buckets are gone. One binds its guard at start; the
    # other leaves the open to its first request. The first request reaches both once the reach has
    # passed, carrying an artifact issued after both were up. With no anchor both apply the
    # watermark, so the only difference between them is when each bucket was created.
    set_default_namespace(_NAMESPACE)
    suffix = uuid4().hex
    async with await NatsClient.connect(
        nats_url=nats_container, nats_subject_namespace=_NAMESPACE, client_name="bind-at-start"
    ) as nc:
        bound = ReplayGuard(nc, bucket_name=f"bound_{suffix}", ttl_seconds=120, verifier_future_tolerance=_TOLERANCE)
        unbound = ReplayGuard(
            nc, bucket_name=f"unbound_{suffix}", ttl_seconds=120, verifier_future_tolerance=_TOLERANCE
        )

        await bound.bind()
        await bound.bind()  # idempotent against the real client too
        # the client caches bucket handles by name, so this reads the stream bind created without
        # creating one: a bind-only open raises on an absent bucket.
        handle = await nc.kv_bucket(name=f"bound_{suffix}", ttl=timedelta(seconds=120), create_if_missing=False)
        started = await handle.date_created()

        await asyncio.sleep((_REACH + timedelta(milliseconds=500)).total_seconds())
        issued_at = datetime.now(UTC)
        assert issued_at >= started + _REACH

        assert await bound.record_unique("first-request", issued_at=issued_at) is True
        # the unbound guard creates its bucket now, at first use, so the same fresh artifact is
        # inside its watermark -- the refusal a service pays when nothing bound it at start.
        assert await unbound.record_unique("first-request", issued_at=issued_at) is False


async def test_a_reconnect_recreates_a_bucket_lost_under_a_running_guard(nats_container: str) -> None:
    # the stream is deleted under a bound guard, as a broker restart would, and the connection
    # then reconnects. The guard's hook recreates the stream as the connection comes back, before
    # any artifact arrives -- so the next one is measured against the reconnect, not against itself.
    set_default_namespace(_NAMESPACE)
    async with await NatsClient.connect(
        nats_url=nats_container, nats_subject_namespace=_NAMESPACE, client_name="rebind-on-reconnect"
    ) as nc:
        bucket_name = f"rebind_{uuid4().hex}"
        guard = ReplayGuard(nc, bucket_name=bucket_name, ttl_seconds=120, verifier_future_tolerance=_TOLERANCE)
        await guard.bind()
        handle = await nc.kv_bucket(name=bucket_name, ttl=timedelta(seconds=120), create_if_missing=False)
        stream = f"KV_{handle.name}"
        js = nc.jetstream_context()
        await js.delete_stream(stream)

        await nc.reconnect()

        deadline = asyncio.get_running_loop().time() + 15.0
        info = None
        while info is None and asyncio.get_running_loop().time() < deadline:
            try:
                info = await js.stream_info(stream)
            except NotFoundError:  # absent until the hook recreates it; the deadline bounds the wait
                await asyncio.sleep(0.05)
        assert info is not None, "the reconnect hook did not recreate the stream"
