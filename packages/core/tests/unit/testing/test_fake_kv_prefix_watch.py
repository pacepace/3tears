"""the shipped KV double's ``watch_prefix`` and limit markers, which a follower of a family of keys (a set's cut claims
and landed notes) is tested against.

It has to yield what the real prefix watch yields -- each live key's latest, ``None`` once caught up, then each change,
a removal only of a key it yielded -- and, on a bucket declared with ``subject_delete_marker_ttl``, tell a watcher
when a per-entry TTL runs out, as the server's ``MaxAge`` marker does (NATS ADR-43). A pushed change lost to a short
disconnect is made good at the catch-up a reconnect forces.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from datetime import timedelta

import pytest

from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.nats.errors import KvError
from threetears.nats.kv import KvDeclaring
from threetears.nats.kv_watch import KvKeyUpdate, KvPrefixWatching


class _Reader:
    """a watch read one item at a time; a read still pending when a test checks for nothing is kept for the next one,
    since cancelling an ``anext`` in flight would end the watch itself."""

    def __init__(self, watch: AsyncIterator[KvKeyUpdate | None]) -> None:
        self._watch = watch
        self._pending: asyncio.Future[KvKeyUpdate | None] | None = None

    def _read(self) -> asyncio.Future[KvKeyUpdate | None]:
        if self._pending is None:
            self._pending = asyncio.ensure_future(anext(self._watch))
        return self._pending

    async def next(self) -> KvKeyUpdate | None:
        """the watch's next update, bounded so a missing one fails rather than hangs."""
        pending = self._read()
        try:
            return await asyncio.wait_for(asyncio.shield(pending), timeout=1)
        finally:
            if pending.done():
                self._pending = None

    async def nothing_more(self) -> None:
        """the watch yields nothing now: its next read is still pending once the loop has run everything ready."""
        pending = self._read()
        for _ in range(10):
            await asyncio.sleep(0)
        assert not pending.done(), f"the watch yielded {pending.result() if pending.done() else None!r}"

    async def close(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)


@asynccontextmanager
async def _reading(watch: AsyncGenerator[KvKeyUpdate | None]) -> AsyncIterator[_Reader]:
    async with aclosing(watch) as held:
        reader = _Reader(held)
        try:
            yield reader
        finally:
            await reader.close()


def test_the_double_offers_the_prefix_watch_and_the_declaration_setting() -> None:
    assert isinstance(FakeKvBucket("t-pw"), KvPrefixWatching)
    assert isinstance(FakeNatsClient(), KvDeclaring)


async def test_live_keys_then_caught_up_then_each_change_under_the_prefix_alone() -> None:
    bucket = FakeKvBucket("t-pw")
    a = await bucket.put(key="s.claims.a", value=b"1")
    await bucket.put(key="s.other.b", value=b"1")

    async with _reading(bucket.watch_prefix(prefix="s.claims.")) as watch:
        assert await watch.next() == KvKeyUpdate(key="s.claims.a", value=b"1", revision=a)
        assert await watch.next() is None
        b = await bucket.put(key="s.claims.b", value=b"2")
        await bucket.put(key="s.other.c", value=b"2")
        assert await watch.next() == KvKeyUpdate(key="s.claims.b", value=b"2", revision=b)
        await bucket.delete(key="s.claims.a")
        removed = await watch.next()
        assert removed is not None and removed.key == "s.claims.a" and removed.deleted
        await watch.nothing_more()


async def test_a_removal_of_a_key_never_yielded_is_not_yielded() -> None:
    bucket = FakeKvBucket("t-pw")
    async with _reading(bucket.watch_prefix(prefix="p.")) as watch:
        assert await watch.next() is None
        await bucket.delete(key="p.never")
        await watch.nothing_more()


async def _raises_on_first(prefix: str) -> None:
    async with aclosing(FakeKvBucket("t-pw").watch_prefix(prefix=prefix)) as watch:
        await anext(watch)


@pytest.mark.parametrize("prefix", ["p", "p.*.", "p.>"])
async def test_a_prefix_not_on_a_token_boundary_or_with_a_wildcard_is_refused(prefix: str) -> None:
    with pytest.raises(ValueError, match="watch_prefix"):
        await _raises_on_first(prefix)


async def test_with_limit_markers_an_expired_key_is_heard_as_removed_when_its_ttl_runs_out() -> None:
    client = FakeNatsClient()
    bucket = await client.ensure_kv_bucket(name="leases", subject_delete_marker_ttl=timedelta(seconds=5))
    await bucket.create(key="s.claims.a", value=b"held", ttl=timedelta(seconds=30))

    async with _reading(bucket.watch_prefix(prefix="s.claims.")) as watch:
        assert (await watch.next() or KvKeyUpdate("", None, 0)).value == b"held"
        assert await watch.next() is None
        bucket.advance_clock(timedelta(seconds=29))
        await watch.nothing_more()
        bucket.advance_clock(timedelta(seconds=1))
        expired = await watch.next()
        assert expired is not None and expired.key == "s.claims.a" and expired.deleted and expired.revision == 2
    # the marker is the key's latest message for its own lifetime, then the key holds nothing
    assert await bucket.get_latest(key="s.claims.a") == (None, 2)
    bucket.advance_clock(timedelta(seconds=5))
    assert await bucket.get_latest(key="s.claims.a") == (None, 0)
    assert await bucket.create(key="s.claims.a", value=b"again", ttl=timedelta(seconds=30)) is not None


async def test_without_limit_markers_an_expired_key_tells_no_watcher() -> None:
    bucket = await FakeNatsClient().kv_bucket(name="leases")
    await bucket.create(key="s.claims.a", value=b"held", ttl=timedelta(seconds=30))
    async with _reading(bucket.watch_prefix(prefix="s.claims.")) as watch:
        assert await watch.next() is not None
        assert await watch.next() is None
        bucket.advance_clock(timedelta(seconds=31))
        await watch.nothing_more()
    assert await bucket.get_latest(key="s.claims.a") == (None, 0)


async def test_pushes_lost_to_a_disconnect_are_made_good_at_the_reconnect() -> None:
    client = FakeNatsClient()
    bucket = await client.kv_bucket(name="leases")
    await bucket.put(key="s.notes.a", value=b"1")
    await bucket.put(key="s.notes.gone", value=b"1")

    async with _reading(bucket.watch_prefix(prefix="s.notes.")) as watch:
        assert {(await watch.next() or KvKeyUpdate("", None, 0)).key for _ in range(2)} == {"s.notes.a", "s.notes.gone"}
        assert await watch.next() is None
        bucket.lose_watch_pushes()
        a = await bucket.put(key="s.notes.a", value=b"2")
        await bucket.delete(key="s.notes.gone")
        await watch.nothing_more()
        await client.reconnect()
        assert await watch.next() == KvKeyUpdate(key="s.notes.a", value=b"2", revision=a)
        assert await watch.next() == KvKeyUpdate(key="s.notes.gone", value=None, revision=0)
        assert await watch.next() is None
        b = await bucket.put(key="s.notes.b", value=b"1")
        assert await watch.next() == KvKeyUpdate(key="s.notes.b", value=b"1", revision=b)


async def test_the_declaration_turns_limit_markers_on_and_never_off() -> None:
    client = FakeNatsClient()
    bucket = await client.ensure_kv_bucket(name="leases")
    assert bucket.subject_delete_marker_ttl is None
    await client.ensure_kv_bucket(name="leases", subject_delete_marker_ttl=timedelta(seconds=5))
    assert bucket.subject_delete_marker_ttl == timedelta(seconds=5)
    await client.ensure_kv_bucket(name="leases")
    assert bucket.subject_delete_marker_ttl == timedelta(seconds=5), "a declaration without it turned markers off"
    await client.ensure_kv_bucket(name="leases", subject_delete_marker_ttl=timedelta(seconds=9))
    assert bucket.subject_delete_marker_ttl == timedelta(seconds=5), "a declarer that does not own it changed them"
    await client.ensure_kv_bucket(name="leases", owns_bucket=True, subject_delete_marker_ttl=timedelta(seconds=9))
    assert bucket.subject_delete_marker_ttl == timedelta(seconds=9)


async def test_a_marker_lifetime_under_a_second_is_refused() -> None:
    with pytest.raises(ValueError, match="at least one second"):
        await FakeNatsClient().ensure_kv_bucket(name="leases", subject_delete_marker_ttl=timedelta(milliseconds=500))


async def test_a_disconnect_fails_every_prefix_watch_and_the_reconnect_resolves_the_future_taken_before() -> None:
    client = FakeNatsClient()
    bucket = await client.kv_bucket(name="leases")
    reconnect = bucket.next_reconnect()
    assert bucket.next_reconnect() is reconnect, "callers before one reconnect got different futures"
    async with _reading(bucket.watch_prefix(prefix="s.")) as watch:
        assert await watch.next() is None
        client.disconnect()
        assert bucket.connection_lost
        with pytest.raises(KvError, match="connection was lost"):
            await watch.next()
    assert not reconnect.done()
    await client.reconnect()
    assert reconnect.done() and not bucket.connection_lost
    assert bucket.next_reconnect() is not reconnect


async def test_fail_watches_fails_each_open_prefix_watch_with_the_error_given() -> None:
    bucket = FakeKvBucket("t-pw")
    async with _reading(bucket.watch_prefix(prefix="s.")) as watch:
        assert await watch.next() is None
        bucket.fail_watches(KvError("permissions violation"))
        with pytest.raises(KvError, match="permissions violation"):
            await watch.next()
    assert not bucket.connection_lost


async def test_the_double_answers_its_limit_marker_setting_as_the_server_would() -> None:
    client = FakeNatsClient()
    marked = await client.ensure_kv_bucket(name="leases", subject_delete_marker_ttl=timedelta(seconds=5))
    plain = await client.kv_bucket(name="other")
    assert await marked.limit_marker_ttl() == timedelta(seconds=5)
    assert await plain.limit_marker_ttl() is None
