"""``ParkedWrites``: an extra write that failed is parked in NATS and done again until it lands (rulings 2026-12-03).

Over the in-memory KV double and a real ``KVLease``, so compare-and-swap, revisions, the bucket's bound and the lease
are the genuine article. Every test runs in VIRTUAL time (:mod:`threetears.core.testing.virtual_time`): the retrier's waits (1 s doubling to
60 s) and the lease's renewals are on the event loop's clock, so many rounds cost no wall-clock time.

The module is new in 0.96.6: there is no "before" to show these failing on, except the three hand-over tests (a holder
that stops or loses its lease with entries left, Critic R-2), each shown failing on the code before their fix.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from prometheus_client import REGISTRY

from threetears.core.coordination.lease import KVLease, LeaseUnavailable
from threetears.core.coordination.parked_writes import (
    MAX_PARKED_PAYLOAD_BYTES,
    PARKED_WRITES_MAX_BYTES,
    STUCK_AFTER_TRIES,
    ParkedWrites,
    ParkedWritesUnavailableError,
)
from threetears.core.testing import in_virtual_time
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.core.utils.pg_pool_acquire import PoolAcquireTimeoutError
from threetears.nats.subject_permissions import PARKED_WRITES_BUCKET


def _busy() -> BaseException:
    return PoolAcquireTimeoutError(pool_name="l3", max_size=4, in_use=4, waited_seconds=30.0, limit_seconds=30.0)


def _broken() -> BaseException:
    return RuntimeError("the table is gone")


class _Redo:
    """a kind's redo that records each call (key, payload, loop time) and fails as told."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, float]] = []
        self.fail: Callable[[], BaseException] | None = None
        self.fail_times = 0
        self.gate: asyncio.Event | None = None
        self.during: Callable[[], Awaitable[None]] | None = None
        self.cancelled = False

    async def __call__(self, key: str, payload: bytes) -> None:
        self.calls.append((key, payload, asyncio.get_running_loop().time()))
        during, self.during = self.during, None
        if during is not None:
            await during()
        if self.gate is not None:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.fail is not None and self.fail_times != 0:
            self.fail_times -= 1
            raise self.fail()


def _parked(client: FakeNatsClient, pod: str, **kwargs: Any) -> ParkedWrites:
    return ParkedWrites(client, lease=KVLease(client, pod_id=pod), replicas=None, **kwargs)


async def _bucket(client: FakeNatsClient) -> FakeKvBucket:
    return await client.kv_bucket(name=PARKED_WRITES_BUCKET)


async def _stored(client: FakeNatsClient) -> list[dict[str, Any]]:
    """every entry as stored, decoded as an operator reading the bucket would."""
    bucket = await _bucket(client)
    found: list[dict[str, Any]] = []
    for key in await bucket.list_keys(prefix="e."):
        value = await bucket.get(key=key)
        if value is not None:
            held = json.loads(value)
            held["payload"] = base64.b64decode(held["payload"])
            found.append(held)
    return found


async def _until(check: Callable[[], Awaitable[bool]], *, within: float = 3600.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    while not await check():
        assert loop.time() < deadline, "the condition was not reached in time"
        await asyncio.sleep(0.5)


def _metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@in_virtual_time
async def test_the_bucket_is_declared_on_memory_and_bounded() -> None:
    client = FakeNatsClient()
    parked = _parked(client, "a")
    await parked.start()
    try:
        bucket = await _bucket(client)
        assert bucket.storage == "memory"
        assert bucket.max_bytes == PARKED_WRITES_MAX_BYTES
        assert PARKED_WRITES_BUCKET in client.remembered_declarations
    finally:
        await parked.stop()


@in_virtual_time
async def test_start_refuses_when_the_bucket_cannot_be_declared() -> None:
    client = FakeNatsClient()
    parked = ParkedWrites(client, lease=KVLease(client, pod_id="a"), replicas=0)
    with pytest.raises(ParkedWritesUnavailableError, match="To fix"):
        await parked.start()


@in_virtual_time
async def test_a_parked_write_is_done_again_and_its_entry_goes() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    parked = _parked(client, "a")
    parked.register("agent-grants", redo)
    landed = _metric("parked_write_landed_total", kind="agent-grants")
    await parked.start()
    try:
        assert await parked.park("agent-grants", "agent-1", b"note")

        async def gone() -> bool:
            return not await _stored(client)

        await _until(gone)
        assert [(key, payload) for key, payload, _ in redo.calls] == [("agent-1", b"note")]
        assert _metric("parked_write_landed_total", kind="agent-grants") == landed + 1
    finally:
        await parked.stop()


@in_virtual_time
async def test_the_same_kind_and_key_parked_twice_is_one_entry_with_the_later_payload() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    redo.fail, redo.fail_times = _busy, -1
    parked = _parked(client, "a")
    parked.register("digest", redo)
    await parked.start()
    try:
        assert await parked.park("digest", "schema.table", b"first")
        assert await parked.park("digest", "schema.table", b"second")
        stored = await _stored(client)
        assert len(stored) == 1
        assert stored[0]["payload"] == b"second"
    finally:
        await parked.stop()


@in_virtual_time
async def test_a_record_kind_keeps_each_record_and_never_replaces_one() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    redo.fail, redo.fail_times = _busy, -1
    parked = _parked(client, "a")
    parked.register("audit-row", redo, records=True)
    await parked.start()
    try:
        assert await parked.park("audit-row", "row-1", b"row one")
        assert await parked.park("audit-row", "row-2", b"row two")
        assert await parked.park("audit-row", "row-1", b"another row under the same id")
        stored = sorted((held["key"], held["payload"]) for held in await _stored(client))
        assert stored == [("row-1", b"row one"), ("row-2", b"row two")]
    finally:
        await parked.stop()


@in_virtual_time
async def test_busy_failures_never_reach_the_stuck_pile() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    redo.fail, redo.fail_times = _busy, -1
    parked = _parked(client, "a")
    parked.register("epoch-bump", redo)
    busy = _metric("parked_write_tries_failed_total", kind="epoch-bump", reason="busy")
    await parked.start()
    try:
        assert await parked.park("epoch-bump", "t1", b"")

        async def many() -> bool:
            return len(redo.calls) >= 3 * STUCK_AFTER_TRIES

        await _until(many, within=4 * 3600.0)
        (held,) = await _stored(client)
        assert held["tries"] == 0
        assert held["stuck"] is False
        assert (await parked.stuck()).entries == ()
        assert _metric("parked_write_tries_failed_total", kind="epoch-bump", reason="busy") >= busy + 30
    finally:
        await parked.stop()


@in_virtual_time
async def test_other_failures_reach_the_stuck_pile_at_the_limit_and_are_not_tried_again() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    redo.fail, redo.fail_times = _broken, -1
    parked = _parked(client, "a")
    parked.register("cleanup", redo)
    stuck_before = _metric("parked_write_stuck_total", kind="cleanup")
    await parked.start()
    try:
        assert await parked.park("cleanup", "k1", b"")

        async def stuck() -> bool:
            return bool((await parked.stuck()).entries)

        await _until(stuck)
        assert len(redo.calls) == STUCK_AFTER_TRIES
        (entry,) = (await parked.stuck()).entries
        assert (entry.kind, entry.key, entry.tries, entry.stuck) == ("cleanup", "k1", STUCK_AFTER_TRIES, True)
        assert entry.last_error is not None and "the table is gone" in entry.last_error
        assert _metric("parked_write_stuck_total", kind="cleanup") == stuck_before + 1
        assert _metric("parked_write_entries", kind="cleanup", state="stuck") == 1
        await asyncio.sleep(3600.0)
        assert len(redo.calls) == STUCK_AFTER_TRIES
        # a later park of the same kind and key leaves it stuck: nothing but a person takes it out
        assert await parked.park("cleanup", "k1", b"again")
        await asyncio.sleep(600.0)
        assert len(redo.calls) == STUCK_AFTER_TRIES
        assert len((await parked.stuck()).entries) == 1
    finally:
        await parked.stop()
    assert _metric("parked_write_entries", kind="cleanup", state="stuck") == 0


@in_virtual_time
async def test_a_stuck_entry_is_rerun_or_dropped_by_a_person() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    redo.fail, redo.fail_times = _broken, 2 * STUCK_AFTER_TRIES
    parked = _parked(client, "a")
    parked.register("grants", redo)
    await parked.start()
    try:
        assert await parked.park("grants", "a1", b"")
        assert await parked.park("grants", "a2", b"")

        async def both_stuck() -> bool:
            return len((await parked.stuck()).entries) == 2

        await _until(both_stuck)
        assert not await parked.drop("grants", "nobody")
        assert await parked.drop("grants", "a2")
        assert await parked.rerun("grants", "a1")

        async def gone() -> bool:
            return not await _stored(client)

        await _until(gone)
        assert (await parked.stuck()).entries == ()
        assert not await parked.rerun("grants", "a1")
    finally:
        await parked.stop()


@in_virtual_time
async def test_the_stuck_pile_is_read_in_pages() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    redo.fail, redo.fail_times = _broken, -1
    parked = _parked(client, "a")
    parked.register("grants", redo)
    await parked.start()
    try:
        for name in ("a", "b", "c"):
            assert await parked.park("grants", name, b"")

        async def all_stuck() -> bool:
            return len((await parked.stuck()).entries) == 3

        await _until(all_stuck)
        first = await parked.stuck(limit=2)
        assert len(first.entries) == 2 and first.next_after is not None
        second = await parked.stuck(after=first.next_after, limit=2)
        assert len(second.entries) == 1 and second.next_after is None
        assert sorted(entry.key for entry in (*first.entries, *second.entries)) == ["a", "b", "c"]
    finally:
        await parked.stop()


@in_virtual_time
async def test_an_entry_parked_again_during_its_own_redo_is_not_deleted_by_that_redo() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    parked = _parked(client, "a")
    parked.register("grants", redo)

    async def park_again() -> None:
        assert await parked.park("grants", "a1", b"newer")

    redo.during = park_again
    await parked.start()
    try:
        assert await parked.park("grants", "a1", b"older")

        async def gone() -> bool:
            return not await _stored(client)

        await _until(gone)
        assert [payload for _, payload, _ in redo.calls] == [b"older", b"newer"]
    finally:
        await parked.stop()


@in_virtual_time
async def test_a_new_replica_resumes_from_the_bucket_alone() -> None:
    client = FakeNatsClient()
    first_redo = _Redo()
    first_redo.fail, first_redo.fail_times = _broken, -1
    first = _parked(client, "a")
    first.register("grants", first_redo)
    await first.start()
    assert await first.park("grants", "a1", b"note")

    async def tried_three() -> bool:
        return len(first_redo.calls) >= 3

    await _until(tried_three)
    await first.stop()
    (held,) = await _stored(client)
    tries = held["tries"]
    assert tries >= 3

    second_redo = _Redo()
    second = _parked(client, "b")
    second.register("grants", second_redo)
    await second.start()
    try:

        async def gone() -> bool:
            return not await _stored(client)

        await _until(gone)
        assert [(key, payload) for key, payload, _ in second_redo.calls] == [("a1", b"note")]
    finally:
        await second.stop()


@in_virtual_time
async def test_only_the_lease_holder_works_the_entries() -> None:
    client = FakeNatsClient()
    gate = asyncio.Event()
    redos = (_Redo(), _Redo())
    replicas = (_parked(client, "a"), _parked(client, "b"))
    for parked, redo in zip(replicas, redos, strict=True):
        redo.gate = gate
        parked.register("grants", redo)
        await parked.start()
    try:
        assert await replicas[0].park("grants", "a1", b"")
        await asyncio.sleep(120.0)
        assert sorted(len(redo.calls) for redo in redos) == [0, 1]
        gate.set()

        async def gone() -> bool:
            return not await _stored(client)

        await _until(gone)
        assert sum(len(redo.calls) for redo in redos) == 1
    finally:
        for parked in replicas:
            await parked.stop()


@in_virtual_time
async def test_a_park_that_cannot_be_stored_is_counted_lost_and_never_raises() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    parked = _parked(client, "a")
    parked.register("grants", redo)
    assert not await parked.park("grants", "a1", b"")  # before start
    await parked.start()
    try:
        bucket = await _bucket(client)
        could_not = _metric("parked_write_lost_total", kind="grants", reason="could_not_park")
        bucket.become_unreachable(ConnectionError("nats is down"))
        assert not await parked.park("grants", "a1", b"")
        bucket.become_reachable()
        assert _metric("parked_write_lost_total", kind="grants", reason="could_not_park") == could_not + 1

        too_large = _metric("parked_write_lost_total", kind="grants", reason="too_large")
        assert not await parked.park("grants", "a1", b"x" * (MAX_PARKED_PAYLOAD_BYTES + 1))
        assert not await parked.park("grants", "k" * 300, b"")
        assert _metric("parked_write_lost_total", kind="grants", reason="too_large") == too_large + 2

        unregistered = _metric("parked_write_lost_total", kind="unregistered", reason="not_registered")
        assert not await parked.park("never-registered", "a1", b"")
        assert _metric("parked_write_lost_total", kind="unregistered", reason="not_registered") == unregistered + 1
        assert await _stored(client) == []
    finally:
        await parked.stop()


@in_virtual_time
async def test_a_full_bucket_refuses_a_park_and_evicts_nothing() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    redo.fail, redo.fail_times = _busy, -1
    parked = _parked(client, "a", max_bytes=4096)
    parked.register("audit-row", redo, records=True)
    await parked.start()
    try:
        results = [await parked.park("audit-row", f"row-{index}", b"r" * 400) for index in range(20)]
        assert results[0] and not results[-1]
        kept = sum(results)
        assert len(await _stored(client)) == kept
    finally:
        await parked.stop()


@in_virtual_time
async def test_an_entry_of_a_kind_not_registered_here_is_left_alone() -> None:
    client = FakeNatsClient()
    newer_redo = _Redo()
    newer_redo.fail, newer_redo.fail_times = _busy, -1
    newer = _parked(client, "a")
    newer.register("new-kind", newer_redo)
    await newer.start()
    assert await newer.park("new-kind", "k1", b"note")
    await newer.stop()

    older = _parked(client, "b")
    older.register("grants", _Redo())
    await older.start()
    try:
        await asyncio.sleep(3600.0)
        (held,) = await _stored(client)
        assert (held["kind"], held["tries"], held["stuck"]) == ("new-kind", 0, False)
        assert _metric("parked_write_unknown_kind_entries") == 1
    finally:
        await older.stop()


async def _stuck_pile_on(parked: ParkedWrites, redo: _Redo, kind: str, key: str) -> None:
    """park one entry whose redo always fails for a reason other than busy, and wait for the stuck pile to take it."""
    redo.fail, redo.fail_times = _broken, -1
    assert await parked.park(kind, key, b"")

    async def stuck() -> bool:
        return bool((await parked.stuck()).entries)

    await _until(stuck)


@in_virtual_time
async def test_a_holder_that_stops_with_a_stuck_pile_hands_it_to_another_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """a rolling deploy: the new replica starts while the old holder still holds the lease, then the old one stops."""
    client = FakeNatsClient()
    old_redo, new_redo = _Redo(), _Redo()
    old = _parked(client, "old")
    old.register("cleanup", old_redo)
    await old.start()
    new = _parked(client, "new")
    new.register("cleanup", new_redo)
    try:
        await _stuck_pile_on(old, old_redo, "cleanup", "k1")
        await new.start()
        # the new replica's ring is heard; the old holder keeps the lease and the pile, and the new one stops asking
        await asyncio.sleep(120.0)
        assert _metric("parked_write_entries", kind="cleanup", state="stuck") == 1
        rounds: list[float] = []
        bucket = await _bucket(client)
        listing = bucket.list_keys

        async def counted(*, prefix: str = "") -> list[str]:
            if prefix == "e.":
                rounds.append(asyncio.get_running_loop().time())
            return await listing(prefix=prefix)

        monkeypatch.setattr(bucket, "list_keys", counted)
        await old.stop()

        async def handed_over() -> bool:
            return _metric("parked_write_entries", kind="cleanup", state="stuck") == 1

        await _until(handed_over, within=600.0)
        assert await KVLease(client, pod_id="probe").holder(new.lease_key) == "new"
        # the pile is kept and counted, never worked on its own: no round runs after the hand-over's
        handed = len(rounds)
        await asyncio.sleep(3600.0)
        assert len(rounds) == handed, "rounds kept running while only a stuck entry was left"
        assert handed <= 2
        assert new_redo.calls == []
        assert _metric("parked_write_entries", kind="cleanup", state="stuck") == 1
    finally:
        await new.stop()
        await old.stop()


@in_virtual_time
async def test_a_holder_that_loses_its_lease_with_a_waiting_entry_works_it_again_alone() -> None:
    """one replica: its lease is lost while an entry waits, and nothing is parked after."""
    client = FakeNatsClient()
    redo = _Redo()
    redo.gate = asyncio.Event()
    redo.fail, redo.fail_times = _busy, 1
    parked = _parked(client, "a")
    parked.register("grants", redo)
    await parked.start()
    try:
        assert await parked.park("grants", "a1", b"")

        async def running() -> bool:
            return bool(redo.calls)

        await _until(running)
        lease = KVLease(client, pod_id="probe")
        leases = await lease.bucket()
        assert await leases.delete(key=lease.stored_key(parked.lease_key))
        await asyncio.sleep(30.0)  # the next renewal finds the entry gone: the lease is lost
        redo.gate.set()  # the redo in flight fails busy, so the entry still waits

        async def gone() -> bool:
            return not await _stored(client)

        await _until(gone, within=600.0)
        assert len(redo.calls) == 2
    finally:
        await parked.stop()


@in_virtual_time
async def test_an_unknown_kind_held_by_an_older_replica_is_worked_by_a_newer_one_once_it_stops() -> None:
    """a rolling upgrade: the older holder cannot work the new kind; once it stops, the replica that knows it does."""
    client = FakeNatsClient()
    parker_redo = _Redo()
    parker_redo.fail, parker_redo.fail_times = _busy, -1
    parker = _parked(client, "parker")
    parker.register("new-kind", parker_redo)
    await parker.start()
    assert await parker.park("new-kind", "k1", b"note")
    await parker.stop()

    older = _parked(client, "older")
    older.register("grants", _Redo())
    await older.start()
    newer_redo = _Redo()
    newer = _parked(client, "newer")
    newer.register("new-kind", newer_redo)
    try:
        await asyncio.sleep(120.0)
        assert await KVLease(client, pod_id="probe").holder(older.lease_key) == "older"
        await newer.start()
        await asyncio.sleep(120.0)
        assert newer_redo.calls == []  # the older replica still holds the lease
        await older.stop()

        async def gone() -> bool:
            return not await _stored(client)

        await _until(gone, within=600.0)
        assert [(key, payload) for key, payload, _ in newer_redo.calls] == [("k1", b"note")]
    finally:
        await newer.stop()
        await older.stop()


@in_virtual_time
async def test_waits_double_from_one_second_to_a_minute_and_start_again_after_a_landing() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    redo.fail, redo.fail_times = _busy, 8
    parked = _parked(client, "a")
    parked.register("grants", redo)
    await parked.start()
    try:
        assert await parked.park("grants", "a1", b"")

        async def gone() -> bool:
            return not await _stored(client)

        await _until(gone)
        times = [at for _, _, at in redo.calls]
        assert [round(b - a) for a, b in zip(times, times[1:], strict=False)] == [1, 2, 4, 8, 16, 32, 60, 60]

        redo.calls.clear()
        redo.fail_times = 2
        assert await parked.park("grants", "a1", b"")
        await _until(gone)
        times = [at for _, _, at in redo.calls]
        assert [round(b - a) for a, b in zip(times, times[1:], strict=False)] == [1, 2]
    finally:
        await parked.stop()


@in_virtual_time
async def test_stop_cancels_a_redo_in_flight_and_lets_the_lease_go() -> None:
    client = FakeNatsClient()
    redo = _Redo()
    redo.gate = asyncio.Event()
    parked = _parked(client, "a")
    parked.register("grants", redo)
    await parked.start()
    assert await parked.park("grants", "a1", b"")

    async def running() -> bool:
        return bool(redo.calls)

    await _until(running)
    await parked.stop()
    assert redo.cancelled
    other = KVLease(client, pod_id="b")
    try:
        handle = await other.acquire(parked.lease_key, ttl_seconds=15, max_wait_seconds=0)
    except LeaseUnavailable:
        pytest.fail("the stopped retrier still holds its lease")
    await handle.release()
    # the entry stays for the next replica
    assert len(await _stored(client)) == 1
