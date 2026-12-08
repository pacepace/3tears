"""``landed_cuts.LandedCuts`` and ``CutClaims(landed=)``: a cut's landed note only rises, the holder announces the
version its listing names under the lease and before the release, and a claim that finds the cut current repairs a
note behind it. The world (one leases bucket, one volume, real writers): ``landed_world``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

from packages.core.tests.unit.collections.landed_world import SCOPE, Replica, cut, world
from threetears.core.collections.cut_claims import Outcome, cut_lease_key
from threetears.core.collections.file_set_files import read_live_positions
from threetears.core.collections.file_sets import FileSetPositions
from threetears.core.collections.landed_cuts import LandedCuts
from threetears.core.coordination import KVLease
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.nats.kv import KvBucketLike


async def _notes() -> tuple[LandedCuts, KvBucketLike]:
    bucket = cast(KvBucketLike, await FakeNatsClient().kv_bucket(name="leases"))
    return LandedCuts(KVLease(None, bucket=bucket, pod_id="pod-a", key_scope=SCOPE, expire_entries=True)), bucket


def test_a_note_sits_beside_the_claim_under_the_same_owner_scope() -> None:
    lease = KVLease(None, bucket=cast(KvBucketLike, object()), pod_id="pod-a", key_scope=SCOPE)
    notes = LandedCuts(lease)
    assert notes.stored_key(cut("TX")) == f"{SCOPE}.file-set-landed.items.2026-autumn.counts.TX"
    assert lease.stored_key(cut_lease_key(cut("TX"))) == f"{SCOPE}.file-set-cut.items.2026-autumn.counts.TX"


async def test_announce_only_raises_the_note_and_a_race_lost_to_a_higher_version_is_success() -> None:
    notes, bucket = await _notes()
    answers = await asyncio.gather(*(notes.announce(cut("TX"), version) for version in (5, 7, 6, 2, 7)))
    assert all(answer >= asked for answer, asked in zip(answers, (5, 7, 6, 2, 7), strict=True))
    assert await bucket.get(key=notes.stored_key(cut("TX"))) == b"7"
    assert await notes.announce(cut("TX"), 3) == 7, "a lower version lowered the note"
    assert await bucket.get(key=notes.stored_key(cut("TX"))) == b"7"
    assert await notes.announce(cut("TX"), 8) == 8
    assert await bucket.get(key=notes.stored_key(cut("TX"))) == b"8"


async def test_a_note_that_is_not_a_version_is_written_over() -> None:
    notes, bucket = await _notes()
    await bucket.put(key=notes.stored_key(cut("TX")), value=b"not a version")
    assert await notes.announce(cut("TX"), 4) == 4
    assert await bucket.get(key=notes.stored_key(cut("TX"))) == b"4"


async def test_the_listing_s_positions_carry_the_live_version_which_their_equality_does_not_compare(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as at:
        version = await at.list_at(cut("NV"), {"items": "i:1"}, {"items": "i:2"}, {"items": "i:3"})
        positions = read_live_positions(at.root, cut("NV").set_name, cut("NV").cut)
    assert positions is not None and positions.version == version == 2
    assert positions == FileSetPositions(start={"items": "i:2"}, reached={"items": "i:3"})


async def test_an_advance_announces_the_version_it_listed_under_the_lease_before_the_release(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        holder = Replica("pod-a", at)
        holder.wanted = {cut("TX"): {"items": "i:2"}}
        made = await holder.claims.claim(cut("TX"), {"items": "i:2"}, advance=holder.advance)
        note = await at.bucket.get_latest(key=holder.notes.stored_key(cut("TX")))
        claim = await at.bucket.get_latest(key=holder.lease.stored_key(cut_lease_key(cut("TX"))))
    assert made.outcome is Outcome.ADVANCED and made.version == 1
    assert note[0] == b"1"
    assert claim[0] is None, "the claim was not released"
    assert note[1] < claim[1], "the note was written after the claim was released"


async def test_a_claim_that_finds_the_cut_current_repairs_a_note_behind_and_never_lowers_one_ahead(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as at:
        listed = await at.list_at(cut("PA"), {"items": "i:1"}, {"items": "i:2"})
        replica = Replica("pod-b", at)
        # the holder that listed version 1 died before it announced: there is no note
        assert await at.note(cut("PA")) is None
        found = await replica.claims.claim(cut("PA"), {"items": "i:2"}, advance=replica.advance)
        repaired = await at.note(cut("PA"))
        await replica.notes.announce(cut("PA"), 5)
        again = await replica.claims.claim(cut("PA"), {"items": "i:2"}, advance=replica.advance)
        kept = await at.note(cut("PA"))
    assert found.outcome is Outcome.CURRENT and found.version == listed == 1
    assert repaired == 1
    assert again.outcome is Outcome.CURRENT and kept == 5
    assert replica.advanced == [], "a current cut was worked on"


class _RefusingNotes:
    """the shared bucket, through a link whose writes of one note fail as an unreachable broker's do."""

    def __init__(self, bucket: FakeKvBucket, note: str) -> None:
        self._bucket = bucket
        self._note = note

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._bucket, name)
        if name not in ("create", "update"):
            return found

        async def write(**kwargs: Any) -> Any:
            if kwargs["key"] == self._note:
                raise ConnectionError("kv is unreachable")
            return await found(**kwargs)

        return write


async def test_a_note_that_cannot_be_written_leaves_the_advance_standing(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("OH"), {"items": "i:1"})
        note = f"{SCOPE}.file-set-landed.items.2026-autumn.counts.OH"
        holder = Replica("pod-a", at, bucket=cast(KvBucketLike, _RefusingNotes(at.bucket, note)))
        holder.wanted = {cut("OH"): {"items": "i:2"}}
        made = await holder.claims.claim(cut("OH"), {"items": "i:2"}, advance=holder.advance)
    assert made.outcome is Outcome.ADVANCED and made.version == 1
    assert holder.advanced == [cut("OH")]
    assert await at.note(cut("OH")) is None
