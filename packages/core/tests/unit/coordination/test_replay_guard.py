"""tests for :class:`ReplayGuard`: shared, fail-closed single-use nonce protection.

The contract this pins:

- a fresh nonce records and returns True; the SAME nonce again returns False (replay);
- the cache is SHARED, not per-process: a nonce recorded by one guard instance is a replay for
  another instance over the same bucket (an in-process set would miss the cross-replica replay);
- it is FAIL-CLOSED: a KV transport failure propagates (never silently answers "fresh");
- a WIPED bucket fails closed too: an artifact issued before the bucket's current creation time,
  plus the verifier's future tolerance and the host drift allowance, is refused even though its
  nonce is not recorded;
- a guard refuses to serve a verifier whose future tolerance it was not sized for;
- the bucket is memory-backed and opened with the accept-window TTL so nonces self-expire;
- ``bind`` opens the bucket once, however many callers race it, and a service that binds at start
  moves the bucket's creation time -- and so the watermark -- to before anything it serves;
- construction rejects a non-positive TTL and a negative tolerance; a naive issue time raises.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from threetears.core.coordination import ReplayGuard
from threetears.core.coordination import replay_guard as replay_guard_module
from threetears.core.coordination.replay_anchor import ReplayAnchor
from threetears.core.coordination.replay_guard import CLOCK_DRIFT_ALLOWANCE
from threetears.core.security import ISSUE_TIME_FUTURE_TOLERANCE
from threetears.core.testing import kv as fake_kv_module
from threetears.nats import KvBucketNotFoundError, KvError
from threetears.nats.kv import KvBucketLike, KvDeclaringClient

from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient

_SKEW = timedelta(seconds=60)
# how far past a bucket's creation time the guard refuses, for a guard built with _SKEW.
_REACH = _SKEW + CLOCK_DRIFT_ALLOWANCE


def _later() -> datetime:
    """an issue time comfortably after any bucket the fake created during this test.

    :return: now plus twice the refusal reach
    :rtype: datetime
    """
    return datetime.now(UTC) + 2 * _REACH


def _unchecked(fn: Callable[..., object]) -> Callable[..., object]:
    """call ``fn`` with what the checker refuses, on purpose: the call is the refusal under test."""
    return fn


async def _handed_out(bind: Callable[[], Awaitable[object]]) -> object:
    """what ``bind`` hands its caller: the test is that it is nothing."""
    return await bind()


def _guard(client: KvDeclaringClient, *, bucket_name: str = "pop_nonces", ttl_seconds: int = 120) -> ReplayGuard:
    """build a guard sized for the test verifier's future tolerance.

    :param client: the KV-declaring client double
    :ptype client: KvDeclaringClient
    :param bucket_name: bucket suffix
    :ptype bucket_name: str
    :param ttl_seconds: nonce TTL
    :ptype ttl_seconds: int
    :return: the guard
    :rtype: ReplayGuard
    """
    return ReplayGuard(client, bucket_name=bucket_name, ttl_seconds=ttl_seconds, verifier_future_tolerance=_SKEW)


@pytest.fixture
def client() -> FakeNatsClient:
    return FakeNatsClient()


class TestReplayGuard:
    @pytest.mark.asyncio
    async def test_fresh_nonce_is_recorded(self, client: FakeNatsClient) -> None:
        assert await _guard(client).record_unique("nonce-1", issued_at=_later()) is True

    @pytest.mark.asyncio
    async def test_same_nonce_twice_is_replay(self, client: FakeNatsClient) -> None:
        guard = _guard(client)
        assert await guard.record_unique("n", issued_at=_later()) is True
        assert await guard.record_unique("n", issued_at=_later()) is False

    @pytest.mark.asyncio
    async def test_distinct_nonces_each_fresh(self, client: FakeNatsClient) -> None:
        guard = _guard(client)
        assert await guard.record_unique("a", issued_at=_later()) is True
        assert await guard.record_unique("b", issued_at=_later()) is True

    @pytest.mark.asyncio
    async def test_replay_detected_across_instances_sharing_a_bucket(self, client: FakeNatsClient) -> None:
        # two guards == two replica processes against the SAME shared bucket; a nonce recorded by
        # one must be a replay for the other. an in-process set could never catch this.
        g1 = _guard(client, bucket_name="shared")
        g2 = _guard(client, bucket_name="shared")
        assert await g1.record_unique("x", issued_at=_later()) is True
        assert await g2.record_unique("x", issued_at=_later()) is False

    @pytest.mark.asyncio
    async def test_hashed_keys_keep_similar_nonces_distinct(self, client: FakeNatsClient) -> None:
        guard = _guard(client, bucket_name="b")
        assert await guard.record_unique("nonce-1", issued_at=_later()) is True
        assert await guard.record_unique("nonce-2", issued_at=_later()) is True
        assert await guard.record_unique("nonce-1", issued_at=_later()) is False  # the first is now a replay

    @pytest.mark.asyncio
    async def test_transport_failure_propagates_fail_closed(self) -> None:
        bucket = AsyncMock()
        bucket.create = AsyncMock(side_effect=KvError("kv down"))
        failing_client = AsyncMock()
        failing_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = _guard(failing_client, bucket_name="b")
        with pytest.raises(KvError):
            await guard.record_unique("x", issued_at=_later())

    @pytest.mark.asyncio
    async def test_a_create_refused_over_a_key_nobody_holds_is_no_replay(self) -> None:
        """what a bucket whose servers have no quorum answers: the sender is told to try again, not that it was used."""
        bucket = AsyncMock()
        bucket.create = AsyncMock(return_value=None)
        bucket.get = AsyncMock(return_value=None)
        client = MagicMock()
        client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        with pytest.raises(KvError, match="cannot tell"):
            await _guard(client).record_unique("n", issued_at=_later())

    @pytest.mark.asyncio
    async def test_creation_time_read_failure_propagates_fail_closed(self) -> None:
        # the nonce was recorded, but without the creation time the guard cannot rule out a wipe:
        # that must deny, never admit.
        bucket = AsyncMock()
        bucket.create = AsyncMock(return_value=1)
        bucket.date_created = AsyncMock(side_effect=KvError("no creation time"))
        failing_client = AsyncMock()
        failing_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = _guard(failing_client, bucket_name="b")
        with pytest.raises(KvError):
            await guard.record_unique("x", issued_at=_later())

    @pytest.mark.asyncio
    async def test_bucket_opened_memory_backed_with_the_accept_window_ttl(self) -> None:
        bucket = AsyncMock()
        bucket.create = AsyncMock(return_value=1)
        bucket.date_created = AsyncMock(return_value=datetime.now(UTC))
        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = _guard(spy_client, bucket_name="b", ttl_seconds=90)
        await guard.record_unique("x", issued_at=_later())
        kwargs = spy_client.ensure_kv_bucket.call_args.kwargs
        assert kwargs["ttl"] == timedelta(seconds=90)
        # NATS is L2 and memory-only; a wipe is detected by the creation-time check, not survived.
        # Declared as its OWNER, so a bucket left on file storage is recreated on memory.
        assert (kwargs["storage"], kwargs["owns_bucket"], kwargs["drop_file_storage"]) == ("memory", True, True)

    @pytest.mark.asyncio
    async def test_bucket_bound_once_across_calls(self) -> None:
        bucket = AsyncMock()
        bucket.create = AsyncMock(return_value=1)
        bucket.date_created = AsyncMock(return_value=datetime.now(UTC))
        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = _guard(spy_client, bucket_name="b")
        await guard.record_unique("a", issued_at=_later())
        await guard.record_unique("b", issued_at=_later())
        spy_client.ensure_kv_bucket.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_replay_is_refused_without_reading_the_creation_time(self) -> None:
        # a present nonce is already a refusal; paying a second round trip for it is waste.
        bucket = AsyncMock()
        bucket.create = AsyncMock(return_value=None)
        bucket.date_created = AsyncMock(return_value=datetime.now(UTC))
        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = _guard(spy_client, bucket_name="b")
        assert await guard.record_unique("x", issued_at=_later()) is False
        bucket.date_created.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_concurrent_record_of_same_nonce_has_one_winner(self, client: FakeNatsClient) -> None:
        # CAS create-if-absent guarantees exactly one "fresh" even when the same nonce is recorded
        # concurrently -- e.g. a replay racing the original.
        guard = _guard(client, bucket_name="race")
        issued_at = _later()
        results = await asyncio.gather(*[guard.record_unique("dup", issued_at=issued_at) for _ in range(8)])
        assert results.count(True) == 1
        assert results.count(False) == 7

    def test_non_positive_ttl_rejected(self) -> None:
        with pytest.raises(ValueError):
            ReplayGuard(MagicMock(), bucket_name="b", ttl_seconds=0, verifier_future_tolerance=_SKEW)
        with pytest.raises(ValueError):
            ReplayGuard(MagicMock(), bucket_name="b", ttl_seconds=-5, verifier_future_tolerance=_SKEW)

    def test_negative_verifier_future_tolerance_rejected(self) -> None:
        with pytest.raises(ValueError):
            ReplayGuard(MagicMock(), bucket_name="b", ttl_seconds=60, verifier_future_tolerance=timedelta(seconds=-1))


class TestRequireCovers:
    """a guard refuses to serve a verifier that accepts issue times further ahead than it expects."""

    def test_a_verifier_within_the_sized_tolerance_is_served(self) -> None:
        guard = ReplayGuard(MagicMock(), bucket_name="b", ttl_seconds=60, verifier_future_tolerance=_SKEW)
        guard.require_covers(_SKEW)
        guard.require_covers(timedelta(0))
        assert guard.verifier_future_tolerance == _SKEW

    def test_a_verifier_with_a_wider_tolerance_is_refused(self) -> None:
        # the widened leeway would let a replay stamped at that edge past the wipe check; it must
        # fail where the verifier is wired, naming the fix.
        guard = ReplayGuard(MagicMock(), bucket_name="b", ttl_seconds=60, verifier_future_tolerance=_SKEW)
        with pytest.raises(ValueError, match="verifier_future_tolerance"):
            guard.require_covers(_SKEW + timedelta(seconds=1))

    @pytest.mark.asyncio
    async def test_naive_issued_at_rejected(self, client: FakeNatsClient) -> None:
        with pytest.raises(ValueError):
            await _guard(client).record_unique("x", issued_at=datetime.now())  # noqa: DTZ005 - the naive value is the case under test


class TestReplayGuardAfterAWipe:
    """a wiped bucket must not become a window in which a spent artifact is fresh again."""

    @pytest.mark.asyncio
    async def test_unseen_artifact_issued_before_the_wipe_is_refused(self, client: FakeNatsClient) -> None:
        # the guard cannot tell a never-seen artifact from one whose record the wipe erased, so
        # anything issued before the bucket's creation time is refused.
        bucket = await client.kv_bucket(name="pop_nonces")
        issued_at = datetime.now(UTC)
        bucket.wipe(date_created=issued_at + timedelta(seconds=1))
        assert await _guard(client).record_unique("unseen", issued_at=issued_at) is False

    @pytest.mark.asyncio
    async def test_a_replay_of_an_admitted_artifact_is_refused_across_a_wipe(self, client: FakeNatsClient) -> None:
        # the realistic sequence: the bucket exists, a proof is admitted, the broker restarts, and
        # the SAME proof is presented again through a handle that never saw an error.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        guard = _guard(client)
        issued_at = created + 2 * _REACH
        assert await guard.record_unique("proof-1", issued_at=issued_at) is True
        bucket.wipe(date_created=issued_at + timedelta(seconds=30))
        assert await guard.record_unique("proof-1", issued_at=issued_at) is False

    @pytest.mark.asyncio
    async def test_artifact_within_the_tolerance_of_the_wipe_is_refused(self, client: FakeNatsClient) -> None:
        # an issue time just after the creation time could still be a replay stamped by a clock
        # running ahead; inside the verifier's tolerance it must be refused.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        guard = _guard(client)
        assert await guard.record_unique("n", issued_at=created + _SKEW - timedelta(seconds=1)) is False

    @pytest.mark.asyncio
    async def test_artifact_within_the_drift_allowance_past_the_tolerance_is_refused(
        self, client: FakeNatsClient
    ) -> None:
        # the creation time is the broker's clock and the tolerance is the verifier's; the drift
        # between them is covered too, so an issue time at the bare tolerance is still refused.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        guard = _guard(client)
        assert await guard.record_unique("n", issued_at=created + _SKEW) is False
        assert await guard.record_unique("m", issued_at=created + _REACH - timedelta(seconds=1)) is False

    @pytest.mark.asyncio
    async def test_artifact_issued_after_the_full_reach_is_fresh(self, client: FakeNatsClient) -> None:
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        guard = _guard(client)
        assert await guard.record_unique("n", issued_at=created + _REACH) is True

    @pytest.mark.asyncio
    async def test_a_refused_artifact_stays_refused(self, client: FakeNatsClient) -> None:
        # the refusal records the nonce, so presenting the same artifact later -- once the reach
        # has passed -- is a plain replay, not a second chance.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        guard = _guard(client)
        stamped = created + timedelta(seconds=1)
        assert await guard.record_unique("n", issued_at=stamped) is False
        assert await guard.record_unique("n", issued_at=created + 2 * _REACH) is False


class TestAPlatformSizedGuardAfterABrokerRestart:
    """a guard sized for the platform's future tolerance refuses for ten seconds after a wipe, not 65.

    Every proof verifier accepts an issue time at most
    :data:`~threetears.core.security.ISSUE_TIME_FUTURE_TOLERANCE` ahead of its clock, so that is
    what its guard is sized for, and the reach after a wipe is that plus the drift allowance.
    """

    @staticmethod
    async def _restarted(client: FakeNatsClient) -> tuple[ReplayGuard, datetime]:
        """a bound, platform-sized guard whose broker has just restarted under it.

        :param client: the KV double
        :ptype client: FakeNatsClient
        :return: the guard, and the creation time of the bucket the restart left it
        :rtype: tuple[ReplayGuard, datetime]
        """
        guard = ReplayGuard(
            client,
            bucket_name="pop_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=ISSUE_TIME_FUTURE_TOLERANCE,
        )
        await guard.bind()
        assert await guard.record_unique("before-the-restart", issued_at=_later()) is True
        await client.restart_broker()
        bucket = await client.kv_bucket(name="pop_nonces")
        return guard, await bucket.date_created()

    def test_the_reach_is_ten_seconds(self) -> None:
        assert ISSUE_TIME_FUTURE_TOLERANCE + CLOCK_DRIFT_ALLOWANCE == timedelta(seconds=10)

    @pytest.mark.asyncio
    async def test_an_artifact_issued_inside_ten_seconds_of_the_restart_is_refused(
        self, client: FakeNatsClient
    ) -> None:
        guard, created = await self._restarted(client)
        assert await guard.record_unique("at-0", issued_at=created) is False
        assert await guard.record_unique("at-6", issued_at=created + timedelta(seconds=6)) is False
        assert await guard.record_unique("at-9", issued_at=created + timedelta(seconds=9)) is False

    @pytest.mark.asyncio
    async def test_an_artifact_issued_ten_seconds_after_the_restart_is_accepted(self, client: FakeNatsClient) -> None:
        # with the old sixty-second tolerance this was refused, and so was everything up to 65s.
        guard, created = await self._restarted(client)
        assert await guard.record_unique("at-10", issued_at=created + timedelta(seconds=10)) is True
        assert await guard.record_unique("at-30", issued_at=created + timedelta(seconds=30)) is True

    @pytest.mark.asyncio
    async def test_a_replay_of_what_was_admitted_before_the_restart_is_still_refused(
        self, client: FakeNatsClient
    ) -> None:
        # the shorter reach is sound only because the verifier refuses an issue time more than the
        # tolerance ahead: a proof admitted before the wipe was issued no later than the
        # verifier's clock plus the tolerance, which is inside the reach of any later creation.
        guard = ReplayGuard(
            client,
            bucket_name="pop_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=ISSUE_TIME_FUTURE_TOLERANCE,
        )
        bucket = await client.kv_bucket(name="pop_nonces")
        accepted_at = datetime.now(UTC)
        bucket.wipe(date_created=accepted_at - timedelta(hours=1))
        latest_admissible = accepted_at + ISSUE_TIME_FUTURE_TOLERANCE
        assert await guard.record_unique("edge", issued_at=latest_admissible) is True
        # the broker restarts the instant after, with its clock at the drift allowance's far end.
        bucket.wipe(date_created=accepted_at - CLOCK_DRIFT_ALLOWANCE + timedelta(milliseconds=1))
        assert await guard.record_unique("edge", issued_at=latest_admissible) is False

    def test_a_verifier_accepting_further_ahead_than_the_platform_tolerance_is_refused(self) -> None:
        guard = ReplayGuard(
            MagicMock(), bucket_name="b", ttl_seconds=60, verifier_future_tolerance=ISSUE_TIME_FUTURE_TOLERANCE
        )
        guard.require_covers(ISSUE_TIME_FUTURE_TOLERANCE)
        with pytest.raises(ValueError, match="verifier_future_tolerance"):
            guard.require_covers(ISSUE_TIME_FUTURE_TOLERANCE + timedelta(seconds=1))
        with pytest.raises(ValueError, match="verifier_future_tolerance"):
            guard.require_covers(timedelta(seconds=60))

    def test_a_guard_sized_below_the_platform_tolerance_refuses_a_platform_verifier(self) -> None:
        guard = ReplayGuard(
            MagicMock(), bucket_name="b", ttl_seconds=60, verifier_future_tolerance=timedelta(seconds=4)
        )
        with pytest.raises(ValueError, match="verifier_future_tolerance"):
            guard.require_covers(ISSUE_TIME_FUTURE_TOLERANCE)


class TestRefusingUntil:
    """a guard says, without being shown an artifact, whether it is inside its post-wipe window.

    A login surface asks this BEFORE it looks at a username or a password, so it can answer every
    request in the window with one retryable reply that depends on no account. The answer has to
    be the very moment ``record_unique`` refuses up to, or the gate and the guard disagree.
    """

    @pytest.mark.asyncio
    async def test_an_established_bucket_is_not_refusing(self, client: FakeNatsClient) -> None:
        bucket = await client.kv_bucket(name="pop_nonces")
        bucket.wipe(date_created=datetime.now(UTC) - timedelta(hours=1))
        assert await _guard(client).refusing_until() is None

    @pytest.mark.asyncio
    async def test_after_a_broker_restart_it_names_the_end_of_the_reach(self, client: FakeNatsClient) -> None:
        guard = _guard(client)
        await guard.bind()
        await client.restart_broker()
        bucket = await client.kv_bucket(name="pop_nonces")
        created = await bucket.date_created()
        assert await guard.refusing_until() == created + _REACH

    @pytest.mark.asyncio
    async def test_it_is_exactly_the_moment_record_unique_refuses_up_to(self, client: FakeNatsClient) -> None:
        guard = _guard(client)
        await guard.bind()
        await client.restart_broker()
        until = await guard.refusing_until()
        assert until is not None
        assert await guard.record_unique("just-before", issued_at=until - timedelta(microseconds=1)) is False
        assert await guard.record_unique("at-the-moment", issued_at=until) is True

    @pytest.mark.asyncio
    async def test_once_the_reach_has_passed_it_is_not_refusing(self, client: FakeNatsClient) -> None:
        bucket = await client.kv_bucket(name="pop_nonces")
        bucket.wipe(date_created=datetime.now(UTC) - _REACH - timedelta(seconds=1))
        assert await _guard(client).refusing_until() is None
        bucket.wipe(date_created=datetime.now(UTC) - _REACH + timedelta(seconds=30))
        assert await _guard(client).refusing_until() is not None

    @pytest.mark.asyncio
    async def test_it_records_nothing(self, client: FakeNatsClient) -> None:
        guard = _guard(client)
        await guard.refusing_until()
        await guard.refusing_until()
        bucket = await client.kv_bucket(name="pop_nonces")
        assert bucket.keys() == ()

    @pytest.mark.asyncio
    async def test_a_first_run_with_an_anchor_is_not_refusing(self, client: FakeNatsClient) -> None:
        # the anchor says this ledger was born with its bucket, so there is nothing to refuse:
        # the same reading ``record_unique`` makes, from the same computation.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        guard = ReplayGuard(
            client,
            bucket_name="pop_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            anchor=_StubAnchor(created),
        )
        assert await guard.refusing_until() is None
        assert await guard.record_unique("first-run", issued_at=created) is True

    @pytest.mark.asyncio
    async def test_a_wipe_with_an_anchor_is_refusing(self, client: FakeNatsClient) -> None:
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        guard = ReplayGuard(
            client,
            bucket_name="pop_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            anchor=_StubAnchor(created - timedelta(days=1)),
        )
        assert await guard.refusing_until() == created + _REACH

    @pytest.mark.asyncio
    async def test_a_bucket_that_cannot_be_read_fails_closed(self) -> None:
        bucket = MagicMock()
        bucket.date_created = AsyncMock(side_effect=KvError("stream info unavailable"))
        nats_client = MagicMock()
        nats_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        with pytest.raises(KvError):
            await _guard(nats_client).refusing_until()


class _StubAnchor:
    """a `ReplayAnchor` whose recorded first-existence moment the test chooses.

    Deliberately not a fake of the coordination tables: these tests are about what the GUARD
    does with the anchor's answer, and a collection-backed double would make every one of them
    depend on the storage path too. `CollectionReplayAnchor`'s own behaviour is tested against
    the tables in `test_replay_anchor.py`.
    """

    def __init__(self, first_existed: datetime | None = None, *, fails: Exception | None = None) -> None:
        self._first_existed = first_existed
        self._fails = fails
        self.calls = 0

    async def first_existed(self, purpose: str, *, now: datetime) -> datetime:
        del purpose
        self.calls += 1
        if self._fails is not None:
            raise self._fails
        # `None` models the first caller: nothing was recorded, so this call's clock becomes the
        # ledger's birth time -- which is what the real claim-or-read returns.
        return self._first_existed if self._first_existed is not None else now


class TestReplayGuardWithAnAnchor:
    """the anchor tells a first run from a wipe, so only the wipe pays the refusal window."""

    @pytest.mark.asyncio
    async def test_a_first_run_admits_an_artifact_the_watermark_alone_would_refuse(
        self, client: FakeNatsClient
    ) -> None:
        # the case the anchor exists for: a bucket created moments ago, an artifact issued now,
        # and nothing that could have been recorded before either. Without an anchor this is
        # refused for the whole reach -- a fresh deployment refusing logins it has no reason to
        # doubt.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        anchor = _StubAnchor()
        guard = ReplayGuard(
            client,
            bucket_name="pop_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            anchor=anchor,
        )
        assert await guard.record_unique("n", issued_at=created + timedelta(seconds=1)) is True

    @pytest.mark.asyncio
    async def test_a_wipe_still_refuses_inside_the_window(self, client: FakeNatsClient) -> None:
        # the anchor narrows the watermark to the case it was written for; it does not retire it.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        anchor = _StubAnchor(created - timedelta(hours=3))
        guard = ReplayGuard(
            client,
            bucket_name="pop_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            anchor=anchor,
        )
        assert await guard.record_unique("n", issued_at=created + timedelta(seconds=1)) is False

    @pytest.mark.asyncio
    async def test_an_unreadable_anchor_keeps_the_watermark(self, client: FakeNatsClient) -> None:
        # the blind answer must be the conservative one: an anchor that cannot be read leaves the
        # guard exactly as unable to tell as having none, so it behaves as if it had none.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        anchor = _StubAnchor(fails=KvError("anchor unreachable"))
        guard = ReplayGuard(
            client,
            bucket_name="pop_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            anchor=anchor,
        )
        assert await guard.record_unique("n", issued_at=created + timedelta(seconds=1)) is False

    @pytest.mark.asyncio
    async def test_a_replay_is_still_refused_on_a_first_run(self, client: FakeNatsClient) -> None:
        # skipping the watermark must not skip the guard: the second sighting of a nonce is a
        # replay whatever the anchor says.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        guard = ReplayGuard(
            client,
            bucket_name="pop_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            anchor=_StubAnchor(),
        )
        issued_at = created + timedelta(seconds=1)
        assert await guard.record_unique("n", issued_at=issued_at) is True
        assert await guard.record_unique("n", issued_at=issued_at) is False

    @pytest.mark.asyncio
    async def test_the_anchor_is_read_once_not_per_artifact(self, client: FakeNatsClient) -> None:
        # the whole point of an anchor being affordable: it is a fact about the ledger's history,
        # which cannot change while the process runs, so it must not cost a durable round trip
        # per artifact.
        bucket = await client.kv_bucket(name="pop_nonces")
        created = datetime.now(UTC)
        bucket.wipe(date_created=created)
        anchor = _StubAnchor()
        guard = ReplayGuard(
            client,
            bucket_name="pop_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            anchor=anchor,
        )
        for nonce in ("a", "b", "c"):
            await guard.record_unique(nonce, issued_at=created + timedelta(seconds=1))
        assert anchor.calls == 1


class _BrokerClock:
    """one clock for the fake broker and the guard, under the test's control.

    The property under test is WHEN a bucket is created relative to the artifacts a service
    handles, and on a real clock a test cannot let minutes pass between a service starting and its
    first request. The fake stamps every bucket's creation time from it, and the guard passes it to
    its anchor as ``now``, so both hosts read the same moment -- NTP-synchronised, as the drift
    allowance assumes.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, start: datetime) -> None:
        self.moment = start
        clock = self

        class _Stamped(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
                del tz
                return clock.moment

        monkeypatch.setattr(fake_kv_module, "datetime", _Stamped)
        monkeypatch.setattr(replay_guard_module, "datetime", _Stamped)

    def advance(self, delta: timedelta) -> None:
        """let time pass on the broker.

        :param delta: how long
        :ptype delta: timedelta
        :return: None
        :rtype: None
        """
        self.moment += delta


def _anchored_after_a_wipe(client: FakeNatsClient, service_started: datetime) -> ReplayGuard:
    """a guard whose anchor says the ledger existed long before this bucket: a wipe, not a first run.

    :param client: the fake broker
    :ptype client: FakeNatsClient
    :param service_started: when the service came up; the ledger predates it by hours
    :ptype service_started: datetime
    :return: the guard
    :rtype: ReplayGuard
    """
    return ReplayGuard(
        client,
        bucket_name="login_nonces",
        ttl_seconds=120,
        verifier_future_tolerance=_SKEW,
        anchor=_StubAnchor(service_started - timedelta(hours=3)),
    )


class TestBind:
    """a service binds its guard at start, so the bucket is never younger than what it serves."""

    @pytest.mark.asyncio
    async def test_bind_creates_the_bucket_before_any_record(self, client: FakeNatsClient) -> None:
        await _guard(client, bucket_name="pop_nonces").bind()
        # a bind-only open raises on an absent bucket, so this proves bind created it.
        bucket = await client.kv_bucket(name="pop_nonces", create_if_missing=False)
        assert bucket.keys() == ()

    @pytest.mark.asyncio
    async def test_bind_hands_out_nothing(self, client: FakeNatsClient) -> None:
        # the bucket is the ledger's storage: a caller holding it could delete a nonce key around
        # the create-if-absent that makes a sighting single-use, and reopen a replay.
        assert await _handed_out(_guard(client, bucket_name="pop_nonces").bind) is None

    @pytest.mark.asyncio
    async def test_bind_opens_the_bucket_once_however_often_it_is_called(self) -> None:
        bucket = AsyncMock()
        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = _guard(spy_client, bucket_name="b", ttl_seconds=90)
        await guard.bind()
        await guard.bind()
        spy_client.ensure_kv_bucket.assert_awaited_once()
        kwargs = spy_client.ensure_kv_bucket.call_args.kwargs
        assert kwargs["name"] == "b"
        assert kwargs["ttl"] == timedelta(seconds=90)
        assert kwargs["create_if_missing"] is True

    @pytest.mark.asyncio
    async def test_concurrent_binds_open_the_bucket_once(self) -> None:
        # startup wiring and a first request can race the bind; every caller must share ONE open.
        # The open suspends until every bind has started, which is the interleaving a lock-free
        # check-then-open would lose.
        bucket = AsyncMock()
        gate = asyncio.Event()

        async def _open(**_: object) -> object:
            await gate.wait()
            return bucket

        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(side_effect=_open)
        guard = _guard(spy_client, bucket_name="b")
        binds = [asyncio.create_task(guard.bind()) for _ in range(8)]
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(*binds)
        spy_client.ensure_kv_bucket.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_record_unique_binds_an_unbound_guard(self) -> None:
        bucket = AsyncMock()
        bucket.create = AsyncMock(return_value=1)
        bucket.date_created = AsyncMock(return_value=datetime.now(UTC))
        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = _guard(spy_client, bucket_name="b")
        assert await guard.record_unique("x", issued_at=_later()) is True
        bucket.create.assert_awaited_once()
        # the record bound it, so a later bind opens nothing more.
        await guard.bind()
        spy_client.ensure_kv_bucket.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_after_a_wipe_an_artifact_issued_after_a_bind_at_start_is_accepted(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the broker restarted and lost the bucket; the service came up and bound at once. Its
        # first login arrives ten minutes later, and the artifact was issued after the service
        # was up, so nothing about it can predate the wipe.
        started = datetime.now(UTC)
        broker = _BrokerClock(monkeypatch, started)
        guard = _anchored_after_a_wipe(client, started)
        await guard.bind()
        broker.advance(timedelta(minutes=10))
        assert await guard.record_unique("login", issued_at=started + timedelta(minutes=10)) is True

    @pytest.mark.asyncio
    async def test_after_a_wipe_an_artifact_issued_before_the_bind_is_still_refused(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # binding early narrows the watermark; it does not retire it. An artifact issued before
        # the service started could have been accepted and recorded before the wipe.
        started = datetime.now(UTC)
        broker = _BrokerClock(monkeypatch, started)
        guard = _anchored_after_a_wipe(client, started)
        await guard.bind()
        broker.advance(timedelta(minutes=10))
        assert await guard.record_unique("stale", issued_at=started - timedelta(seconds=1)) is False

    @pytest.mark.asyncio
    async def test_after_a_wipe_an_unbound_guard_refuses_the_artifact_that_first_uses_it(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the defect bind exists to avoid, pinned so the cost stays visible: left to the first
        # record, the bucket is created at first USE, and the very artifact that triggered it --
        # issued long after the service came up -- lands inside the watermark.
        started = datetime.now(UTC)
        broker = _BrokerClock(monkeypatch, started)
        guard = _anchored_after_a_wipe(client, started)
        broker.advance(timedelta(minutes=10))
        issued_at = started + timedelta(minutes=10) - timedelta(seconds=1)
        assert await guard.record_unique("login", issued_at=issued_at) is False


class _ClaimingAnchor:
    """a `ReplayAnchor` shared by every replica: the first caller's ``now`` is recorded and returned to all.

    The claim-or-read ``CollectionReplayAnchor`` performs against its table, held in memory, so two
    guards standing in for two replicas see one ledger history.
    """

    def __init__(self, *, fails: Exception | None = None) -> None:
        self._claimed: datetime | None = None
        self._fails = fails
        self.calls = 0

    def recover(self) -> None:
        """let the anchor's storage answer again.

        :return: None
        :rtype: None
        """
        self._fails = None

    async def first_existed(self, purpose: str, *, now: datetime) -> datetime:
        del purpose
        self.calls += 1
        if self._fails is not None:
            raise self._fails
        if self._claimed is None:
            self._claimed = now
        return self._claimed


def _anchored(client: FakeNatsClient, anchor: ReplayAnchor) -> ReplayGuard:
    """a guard over the shared ``login_nonces`` bucket with the given anchor.

    :param client: the fake broker
    :ptype client: FakeNatsClient
    :param anchor: the anchor double
    :ptype anchor: ReplayAnchor
    :return: the guard
    :rtype: ReplayGuard
    """
    return ReplayGuard(
        client,
        bucket_name="login_nonces",
        ttl_seconds=120,
        verifier_future_tolerance=_SKEW,
        anchor=anchor,
    )


class TestBindStampsTheAnchor:
    """a guard bound at start has its ledger's first-existence moment before it records any nonce."""

    @pytest.mark.asyncio
    async def test_a_replay_of_the_first_nonce_is_refused_when_a_wipe_races_its_record(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the window this closes: the very first nonce is recorded, then the broker loses the
        # bucket before anything has stamped the anchor. Stamped only by that first record, the
        # anchor would take a moment AFTER the wipe, read as a first run, and admit the nonce's
        # replay. Stamped at bind, it predates the wipe, and the watermark applies.
        started = datetime.now(UTC)
        clock = _BrokerClock(monkeypatch, started)
        anchor = _ClaimingAnchor()
        replica_a = _anchored(client, anchor)
        replica_b = _anchored(client, anchor)
        await replica_a.bind()
        await replica_b.bind()

        clock.advance(timedelta(minutes=10))
        bucket = await client.kv_bucket(name="login_nonces")
        original_create = bucket.create

        async def _create_then_lose_the_bucket(**kwargs: Any) -> int | None:
            revision = await original_create(**kwargs)
            monkeypatch.setattr(bucket, "create", original_create)
            bucket.wipe(date_created=clock.moment)  # the broker restarted; another replica recreated it
            return revision

        monkeypatch.setattr(bucket, "create", _create_then_lose_the_bucket)
        first_issued = clock.moment
        # the wipe raced the nonce's own record, so the guard fails closed on it too.
        assert await replica_a.record_unique("first-nonce", issued_at=first_issued) is False
        assert await replica_b.record_unique("first-nonce", issued_at=first_issued) is False

    @pytest.mark.asyncio
    async def test_an_anchor_that_failed_at_bind_is_stamped_before_the_first_create(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the anchor is unreachable when both replicas start, and back by the first login. The
        # retry must land before that nonce's create: after it, a wipe racing the record would let
        # the first stamp post-date the wipe, read as a first run, and admit the nonce's replay.
        started = datetime.now(UTC)
        clock = _BrokerClock(monkeypatch, started)
        anchor = _ClaimingAnchor(fails=KvError("anchor unreachable"))
        replica_a = _anchored(client, anchor)
        replica_b = _anchored(client, anchor)
        await replica_a.bind()
        await replica_b.bind()
        anchor.recover()

        clock.advance(timedelta(minutes=10))
        bucket = await client.kv_bucket(name="login_nonces")
        original_create = bucket.create

        async def _create_then_lose_the_bucket(**kwargs: Any) -> int | None:
            revision = await original_create(**kwargs)
            monkeypatch.setattr(bucket, "create", original_create)
            # the broker restarts half a minute on; another replica recreates the bucket
            clock.advance(timedelta(seconds=30))
            bucket.wipe(date_created=clock.moment)
            return revision

        monkeypatch.setattr(bucket, "create", _create_then_lose_the_bucket)
        first_issued = started + timedelta(minutes=10)
        assert await replica_a.record_unique("first-nonce", issued_at=first_issued) is False
        assert await replica_b.record_unique("first-nonce", issued_at=first_issued) is False

    @pytest.mark.asyncio
    async def test_bind_reads_the_anchor_before_any_record_and_only_once(self, client: FakeNatsClient) -> None:
        anchor = _ClaimingAnchor()
        guard = _anchored(client, anchor)
        await guard.bind()
        assert anchor.calls == 1
        await guard.bind()
        await guard.record_unique("a", issued_at=_later())
        assert anchor.calls == 1

    @pytest.mark.asyncio
    async def test_an_anchor_failure_does_not_fail_the_bind(
        self, client: FakeNatsClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        # an unreachable anchor must not stop a service starting: the guard is exactly as blind
        # as one with no anchor, and keeps the conservative watermark.
        anchor = _ClaimingAnchor(fails=KvError("anchor unreachable"))
        guard = _anchored(client, anchor)
        with caplog.at_level("WARNING", logger="threetears.core.coordination.replay_guard"):
            await guard.bind()
        # bound despite the anchor: a bind-only open raises on an absent bucket.
        await client.kv_bucket(name="login_nonces", create_if_missing=False)
        assert any("anchor unreadable" in r.getMessage() for r in caplog.records)
        # blind means conservative: an artifact inside the watermark is refused...
        assert await guard.record_unique("n", issued_at=datetime.now(UTC)) is False
        # ...and the read is tried again rather than remembered as a failure.
        assert anchor.calls == 2


class _RecordingHooks:
    """wraps a fake client's ``add_reconnect_callback`` to keep every hook registered."""

    def __init__(self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch) -> None:
        self.hooks: list[Any] = []
        register = client.add_reconnect_callback

        def _register(callback: Any) -> None:
            self.hooks.append(callback)
            register(callback)

        monkeypatch.setattr(client, "add_reconnect_callback", _register)


class TestRebindOnReconnect:
    """a bucket lost under a running process is recreated when NATS comes back, not at the next artifact."""

    @pytest.mark.asyncio
    async def test_a_bucket_lost_under_a_running_process_is_recreated_at_reconnect(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the service has run for an hour when the broker restarts. The reconnect recreates the
        # bucket then, so a login ten minutes later -- issued well after the restart -- is admitted.
        # Left to the login itself, the bucket would be created by it, and it would be refused.
        started = datetime.now(UTC)
        clock = _BrokerClock(monkeypatch, started)
        guard = _anchored_after_a_wipe(client, started)
        await guard.bind()
        bucket = await client.kv_bucket(name="login_nonces")

        clock.advance(timedelta(hours=1))
        bucket.vanish()
        await client.reconnect()

        clock.advance(timedelta(minutes=10))
        assert await guard.record_unique("login", issued_at=clock.moment - timedelta(seconds=1)) is True

    @pytest.mark.asyncio
    async def test_without_a_reconnect_the_next_artifact_recreates_the_bucket_and_is_refused(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the same sequence with no reconnect signal: pinned so the cost the hook removes stays visible.
        started = datetime.now(UTC)
        clock = _BrokerClock(monkeypatch, started)
        guard = _anchored_after_a_wipe(client, started)
        await guard.bind()
        bucket = await client.kv_bucket(name="login_nonces")

        clock.advance(timedelta(hours=1))
        bucket.vanish()

        clock.advance(timedelta(minutes=10))
        assert await guard.record_unique("login", issued_at=clock.moment - timedelta(seconds=1)) is False

    @pytest.mark.asyncio
    async def test_bind_registers_one_hook_however_often_it_runs(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded = _RecordingHooks(client, monkeypatch)
        guard = _guard(client, bucket_name="pop_nonces")
        await asyncio.gather(*[guard.bind() for _ in range(4)])
        await guard.bind()
        await guard.record_unique("x", issued_at=_later())
        assert len(recorded.hooks) == 1

    @pytest.mark.asyncio
    async def test_an_unbound_guard_registers_no_hook(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded = _RecordingHooks(client, monkeypatch)
        _guard(client, bucket_name="pop_nonces")
        await client.reconnect()
        assert recorded.hooks == []
        with pytest.raises(KvBucketNotFoundError):
            await client.kv_bucket(name="pop_nonces", create_if_missing=False)

    @pytest.mark.asyncio
    async def test_a_hook_that_cannot_reach_the_bucket_logs_and_does_not_raise(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # the hook runs inside the client's reconnect path; it must not be the thing that fails it.
        recorded = _RecordingHooks(client, monkeypatch)
        guard = _guard(client, bucket_name="pop_nonces")
        await guard.bind()
        bucket = await client.kv_bucket(name="pop_nonces")
        monkeypatch.setattr(bucket, "date_created", AsyncMock(side_effect=KvError("broker still down")))

        with caplog.at_level("WARNING", logger="threetears.core.coordination.replay_guard"):
            await recorded.hooks[0]()

        failures = [_extra(r) for r in caplog.records if "after a NATS reconnect" in r.getMessage()]
        assert failures == [
            {
                "bucket": "pop_nonces",
                "error": "KvError: broker still down",
                "contained_site": "threetears.core.coordination.replay_guard:ReplayGuard._rebind_after_reconnect",
                "exc_type": "KvError",
            }
        ], failures

    @pytest.mark.asyncio
    async def test_a_client_without_reconnect_hooks_still_binds(self) -> None:
        # a KvCapable that is not a NatsClient -- the published double before it grew the hook, a
        # consumer's own -- binds exactly as before; only the availability improvement is absent.
        bucket = AsyncMock()
        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = _guard(spy_client, bucket_name="b")
        await guard.bind()
        spy_client.ensure_kv_bucket.assert_awaited_once()
        spy_client.add_reconnect_callback.assert_not_called()


def _extra(record: logging.LogRecord) -> dict[str, Any]:
    """the structured fields a log line carried.

    :param record: a captured log record
    :ptype record: logging.LogRecord
    :return: its ``extra_data``, or an empty dict
    :rtype: dict[str, Any]
    """
    data: dict[str, Any] = getattr(record, "extra_data", {})
    return data


class TestReconnectHookIsObservable:
    """an operator can tell whether the hook was registered, ran, or failed, per bucket."""

    @pytest.mark.asyncio
    async def test_bind_logs_once_that_the_hook_was_registered(
        self, client: FakeNatsClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        guard = _guard(client, bucket_name="pop_nonces")
        with caplog.at_level("INFO", logger="threetears.core.coordination.replay_guard"):
            await guard.bind()
            await guard.bind()
        bound = [_extra(r) for r in caplog.records if r.getMessage() == "ReplayGuard bound its bucket"]
        assert bound == [{"bucket": "pop_nonces", "anchor_read": False, "reconnect_hooked": True}], bound

    @pytest.mark.asyncio
    async def test_bind_logs_that_a_client_without_hooks_got_none(self, caplog: pytest.LogCaptureFixture) -> None:
        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(return_value=AsyncMock())
        with caplog.at_level("INFO", logger="threetears.core.coordination.replay_guard"):
            await _guard(spy_client, bucket_name="b").bind()
        bound = [_extra(r) for r in caplog.records if r.getMessage() == "ReplayGuard bound its bucket"]
        assert [entry["reconnect_hooked"] for entry in bound] == [False], bound

    @pytest.mark.asyncio
    async def test_a_touch_after_reconnect_logs_the_bucket_and_its_creation_time(
        self, client: FakeNatsClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        started = datetime.now(UTC)
        clock = _BrokerClock(monkeypatch, started)
        guard = _guard(client, bucket_name="pop_nonces")
        await guard.bind()
        bucket = await client.kv_bucket(name="pop_nonces")
        clock.advance(timedelta(hours=1))
        bucket.vanish()

        with caplog.at_level("INFO", logger="threetears.core.coordination.replay_guard"):
            await client.reconnect()

        touched = [_extra(r) for r in caplog.records if "touched its bucket" in r.getMessage()]
        assert touched == [{"bucket": "pop_nonces", "bucket_date_created": clock.moment.isoformat()}], touched


class TestOwnerScopedKeys:
    """a guard over a SHARED ledger records every nonce under its owner's key scope.

    The platform's ``proxy_assertion_nonces`` bucket is one bucket every pod binds, and a pod is
    granted only the keys under its own scope. So the guard writes ``{scope}.{digest}``: without the
    scope its create is refused by the grant, and with another owner's scope it could burn that
    owner's in-flight nonce.
    """

    _SCOPE = "agent_pod-019470a8b5c37def81230000000000aa"

    @pytest.mark.asyncio
    async def test_a_nonce_is_recorded_under_the_owners_scope(self, client: FakeNatsClient) -> None:
        import hashlib

        guard = ReplayGuard(
            client,
            bucket_name="proxy_assertion_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            key_scope=self._SCOPE,
        )
        assert await guard.record_unique("nonce-1", issued_at=_later()) is True
        bucket = await client.kv_bucket(name="proxy_assertion_nonces")
        digest = hashlib.sha256(b"nonce-1").hexdigest()
        assert await bucket.get(key=f"{self._SCOPE}.{digest}") is not None
        assert await bucket.get(key=digest) is None

    @pytest.mark.asyncio
    async def test_a_replay_is_still_refused_under_the_scope(self, client: FakeNatsClient) -> None:
        guard = ReplayGuard(
            client,
            bucket_name="proxy_assertion_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            key_scope=self._SCOPE,
        )
        assert await guard.record_unique("nonce-1", issued_at=_later()) is True
        assert await guard.record_unique("nonce-1", issued_at=_later()) is False

    @pytest.mark.asyncio
    async def test_two_owners_keep_two_ledgers_in_one_bucket(self, client: FakeNatsClient) -> None:
        mine = ReplayGuard(
            client,
            bucket_name="proxy_assertion_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            key_scope=self._SCOPE,
        )
        theirs = ReplayGuard(
            client,
            bucket_name="proxy_assertion_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            key_scope="tool_pod-01947100000070008000000000000001",
        )
        assert await mine.record_unique("nonce-1", issued_at=_later()) is True
        assert await theirs.record_unique("nonce-1", issued_at=_later()) is True

    @pytest.mark.parametrize("scope", ["", "a.b", "a*", "a b", ">"])
    def test_a_scope_that_is_not_one_literal_token_is_refused(self, scope: str) -> None:
        with pytest.raises(ValueError, match="key_scope"):
            ReplayGuard(
                FakeNatsClient(),
                bucket_name="proxy_assertion_nonces",
                ttl_seconds=120,
                verifier_future_tolerance=_SKEW,
                key_scope=scope,
            )


class TestABindOnlyGuardLeavesTheReconnectPathAlone:
    """a guard that only binds cannot recreate its bucket, so it hooks nothing into the reconnect path.

    The reconnect touch exists to RECREATE a wiped bucket before the next artifact creates it late.
    A bind-only guard creates nothing: the hub re-declares, and the touch would only wait for it --
    inside the client's reconnect callbacks, which run one after another, holding up every hook
    registered after it.
    """

    @pytest.mark.asyncio
    async def test_a_bind_only_guard_registers_no_reconnect_hook(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeNatsClient(declared_buckets=("proxy_assertion_nonces",))
        recorded = _RecordingHooks(client, monkeypatch)
        guard = ReplayGuard(
            client,
            bucket_name="proxy_assertion_nonces",
            ttl_seconds=120,
            verifier_future_tolerance=_SKEW,
            create_if_missing=False,
        )
        await guard.bind()
        assert recorded.hooks == []

    @pytest.mark.asyncio
    async def test_a_declaring_guard_still_registers_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeNatsClient()
        recorded = _RecordingHooks(client, monkeypatch)
        await _guard(client, bucket_name="pop_nonces").bind()
        assert len(recorded.hooks) == 1


class TestTheGuardOwnsItsBucket:
    """a declaring guard owns its nonce bucket: one left on file storage is recreated on memory."""

    @pytest.mark.asyncio
    async def test_a_live_file_bucket_is_recreated_on_memory(self, client: FakeNatsClient) -> None:
        left = await client.kv_bucket(name="pop_nonces", storage="file")
        await left.put(key="old", value=b"1")
        guard = _guard(client)
        await guard.bind()
        bucket = await client.kv_bucket(name="pop_nonces")
        assert (bucket.storage, bucket.keys()) == ("memory", ())

    @pytest.mark.asyncio
    async def test_a_bind_only_guard_never_recreates_the_bucket(self, client: FakeNatsClient) -> None:
        left = await client.kv_bucket(name="pop_nonces", storage="file")
        await left.put(key="old", value=b"1")
        guard = ReplayGuard(
            client, bucket_name="pop_nonces", ttl_seconds=120, verifier_future_tolerance=_SKEW, create_if_missing=False
        )
        await guard.bind()
        bucket = await client.kv_bucket(name="pop_nonces")
        assert (bucket.storage, bucket.keys()) == ("file", ("old",))

    @pytest.mark.asyncio
    async def test_a_proof_issued_before_the_recreate_is_refused_after_it(self, client: FakeNatsClient) -> None:
        # a proof recorded in the old file bucket, which has stood for an hour
        left = await client.kv_bucket(name="pop_nonces", storage="file")
        left.wipe(date_created=datetime.now(UTC) - timedelta(hours=1))
        issued = datetime.now(UTC) - timedelta(minutes=10)
        binder = ReplayGuard(
            client, bucket_name="pop_nonces", ttl_seconds=120, verifier_future_tolerance=_SKEW, create_if_missing=False
        )
        assert await binder.record_unique("captured", issued_at=issued) is True
        # the owner recreates the bucket on memory, and the recorded nonce is lost with it
        guard = _guard(client)
        await guard.bind()
        assert (await client.kv_bucket(name="pop_nonces")).keys() == ()
        # the recreate's creation time still refuses the replay, so emptying the bucket reopens none
        assert await guard.record_unique("captured", issued_at=issued) is False
        assert await guard.record_unique("fresh", issued_at=_later()) is True

    def test_a_declaring_guard_needs_a_client_that_can_declare(self) -> None:
        class _OpensOnly:
            async def kv_bucket(
                self,
                *,
                name: str,
                ttl: timedelta | None = None,
                storage: str = "memory",
                create_if_missing: bool = True,
                history: int = 1,
                direct: bool | None = None,
            ) -> KvBucketLike:
                raise AssertionError("building a guard opens no bucket")

        with pytest.raises(TypeError, match="ensure_kv_bucket"):
            _unchecked(_guard)(_OpensOnly())
        # a bind-only guard needs only the open
        ReplayGuard(
            _OpensOnly(),
            bucket_name="b",
            ttl_seconds=60,
            verifier_future_tolerance=_SKEW,
            create_if_missing=False,
        )


class TestReplayGuardSizesItsBucket:
    """a declaring guard bounds its bucket at the size its caller measured; a full one fails closed."""

    @pytest.mark.asyncio
    async def test_the_declaration_carries_the_bound(self) -> None:
        bucket = AsyncMock()
        bucket.create = AsyncMock(return_value=1)
        bucket.date_created = AsyncMock(return_value=datetime.now(UTC))
        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = ReplayGuard(
            spy_client,
            bucket_name="b",
            ttl_seconds=70,
            verifier_future_tolerance=_SKEW,
            max_bytes=4 << 20,
        )
        await guard.bind()
        kwargs = spy_client.ensure_kv_bucket.call_args.kwargs
        # the owner reconciles max_bytes in place, so the bound reaches a bucket already live
        assert (kwargs["max_bytes"], kwargs["owns_bucket"]) == (4 << 20, True)

    @pytest.mark.asyncio
    async def test_no_bound_declares_none(self) -> None:
        bucket = AsyncMock()
        bucket.date_created = AsyncMock(return_value=datetime.now(UTC))
        spy_client = AsyncMock()
        spy_client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        await _guard(spy_client, bucket_name="b").bind()
        assert spy_client.ensure_kv_bucket.call_args.kwargs["max_bytes"] is None

    @pytest.mark.parametrize("max_bytes", [0, -1])
    def test_a_bound_that_holds_nothing_is_refused(self, max_bytes: int) -> None:
        with pytest.raises(ValueError, match="max_bytes must be positive"):
            ReplayGuard(
                FakeNatsClient(),
                bucket_name="b",
                ttl_seconds=70,
                verifier_future_tolerance=_SKEW,
                max_bytes=max_bytes,
            )

    def test_a_bind_only_guard_takes_no_bound(self) -> None:
        # the declarer sizes the bucket; a binder's number would be silently ignored
        with pytest.raises(ValueError, match="bind-only guard takes no max_bytes"):
            ReplayGuard(  # type: ignore[call-overload]
                FakeNatsClient(),
                bucket_name="b",
                ttl_seconds=70,
                verifier_future_tolerance=_SKEW,
                create_if_missing=False,
                max_bytes=1 << 20,
            )

    @pytest.mark.asyncio
    async def test_a_full_bucket_refuses_the_next_nonce(self, client: FakeNatsClient) -> None:
        # bound so small that one nonce fills it: the next fresh nonce is a write the bucket has no
        # room for, and the guard raises rather than answering "fresh" -- the caller denies
        guard = ReplayGuard(
            client,
            bucket_name="b",
            ttl_seconds=70,
            verifier_future_tolerance=_SKEW,
            max_bytes=96,
        )
        await guard.bind()
        assert await guard.record_unique("first", issued_at=_later()) is True
        with pytest.raises(KvError):
            await guard.record_unique("second", issued_at=_later())
        # the nonce it holds is still a replay: a full bucket loses nothing it kept
        assert await guard.record_unique("first", issued_at=_later()) is False


class _RestartedTogether(FakeKvBucket):
    """a bucket whose servers all keep its creation time and lose what it held: back empty, and as old as before."""

    begun: datetime | None = None

    async def create(self, *, key: str, value: bytes, ttl: timedelta | None = None) -> int | None:
        made = await super().create(key=key, value=value, ttl=ttl)
        self.begun = self.begun or datetime.now(UTC)
        return made

    async def date_begun(self) -> datetime:
        return self.begun or datetime.now(UTC)

    def restart(self, *, created: datetime) -> None:
        self.wipe(date_created=created)
        self.begun = None


class TestEmptiedAndAsOldAsBefore:
    """servers of a cluster that all restarted give no newer creation time, and a proof used before is refused all the same."""

    @pytest.mark.asyncio
    async def test_a_used_artifact_is_refused(self) -> None:
        bucket = _RestartedTogether("n", ttl=timedelta(seconds=180))
        long_ago = datetime.now(UTC) - timedelta(days=3)
        bucket.restart(created=long_ago)
        client = MagicMock()
        client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        guard = _guard(client)
        await guard.bind()
        bucket.begun = long_ago
        issued_at = datetime.now(UTC)
        assert await guard.record_unique("used", issued_at=issued_at) is True
        bucket.restart(created=long_ago)
        assert await bucket.date_created() == long_ago
        assert await guard.record_unique("used", issued_at=issued_at) is False
        until = await guard.refusing_until()
        assert until is not None and until > datetime.now(UTC)

    @pytest.mark.asyncio
    async def test_a_guard_begins_its_bucket_as_it_binds(self) -> None:
        """so that a first artifact much later is not what begins it."""
        bucket = _RestartedTogether("n", ttl=timedelta(seconds=180))
        client = MagicMock()
        client.ensure_kv_bucket = AsyncMock(return_value=bucket)
        await _guard(client).bind()
        assert bucket.begun is not None and len(bucket.keys()) == 1
