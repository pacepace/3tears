"""``landed_cuts.LandedFollow``: a replica that skipped a claimed cut hears the holder land it, and when the holder
releases without landing what it wanted, or dies, the follow hands the cut back (``reclaim``) exactly once and the
replica's next pass claims it through the same ``CutClaims``; a normal landing hands nothing back, renewals cost
nothing, a late start acts only on newer notes, a reconnect loses nothing, a disconnect ends nothing (the follow resumes
on the reconnect), and a watch failure while connected ends ``run()`` with the error. The world (one leases bucket declared
with limit markers, one volume, real writers): ``landed_world``.

The holder is replica ``pod-a``; ``pod-b`` skipped the cut (``Outcome.HELD_ELSEWHERE``) and follows the set. A dead
holder is a claim taken with ``KVLease.acquire`` and never renewed: its key lapses when the bucket's clock passes its
per-key TTL (``FakeKvBucket.advance_clock``), and the bucket's ``MaxAge`` marker tells every watcher.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest

from packages.core.tests.unit.collections.landed_world import SET, Replica, World, cut, following, until, world
from threetears.core.collections.cut_claims import CutClaims, CutKey, CutOutcome, cut_lease_key
from threetears.core.collections.landed_cuts import LandedFollow
from threetears.core.testing.kv import FakeNatsClient
from threetears.nats.errors import KvConfigMismatch, KvError
from threetears.nats.kv import KvBucketLike

_WANTED = {"items": "i:2"}
_TTL = timedelta(seconds=30)
#: the leading segments ``SET`` shares with its sibling sets
_SEASON = SET.rsplit("/", 1)[0]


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
            await until(lambda: bool(b.landed), "the landing heard")
            # the claim's end is heard too; a normal landing hands nothing back
            await asyncio.sleep(0.05)
    assert a.ended(cut("TX")) == ["advanced"] and a.advanced == [cut("TX")]
    assert b.landed == [(cut("TX"), 1)], "the landed callback did not run exactly once"
    assert b.reclaimed == [], "a normal landing handed the cut back"
    assert b.ended(cut("TX")) == ["held_elsewhere"] and b.advanced == []
    assert a.landed == [] and a.reclaimed == [], "the holder was told of its own landing or claim"
    assert await at.note(cut("TX")) == 1


async def test_a_holder_whose_work_fails_releases_and_the_cut_is_handed_back_once_and_claimed_in_the_next_pass(
    tmp_path: Path,
) -> None:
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
            await until(lambda: bool(b.reclaimed), "the cut was handed back")
            # the follow ran no work of its own: nothing claimed until the replica's own pass
            assert b.ended(cut("TX")) == ["held_elsewhere"] and b.advanced == []
            await b.next_pass()
            # announced under the pass's claim, before its end was said
            assert await at.note(cut("TX")) == 1
            await asyncio.sleep(0.05)
    assert a.ended(cut("TX")) == ["failed"]
    assert b.reclaimed == [cut("TX")], "the cut was not handed back exactly once"
    assert b.ended(cut("TX")) == ["held_elsewhere", "advanced"] and b.advanced == [cut("TX")]
    assert b.landed == [], "the skipper was told of a landing it made itself"
    assert a.reclaimed == [], "the failed holder was handed its own released claim"


async def test_a_holder_that_dies_loses_its_key_by_the_ttl_and_the_cut_is_handed_back(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        b = Replica("pod-b", at)
        async with following(b):
            await _dead_holder(at, cut("TX"))
            await b.pass_over({cut("TX"): _WANTED})
            assert b.ended(cut("TX")) == ["held_elsewhere"]
            at.bucket.advance_clock(_TTL - timedelta(seconds=1))
            await asyncio.sleep(0.05)
            assert b.reclaimed == [], "the cut was handed back before the holder's key went"
            at.bucket.advance_clock(timedelta(seconds=1))
            await until(lambda: bool(b.reclaimed), "the dead holder's cut was handed back")
            await b.next_pass()
    assert b.reclaimed == [cut("TX")]
    assert b.ended(cut("TX")) == ["held_elsewhere", "advanced"] and b.advanced == [cut("TX")]


async def test_a_holder_that_dies_after_listing_before_announcing_is_handed_back_repaired_and_the_skipper_told(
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
            # the listing reaches what the skipper wanted but the note does not name it: handed back
            await until(lambda: bool(b.reclaimed), "the cut was handed back")
            assert b.landed == []
            await b.next_pass()
            await until(lambda: bool(b.landed), "the skipper was told of the repaired note")
    assert b.reclaimed == [cut("TX")]
    assert b.ended(cut("TX")) == ["held_elsewhere", "current"] and b.advanced == []
    assert b.landed == [(cut("TX"), 1)]
    assert await at.note(cut("TX")) == 1


async def test_a_skip_pushed_before_the_follow_runs_whose_holder_released_before_the_replay_is_handed_back_once(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        gate = asyncio.Event()
        a, b = Replica("pod-a", at, gate=gate), Replica("pod-b", at)
        a.fail = True
        b.versions[cut("TX")] = 0
        # built (so the skip is pushed to it) but not yet running
        follow = b.follow()
        work = asyncio.create_task(a.pass_over({cut("TX"): _WANTED}))
        await asyncio.wait_for(a.started.wait(), timeout=10)
        await b.pass_over({cut("TX"): _WANTED})
        gate.set()
        await work
        # the holder failed and let go before the follow's replay: the replay never shows the key
        assert a.ended(cut("TX")) == ["failed"]
        async with following(b, follow):
            await until(lambda: bool(b.reclaimed), "the skip recorded before run() was handed back")
            await asyncio.sleep(0.05)
    assert b.reclaimed == [cut("TX")], "the cut was not handed back exactly once"
    assert b.landed == [] and b.ended(cut("TX")) == ["held_elsewhere"]


async def test_a_skip_pushed_before_the_follow_runs_whose_holder_landed_before_the_replay_is_not_handed_back(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        gate = asyncio.Event()
        a, b = Replica("pod-a", at, gate=gate), Replica("pod-b", at)
        b.versions[cut("TX")] = 0
        follow = b.follow()
        work = asyncio.create_task(a.pass_over({cut("TX"): _WANTED}))
        await asyncio.wait_for(a.started.wait(), timeout=10)
        await b.pass_over({cut("TX"): _WANTED})
        gate.set()
        await work
        assert a.ended(cut("TX")) == ["advanced"]
        async with following(b, follow):
            await until(lambda: bool(b.landed), "the landing was heard at the replay")
            # the skip is settled at the catch-up too: the holder landed what it wanted, so nothing is handed back
            await asyncio.sleep(0.05)
    assert b.landed == [(cut("TX"), 1)]
    assert b.reclaimed == [], "a normal landing before the replay handed the cut back"


async def test_one_follow_over_a_common_prefix_hears_every_set_under_it_on_two_watches(tmp_path: Path) -> None:
    counts, totals = CutKey(f"{_SEASON}/counts", "TX"), CutKey(f"{_SEASON}/totals", "PA")
    outside = CutKey("items/2027-spring/counts", "TX")
    async with world(tmp_path) as at:
        for of in (counts, totals, outside):
            await at.list_at(of, {"items": "i:1"})
        a, b = Replica("pod-a", at), Replica("pod-b", at)
        b.versions = {counts: 0, totals: 0, outside: 0}
        follow = b.follow(_SEASON)
        async with following(b, follow):
            assert len(at.bucket.watched_prefixes) == 2, "the follow of two sets did not keep two watches in all"
            await a.notes.announce(counts, 2)
            await a.notes.announce(outside, 5)
            await a.notes.announce(totals, 3)
            await until(lambda: (totals, 3) in b.landed, "the second set's note was heard")
            # a skip in one set, whose holder lets go without landing: handed back with the set named
            handle = await a.lease.acquire(cut_lease_key(totals), ttl_seconds=30, max_wait_seconds=0)
            await b.pass_over({totals: _WANTED})
            await handle.release()
            await until(lambda: bool(b.reclaimed), "the skipped cut was handed back")
            await asyncio.sleep(0.05)
    assert b.landed == [(counts, 2), (totals, 3)], "a note outside the prefix was heard, or one under it missed"
    assert b.reclaimed == [totals]
    assert follow.follows(counts.set_name) and not follow.follows(outside.set_name)
    assert not follow.follows(f"{_SEASON}-late/counts"), (
        "a set whose name merely starts with the same text was followed"
    )


async def test_a_follow_of_every_set_hears_sets_of_any_depth(tmp_path: Path) -> None:
    shallow, deep = CutKey("items", "TX"), CutKey(f"{SET}/more", "PA")
    async with world(tmp_path) as at:
        b = Replica("pod-b", at)
        async with following(b, b.follow("")):
            await b.notes.announce(shallow, 1)
            await b.notes.announce(deep, 4)
            await until(lambda: len(b.landed) == 2, "both notes were heard")
    assert b.landed == [(shallow, 1), (deep, 4)]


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
            assert b.reclaimed == [] and b.landed == [], "a renewal called the consumer"
            await handle.release()
            await until(lambda: bool(b.reclaimed), "the release without a landing was heard")
    assert b.reclaimed == [cut("TX")] and b.landed == []
    assert b.ended(cut("TX")) == ["held_elsewhere"], "the follow claimed the cut itself"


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
    assert b.reclaimed == [], "a claim this replica never skipped was handed back"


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
            await until(lambda: bool(b.landed), "the catch-up was heard")
            await asyncio.sleep(0.05)
    assert b.landed == [(cut("TX"), 1)]
    assert b.reclaimed == [], "a landing heard at the catch-up handed the cut back"


async def test_a_disconnect_stops_nothing_and_the_reconnect_catches_up_the_landing_and_the_end(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        for name in ("TX", "PA"):
            await at.list_at(cut(name), {"items": "i:1"})
        gate = asyncio.Event()
        a, b = Replica("pod-a", at, gate=gate), Replica("pod-b", at)
        b.versions[cut("TX")] = 0
        follow = b.follow()
        task = asyncio.create_task(follow.run())
        try:
            await until(lambda: follow.caught_up, "the follow caught up")
            work = asyncio.create_task(a.pass_over({cut("TX"): _WANTED}))
            await asyncio.wait_for(a.started.wait(), timeout=10)
            other = await a.lease.acquire(cut_lease_key(cut("PA")), ttl_seconds=30, max_wait_seconds=0)
            await b.pass_over({cut("TX"): _WANTED, cut("PA"): _WANTED})
            # the skipper's connection drops: both watches fail, and the follow waits for the reconnect
            at.client.disconnect()
            await until(lambda: not follow.caught_up, "the watches stopped")
            # meanwhile the holder lands one cut and lets the other go without landing it
            gate.set()
            await work
            await other.release()
            await asyncio.sleep(0.05)
            assert not task.done(), "a lost connection ended the follow"
            assert b.landed == [] and b.reclaimed == []
            await at.client.reconnect()
            await until(lambda: bool(b.landed) and bool(b.reclaimed), "the catch-up was heard")
            assert follow.caught_up and not task.done()
            # and it goes on hearing what happens next
            await a.notes.announce(cut("PA"), 7)
            await until(lambda: (cut("PA"), 7) in b.landed, "a note after the reconnect was heard")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert b.landed == [(cut("TX"), 1), (cut("PA"), 7)]
    assert b.reclaimed == [cut("PA")], "the end lost in the gap was not handed back exactly once"


async def test_a_watch_failure_while_connected_ends_run_with_the_error(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        b = Replica("pod-b", at)
        follow = b.follow()
        task = asyncio.create_task(follow.run())
        try:
            await until(lambda: follow.caught_up, "the follow caught up")
            at.bucket.fail_watches(KvError("permissions violation for subscription"))
            with pytest.raises(KvError, match="permissions violation"):
                await asyncio.wait_for(task, timeout=10)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_a_watch_failure_after_a_reconnect_restarts_the_watch_at_once(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        b = Replica("pod-b", at)
        follow = b.follow()
        task = asyncio.create_task(follow.run())
        try:
            await until(lambda: follow.caught_up, "the follow caught up")
            # a reconnect during the watches' life, then a failure it caused: started again, not ended
            await at.client.reconnect()
            at.bucket.fail_watches(KvError("the consumer went with the old connection"))
            await b.notes.announce(cut("TX"), 2)
            await until(lambda: bool(b.landed), "the restarted watch heard a note")
            assert not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert b.landed == [(cut("TX"), 2)]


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


async def test_a_holder_that_lands_short_of_what_the_skipper_wanted_hands_the_cut_back(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        gate = asyncio.Event()
        a, b = Replica("pod-a", at, gate=gate), Replica("pod-b", at)
        b.versions[cut("TX")] = 0
        async with following(b):
            work = asyncio.create_task(a.pass_over({cut("TX"): _WANTED}))
            await asyncio.wait_for(a.started.wait(), timeout=10)
            # the skipper's copy is further on than the holder's
            await b.pass_over({cut("TX"): {"items": "i:3"}})
            gate.set()
            await work
            await until(lambda: bool(b.landed) and bool(b.reclaimed), "the landing heard and the cut handed back")
            await b.next_pass()
    assert b.landed == [(cut("TX"), 1)] and b.reclaimed == [cut("TX")]
    assert b.ended(cut("TX")) == ["held_elsewhere", "advanced"] and b.advanced == [cut("TX")]
    assert await at.note(cut("TX")) == 2


async def test_a_follow_over_a_leases_bucket_without_limit_markers_is_refused_at_start_saying_how_to_fix(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as at:
        # bound as a pod binds it, declared without markers: an expired claim would never be heard
        unmarked = await FakeNatsClient().kv_bucket(name="leases")
        b = Replica("pod-b", at, bucket=cast(KvBucketLike, unmarked))
        with pytest.raises(KvConfigMismatch, match=r"subject_delete_marker_ttl="):
            await asyncio.wait_for(b.follow().run(), timeout=10)


async def test_a_follow_of_claims_that_announce_nothing_is_refused(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        b = Replica("pod-b", at)
        silent = CutClaims(b.lease, listing=b.writer)
        with pytest.raises(ValueError, match=r"landed=LandedCuts\(lease\)"):
            LandedFollow(silent, SET, held=b.held, landed=b.on_landed, reclaim=b.on_reclaim)


async def test_a_follow_of_sets_with_an_empty_segment_is_refused(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        b = Replica("pod-b", at)
        for sets in ("items//counts", "items/", "/items"):
            with pytest.raises(ValueError, match="plain and '/'-joined"):
                b.follow(sets)


async def test_an_outcome_hook_removed_is_called_no_more_and_a_closed_follow_records_no_skip(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        b = Replica("pod-b", at)
        heard: list[CutOutcome] = []
        remove = b.claims.on_outcome(heard.append)
        follow = b.follow()
        follow.close()
        handle = await Replica("pod-a", at).lease.acquire(cut_lease_key(cut("TX")), ttl_seconds=30, max_wait_seconds=0)
        await b.pass_over({cut("TX"): _WANTED})
        remove()
        remove()
        follow.close()
        await b.pass_over({cut("TX"): _WANTED})
        await handle.release()
        # the closed follow was told of neither skip, so its catch-up has nothing to settle
        async with following(b, follow):
            await asyncio.sleep(0.05)
    assert [outcome.outcome.value for outcome in heard] == ["held_elsewhere"], "a removed hook was called"
    assert b.ended(cut("TX")) == ["held_elsewhere", "held_elsewhere"], "removing one hook removed another"
    assert b.reclaimed == [], "a closed follow settled a skip"


async def test_the_claims_read_a_cut_s_live_chain_for_a_landed_callback(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"}, _WANTED)
        b = Replica("pod-b", at)
        live = await b.claims.live(cut("TX"), with_times=True)
        absent = await b.claims.live(cut("PA"))
    assert live is not None and int(live["version"]) == 1 and "times" in live
    assert absent is None
