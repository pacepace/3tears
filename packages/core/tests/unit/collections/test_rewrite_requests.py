"""``rewrite_requests``: a set's whole rewrite asked by hand is one record a set, kept in the pod-state bucket where every
replica and a restarted one sees it, at one fresh number however often it is asked, and cleared at that number alone.

The bucket is 3tears' in-memory ``FakeKvBucket`` (its prefix watch delivers as the real one does: every key, then
``None`` once caught up, then each change). The number is handed out by a counter standing in for
``ScopeEpochs.fresh_version``, counting its calls.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from threetears.core.collections.rewrite_requests import (
    RewriteFollow,
    RewriteRequest,
    ask_rewrite,
    clear_rewrite,
    read_rewrite,
    rewrite_request_key,
)
from threetears.core.collections.scope_epochs import FreshVersion
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient

_PREFIX = "enr.file_set_rewrite"
_SET = "general/2026_11_03/county"
_OTHER = "general/2026_11_03/state"


class _Numbers:
    """the fresh numbers handed out, counted."""

    def __init__(self, start: int = 40) -> None:
        self.next = start
        self.taken = 0

    async def take(self) -> FreshVersion:
        self.taken += 1
        self.next += 1
        return FreshVersion(version=self.next, committed=self.next - 1)


async def _bucket() -> FakeKvBucket:
    return await FakeNatsClient().kv_bucket(name="pod-state")


class _Heard:
    def __init__(self) -> None:
        self.told: list[Mapping[str, RewriteRequest]] = []
        self.changed = asyncio.Event()

    def __call__(self, now: Mapping[str, RewriteRequest]) -> None:
        self.told.append(now)
        self.changed.set()

    async def next(self) -> Mapping[str, RewriteRequest]:
        await asyncio.wait_for(self.changed.wait(), 5)
        self.changed.clear()
        return self.told[-1]


async def test_one_request_a_set_at_one_number_however_often_asked() -> None:
    """Flips if a second ask while one is open takes a second number or opens a second rewrite."""
    bucket = await _bucket()
    numbers = _Numbers()
    first, opened = await ask_rewrite(bucket, _SET, take=numbers.take, why="new calculation", prefix=_PREFIX)
    again, reopened = await ask_rewrite(bucket, _SET, take=numbers.take, why="asked twice", prefix=_PREFIX)
    other, _ = await ask_rewrite(bucket, _OTHER, take=numbers.take, why="another report", prefix=_PREFIX)
    assert (opened, reopened) == (True, False)
    assert (first.version, again.version, again.asked) == (41, 41, 2)
    assert again.why == "new calculation", "the open request's reason was replaced"
    assert numbers.taken == 2 and other.version == 42
    assert await read_rewrite(bucket, _SET, prefix=_PREFIX) == again
    assert sorted(await bucket.list_keys(prefix=_PREFIX)) == sorted(
        [rewrite_request_key(_SET, prefix=_PREFIX), rewrite_request_key(_OTHER, prefix=_PREFIX)]
    )


async def test_two_replicas_asking_at_once_leave_one_request() -> None:
    """Flips if two asks racing each create a record, or answer different numbers."""
    bucket = await _bucket()
    numbers = _Numbers()
    (a, _), (b, _) = await asyncio.gather(
        ask_rewrite(bucket, _SET, take=numbers.take, why="a", prefix=_PREFIX),
        ask_rewrite(bucket, _SET, take=numbers.take, why="b", prefix=_PREFIX),
    )
    assert a.version == b.version
    held = await read_rewrite(bucket, _SET, prefix=_PREFIX)
    assert held is not None and held.version == a.version
    assert await bucket.list_keys(prefix=_PREFIX) == [rewrite_request_key(_SET, prefix=_PREFIX)]


async def test_cleared_at_its_own_number_alone() -> None:
    """Flips if a clear for another number deletes the open request, or a clear at its number leaves it."""
    bucket = await _bucket()
    numbers = _Numbers()
    request, _ = await ask_rewrite(bucket, _SET, take=numbers.take, why="x", prefix=_PREFIX)
    stale = RewriteRequest(_SET, request.version - 5, 0, "older", "")
    assert not await clear_rewrite(bucket, stale, prefix=_PREFIX)
    assert await read_rewrite(bucket, _SET, prefix=_PREFIX) == request
    assert await clear_rewrite(bucket, request, prefix=_PREFIX)
    assert await read_rewrite(bucket, _SET, prefix=_PREFIX) is None
    assert not await clear_rewrite(bucket, request, prefix=_PREFIX)


async def test_every_replica_hears_each_ask_and_clear_and_a_restarted_one_finds_it_open() -> None:
    """Flips if a replica's follow misses an ask, an ask again or a clear, or a follow started after the ask (a
    restarted pod) does not find the open request once caught up."""
    bucket = await _bucket()
    numbers = _Numbers()
    heard = _Heard()
    follow = RewriteFollow(bucket, _PREFIX, heard)
    running = asyncio.create_task(follow.run())
    try:
        assert await heard.next() == {}
        request, _ = await ask_rewrite(bucket, _SET, take=numbers.take, why="x", prefix=_PREFIX)
        assert await heard.next() == {_SET: request}
        again, _ = await ask_rewrite(bucket, _SET, take=numbers.take, why="x", prefix=_PREFIX)
        assert (await heard.next())[_SET].asked == again.asked == 2

        restarted = _Heard()
        late = asyncio.create_task(RewriteFollow(bucket, _PREFIX, restarted).run())
        try:
            assert await restarted.next() == {_SET: again}
        finally:
            late.cancel()
            await asyncio.gather(late, return_exceptions=True)

        assert await clear_rewrite(bucket, again, prefix=_PREFIX)
        assert await heard.next() == {}
        assert follow.open == {}
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
