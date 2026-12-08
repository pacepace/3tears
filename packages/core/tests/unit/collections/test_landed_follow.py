"""``landed_cuts.LandedFollow``: a replica that skipped a claimed cut hears the holder land it, and when the holder
releases without landing, or dies, the follow takes the cut over through the same ``CutClaims`` path; renewals cost
nothing, a late start acts only on newer notes, and a reconnect loses nothing. The world (one leases bucket declared
with limit markers, one volume, real writers): ``landed_world``.

The holder is replica ``pod-a``; ``pod-b`` skipped the cut (``Outcome.HELD_ELSEWHERE``) and follows the set. A dead
holder is a claim taken with ``KVLease.acquire`` and never renewed: its key lapses when the bucket's clock passes its
per-key TTL (``FakeKvBucket.advance_clock``), and the bucket's ``MaxAge`` marker tells every watcher.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from packages.core.tests.unit.collections.landed_world import SET, Replica, World, cut, following, until, world
from threetears.core.collections.cut_claims import CutClaims, CutKey, CutPosition, CutStanding, cut_lease_key
from threetears.core.collections.landed_cuts import LandedFollow

_WANTED = {"items": "i:2"}
_TTL = timedelta(seconds=30)


async def _dead_holder(at: World, of: CutKey) -> None:
    """a holder that took the cut's claim and died: its key is written with the lease's TTL and never renewed."""
    dead = Replica("pod-dead", at)
    await dead.lease.acquire(cut_lease_key(of), ttl_seconds=int(_TTL.total_seconds()), max_wait_seconds=0)


async def test_a_replica_that_skipped_the_cut_hears_it_landed_and_its_callback_runs_once(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        gate = asyncio.Event()
        a, b = Replica("pod-a", at, gate=gate), Replica("pod-b", at)
        b.versions[cut("TX")] = 0
        async with following(a), following(b):
            work = asyncio.create_task(a.pass_over({cut("TX"): _WANTED}))
            await asyncio.wait_for(a.started.wait(), timeout=10)
            await b.pass_over({cut("TX"): _WANTED})
            assert b.ended(cut("TX")) == ["held_elsewhere"]
            gate.set()
            await work
            await until(lambda: bool(b.landed) and len(b.ended(cut("TX"))) == 2, "the landing and the end heard")
    assert a.ended(cut("TX")) == ["advanced"] and a.advanced == [cut("TX")]
    assert b.landed == [(cut("TX"), 1)], "the landed callback did not run exactly once"
    # the claim's end was heard too: the follow claimed the cut and found it current, doing no work
    assert b.ended(cut("TX")) == ["held_elsewhere", "current"] and b.advanced == []
    assert a.landed == [], "the holder was told of its own landing"
    assert await at.note(cut("TX")) == 1


async def test_a_holder_whose_work_fails_releases_and_the_skipper_takes_the_cut_over(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        gate = asyncio.Event()
        a, b = Replica("pod-a", at, gate=gate), Replica("pod-b", at)
        a.fail = True
        b.versions[cut("TX")] = 0
        async with following(a), following(b):
            work = asyncio.create_task(a.pass_over({cut("TX"): _WANTED}))
            await asyncio.wait_for(a.started.wait(), timeout=10)
            await b.pass_over({cut("TX"): _WANTED})
            gate.set()
            await work
            await until(lambda: len(b.ended(cut("TX"))) == 2, "the skipper took the cut over")
        # announced under the take-over's claim, before its end was said
        assert await at.note(cut("TX")) == 1
    assert a.ended(cut("TX")) == ["failed"]
    assert b.ended(cut("TX")) == ["held_elsewhere", "advanced"] and b.advanced == [cut("TX")]
    assert b.landed == [], "the skipper was told of a landing it made itself"
    assert a.ended(cut("TX")) == ["failed"], "the failed holder took its own released claim over"


async def test_a_holder_that_dies_loses_its_key_by_the_ttl_and_the_skipper_takes_the_cut_over(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        b = Replica("pod-b", at)
        async with following(b):
            await _dead_holder(at, cut("TX"))
            await b.pass_over({cut("TX"): _WANTED})
            assert b.ended(cut("TX")) == ["held_elsewhere"]
            at.bucket.advance_clock(_TTL - timedelta(seconds=1))
            await asyncio.sleep(0.05)
            assert b.ended(cut("TX")) == ["held_elsewhere"], "the skipper acted before the holder's key went"
            at.bucket.advance_clock(timedelta(seconds=1))
            await until(lambda: len(b.ended(cut("TX"))) == 2, "the skipper took the dead holder's cut over")
    assert b.ended(cut("TX")) == ["held_elsewhere", "advanced"] and b.advanced == [cut("TX")]


async def test_a_holder_that_dies_after_listing_before_announcing_is_repaired_and_the_skipper_told(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        b = Replica("pod-b", at)
        b.versions[cut("TX")] = 0
        async with following(b):
            await _dead_holder(at, cut("TX"))
            await b.pass_over({cut("TX"): _WANTED})
            # the dead holder listed version 1, reaching what the skipper wants, and died before it announced
            await at.list_more(cut("TX"), _WANTED)
            assert await at.note(cut("TX")) is None
            at.bucket.advance_clock(_TTL)
            await until(lambda: bool(b.landed), "the skipper was told of the repaired note")
    assert b.ended(cut("TX")) == ["held_elsewhere", "current"] and b.advanced == []
    assert b.landed == [(cut("TX"), 1)]
    assert await at.note(cut("TX")) == 1


async def test_renewals_of_a_held_cut_call_nothing(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        a, b = Replica("pod-a", at), Replica("pod-b", at)
        async with following(b):
            handle = await a.lease.acquire(cut_lease_key(cut("TX")), ttl_seconds=30, max_wait_seconds=0)
            await b.pass_over({cut("TX"): _WANTED})
            for _ in range(6):
                await handle.refresh()
            await asyncio.sleep(0.05)
            assert b.ended(cut("TX")) == ["held_elsewhere"], "a renewal started a take-over"
            await handle.release()
            await until(lambda: len(b.ended(cut("TX"))) == 2, "the release was heard")
    assert b.ended(cut("TX")) == ["held_elsewhere", "advanced"] and b.landed == []


async def test_a_follow_started_late_replays_and_acts_only_on_notes_above_what_it_holds(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        for name in ("TX", "PA", "OH"):
            await at.list_at(cut(name), {"items": "i:1"})
        a, b = Replica("pod-a", at), Replica("pod-b", at)
        await a.notes.announce(cut("TX"), 3)
        await a.notes.announce(cut("PA"), 1)
        await a.notes.announce(cut("OH"), 2)
        b.versions = {cut("TX"): 3, cut("PA"): 0, cut("OH"): 2}
        await _dead_holder(at, cut("OH"))
        async with following(b):
            await until(lambda: bool(b.landed), "the newer note was acted on")
            # the claim it never skipped ends: nothing to take over
            at.bucket.advance_clock(_TTL)
            await asyncio.sleep(0.05)
    assert b.landed == [(cut("PA"), 1)]
    assert b.ended(cut("OH")) == [], "a claim this replica never skipped was taken over"


async def test_a_reconnect_mid_hold_loses_neither_the_landing_nor_the_end(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        gate = asyncio.Event()
        a, b = Replica("pod-a", at, gate=gate), Replica("pod-b", at)
        b.versions[cut("TX")] = 0
        async with following(b):
            work = asyncio.create_task(a.pass_over({cut("TX"): _WANTED}))
            await asyncio.wait_for(a.started.wait(), timeout=10)
            await b.pass_over({cut("TX"): _WANTED})
            # the skipper's connection blips while the holder lands and lets go: both pushes are lost
            at.bucket.lose_watch_pushes()
            gate.set()
            await work
            await asyncio.sleep(0.05)
            assert b.landed == [] and b.ended(cut("TX")) == ["held_elsewhere"]
            await at.client.reconnect()
            await until(lambda: bool(b.landed) and len(b.ended(cut("TX"))) == 2, "the catch-up was heard")
    assert b.landed == [(cut("TX"), 1)]
    assert b.ended(cut("TX")) == ["held_elsewhere", "current"] and b.advanced == []


async def test_a_fault_in_one_cut_s_callback_fails_that_cut_and_the_follow_goes_on(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        b = Replica("pod-b", at)
        b.landed_fails = True
        async with following(b) as follow:
            await b.notes.announce(cut("TX"), 1)
            await until(lambda: b.landed == [(cut("TX"), 1)], "the failing callback ran")
            b.landed_fails = False
            await b.notes.announce(cut("PA"), 4)
            await until(lambda: (cut("PA"), 4) in b.landed, "the follow went on to the next cut")
            assert follow.caught_up
    assert b.versions == {cut("PA"): 4}


async def test_a_follow_of_claims_that_announce_nothing_is_refused(tmp_path: Path) -> None:
    async def advance(of: CutKey, standing: CutStanding) -> CutPosition | None:
        return None

    async with world(tmp_path) as at:
        b = Replica("pod-b", at)
        silent = CutClaims(b.lease, listing=b.writer, advance=advance)
        with pytest.raises(ValueError, match=r"landed=LandedCuts\(lease\)"):
            LandedFollow(silent, SET, held=b.held, landed=b.on_landed, wanted=b.wanted_of)
