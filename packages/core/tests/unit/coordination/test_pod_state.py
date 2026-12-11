"""the file sets' lasting state in its own bucket, ``pod-state``, read through to ``leases`` while pods move over
(``threetears.core.coordination.pod_state``; the owner's ruling of 2026-12-11: nothing may crowd a lease out).

Every test runs over 3tears' in-memory KV double, the buckets declared as the hub declares them: a pod binds them
(``create_if_missing=False``) under its own owner scope.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any, cast

import pytest

from threetears.core.collections.cut_claims import CutClaims, CutKey
from threetears.core.collections.cut_updates import SET_POSITION_PREFIX, set_position_key
from threetears.core.collections.failed_cuts import FAILED_CUT_PREFIX, clear_failed, read_failed, record_failed
from threetears.core.collections.landed_cuts import LandedCuts, LandedFollow
from threetears.core.coordination import KVLease
from threetears.core.coordination.pod_state import PodStateBucket
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.nats.errors import KvError
from threetears.nats.kv import KvBucketLike

SCOPE = "tool_pod-a"
SET = "items/2026-autumn/counts"
MARKER_TTL = timedelta(seconds=5)
_WAIT = 10.0


def _cut(name: str) -> CutKey:
    return CutKey(SET, name)


def _note_key(cut: CutKey) -> str:
    return f"{SCOPE}.file-set-landed.{cut.set_name.replace('/', '.')}.{cut.cut}"


def _lease(client: FakeNatsClient, pod_id: str = "pod-a") -> KVLease:
    """a pod's cut lease as the reports pod builds it: the shared ``leases`` bucket, bound only, owner-scoped."""
    return KVLease(client, pod_id=pod_id, create_if_missing=False, key_scope=SCOPE, expire_entries=True)


async def _hub(*, state: bool = True, leases_max: int | None = None, state_max: int | None = None) -> FakeNatsClient:
    """the buckets as the hub declares them: ``leases`` with limit markers, and ``pod-state`` when the hub has it."""
    client = FakeNatsClient()
    await client.ensure_kv_bucket(name="leases", subject_delete_marker_ttl=MARKER_TTL, max_bytes=leases_max)
    if state:
        await client.ensure_kv_bucket(name="pod-state", max_bytes=state_max)
    return client


async def _buckets(client: FakeNatsClient) -> tuple[FakeKvBucket, FakeKvBucket]:
    return await client.kv_bucket(name="leases"), await client.kv_bucket(name="pod-state")


class _Counted:
    """a bucket whose ``get_entry`` calls are counted, every other call passed through."""

    def __init__(self, bucket: FakeKvBucket) -> None:
        self.bucket = bucket
        self.gets = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.bucket, name)

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        self.gets += 1
        return await self.bucket.get_entry(key=key)


async def _fill(bucket: FakeKvBucket, prefix: str) -> int:
    """write keys under ``prefix`` until the bounded bucket refuses one; answers how many it took."""
    taken = 0
    full = False
    while not full:
        try:
            await bucket.put(key=f"{prefix}.filler-{taken}", value=b"x" * 200)
        except KvError:
            full = True
        else:
            taken += 1
    return taken


async def test_new_state_is_written_to_the_pod_state_bucket_only() -> None:
    """(a) a landed note, a failed record and a set position written by a new pod land in ``pod-state``, and
    ``leases`` holds none of them."""
    client = await _hub()
    lease = _lease(client)
    notes = LandedCuts(lease)
    assert await notes.announce(_cut("TX"), 3) == 3
    state = await lease.state_bucket()
    await record_failed(
        state,
        _cut("OH"),
        version=2,
        code="c1",
        pinned={"items": "i:1"},
        error="Boom",
        prefix=lease.stored_key(FAILED_CUT_PREFIX),
    )
    position = set_position_key(SET, prefix=lease.stored_key(SET_POSITION_PREFIX))
    assert await state.create(key=position, value=b"position") is not None
    leases, pod_state = await _buckets(client)
    failed = f"{SCOPE}.{FAILED_CUT_PREFIX}.{SET.replace('/', '.')}.OH"
    for key in (_note_key(_cut("TX")), failed, position):
        assert await pod_state.get(key=key) is not None, key
        assert await leases.get(key=key) is None, key


async def test_a_state_write_given_a_lifetime_is_refused_and_writes_nothing() -> None:
    """Flips if the pod-state bucket takes a per-entry lifetime: the state never lapses (an expiry standing in for an
    epoch is the epoch discipline's ``ttl-safety-net``), so a write asking one raises and lands nowhere."""
    client = await _hub()
    state = await _lease(client).state_bucket()
    assert isinstance(state, PodStateBucket)
    lifetime = timedelta(seconds=30)
    with pytest.raises(ValueError, match="never lapses"):
        await state.put(key=f"{SCOPE}.a", value=b"1", ttl=lifetime)
    with pytest.raises(ValueError, match="never lapses"):
        await state.create(key=f"{SCOPE}.a", value=b"1", ttl=lifetime)
    revision = await state.put(key=f"{SCOPE}.b", value=b"1")
    with pytest.raises(ValueError, match="never lapses"):
        await state.update(key=f"{SCOPE}.b", value=b"2", revision=revision, ttl=lifetime)
    leases, pod_state = await _buckets(client)
    assert await pod_state.get(key=f"{SCOPE}.a") is None and await leases.get(key=f"{SCOPE}.a") is None
    assert await pod_state.get(key=f"{SCOPE}.b") == b"1"


async def test_a_key_only_an_old_pod_wrote_is_found_and_carried_over() -> None:
    """(b) a note and a failed record an old pod left in ``leases`` are read by a new pod; the note is raised in
    ``pod-state`` past the old value, and the old keys are left where an old pod reads them."""
    client = await _hub()
    leases, pod_state = await _buckets(client)
    await leases.put(key=_note_key(_cut("TX")), value=b"5")
    lease = _lease(client)
    old_failed = await record_failed(
        leases,
        _cut("OH"),
        version=2,
        code="c1",
        pinned={"items": "i:4"},
        error="Boom",
        prefix=lease.stored_key(FAILED_CUT_PREFIX),
    )
    notes = LandedCuts(lease)
    assert await notes.read(_cut("TX")) == 5
    assert await notes.announce(_cut("TX"), 4) == 5, "a note never lowers, wherever it was read"
    assert await notes.announce(_cut("TX"), 7) == 7
    assert await pod_state.get(key=_note_key(_cut("TX"))) == b"7"
    assert await leases.get(key=_note_key(_cut("TX"))) == b"5", "an old pod's key was changed or removed"
    state = await lease.state_bucket()
    assert await read_failed(state, _cut("OH"), prefix=lease.stored_key(FAILED_CUT_PREFIX)) == old_failed


async def test_a_key_in_the_pod_state_bucket_is_one_get_and_never_reads_the_leases_bucket() -> None:
    """the hot path keeps its KV calls: a key found in ``pod-state`` is one get, ``leases`` untouched."""
    client = await _hub()
    leases, pod_state = await _buckets(client)
    await pod_state.put(key="k", value=b"v")
    old = _Counted(leases)
    state = _Counted(pod_state)
    bucket = PodStateBucket(cast(KvBucketLike, state), cast(KvBucketLike, old), marker_ttl=MARKER_TTL)
    assert await bucket.get_entry(key="k") is not None
    assert (state.gets, old.gets) == (1, 0)


async def test_a_cleared_failed_record_does_not_come_back_from_the_leases_bucket() -> None:
    """a failed record an old pod wrote, carried over and then cleared, is gone from both buckets: the read that falls
    back to ``leases`` does not bring it back."""
    client = await _hub()
    leases, _ = await _buckets(client)
    lease = _lease(client)
    prefix = lease.stored_key(FAILED_CUT_PREFIX)
    await record_failed(leases, _cut("OH"), version=2, code="c1", pinned={"items": "i:4"}, error="Boom", prefix=prefix)
    state = await lease.state_bucket()
    assert await clear_failed(state, _cut("OH"), upto={"items": "i:5"}, prefix=prefix)
    assert await read_failed(state, _cut("OH"), prefix=prefix) is None
    assert await read_failed(leases, _cut("OH"), prefix=prefix) is None


async def test_a_follow_hears_a_note_written_to_either_bucket() -> None:
    """(c) a replica's follow hears a new pod's note in ``pod-state`` and an old pod's note in ``leases``."""
    client = await _hub()
    leases, _ = await _buckets(client)
    lease = _lease(client, "pod-b")
    claims = CutClaims(lease, listing=cast(Any, object()), landed=LandedCuts(lease))
    heard: list[tuple[CutKey, int]] = []

    async def held(cut: CutKey) -> int | None:
        return max((version for of, version in heard if of == cut), default=None)

    async def landed(cut: CutKey, version: int) -> None:
        heard.append((cut, version))

    follow = LandedFollow(claims, SET, held=held, landed=landed, reclaim=lambda _cut: None)
    task = asyncio.create_task(follow.run())
    try:
        await _until(lambda: follow.caught_up or task.done())
        assert not task.done(), task
        await LandedCuts(_lease(client, "pod-a")).announce(_cut("TX"), 3)
        await leases.put(key=_note_key(_cut("OH")), value=b"4")
        await _until(lambda: len(heard) == 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert set(heard) == {(_cut("OH"), 4), (_cut("TX"), 3)}


async def test_without_the_pod_state_bucket_the_state_stays_in_the_leases_bucket(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """(d) a pod started against a hub that does not declare ``pod-state`` keeps its state in ``leases``, decided once
    and said in one line; nothing is created."""
    client = await _hub(state=False)
    lease = _lease(client)
    with caplog.at_level(logging.WARNING):
        first = await lease.state_bucket()
        again = await lease.state_bucket()
    leases = await client.kv_bucket(name="leases")
    assert first is again is leases
    assert len([r for r in caplog.records if "pod state: no pod-state bucket" in r.getMessage()]) == 1
    await LandedCuts(lease).announce(_cut("TX"), 3)
    assert await leases.get(key=_note_key(_cut("TX"))) == b"3"
    assert not client.bucket_exists("pod-state")


async def test_a_lease_handed_its_bucket_keeps_its_state_in_it() -> None:
    """a lease given its bucket opens nothing else: the state stays where it was."""
    bucket = await FakeNatsClient().kv_bucket(name="leases")
    lease = KVLease(None, bucket=cast(KvBucketLike, bucket), pod_id="pod-a", key_scope=SCOPE, expire_entries=True)
    assert await lease.state_bucket() is bucket


async def test_a_full_leases_bucket_takes_a_landed_note_and_a_full_pod_state_bucket_takes_a_lease() -> None:
    """(e) the reason for the bucket: the state and the leases no longer crowd each other out."""
    client = await _hub(leases_max=64 * 1024, state_max=64 * 1024)
    leases, pod_state = await _buckets(client)
    assert await _fill(leases, f"{SCOPE}.other") > 0
    lease = _lease(client)
    assert await LandedCuts(lease).announce(_cut("TX"), 3) == 3
    assert await pod_state.get(key=_note_key(_cut("TX"))) == b"3"

    client = await _hub(leases_max=64 * 1024, state_max=64 * 1024)
    _, pod_state = await _buckets(client)
    assert await _fill(pod_state, f"{SCOPE}.file-set-landed") > 0
    lease = _lease(client)
    handle = await lease.acquire("claim.TX", ttl_seconds=30, max_wait_seconds=0)
    await handle.release()


async def _until(condition: Any) -> None:
    async def ask() -> None:
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(ask(), timeout=_WAIT)
