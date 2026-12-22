"""a pod's mark for a followed table: what it has accounted for, and what it must drop for.

The contract this pins:

- a table is judged against the mark only once it has one; the first generation a pod sees drops
  the table, because the pod cannot vouch for what it cached before it followed;
- an advance is accounted for when every row message of it has been heard, in any order, and the
  mark moves only across advances heard in full with none skipped;
- a generation the mark has not reached, under the mark's incarnation, is a missed broadcast;
- a generation under another incarnation is a replaced store, whatever its count; a walk by count between a mark
  and a generation of different incarnations reads none of either's epochs and answers incomplete;
- a pod's own advances need no broadcast;
- a table nobody follows records nothing.
"""

from __future__ import annotations

import asyncio

import pytest

from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count
from threetears.core.collections.generation import (
    GenerationMarks,
    GenerationVerdict,
    NoWriteGeneration,
    split_generation_token,
)

#: how many advances one table's mark remembers heard but not yet contiguous with it (``generation``'s bound): past
#: it the mark stops recording, which a pass reads as an advance unheard
_MAX_REMEMBERED_ADVANCES = 4096


def _settle(marks: GenerationMarks, table: str, token: str | None) -> GenerationVerdict:
    """judge ``token`` and take it as the mark unless current: a catch-up whose epochs all applied."""
    verdict = marks.judge(table, token)
    if verdict is not GenerationVerdict.CURRENT:
        marks.adopt_generation(table, token)
    return verdict


_TABLE = "role_assignments"


def _followed(start: str | None = "inc-a:0") -> GenerationMarks:
    """marks following the table, already past their first sight of it at ``start``."""
    marks = GenerationMarks()
    marks.follow(_TABLE)
    assert _settle(marks, _TABLE, start) is GenerationVerdict.FIRST_SIGHT
    return marks


class TestATokenSplitsIntoIncarnationAndCount:
    def test_a_followable_token(self) -> None:
        assert split_generation_token("0190-abc:17") == ("0190-abc", 17)

    @pytest.mark.parametrize("token", ["", "no-separator", ":3", "inc:", "inc:x", "inc:-1"])
    def test_anything_else_does_not(self, token: str) -> None:
        assert split_generation_token(token) is None


class TestTheFirstGenerationSeenDropsTheTable:
    def test_a_mark_that_never_saw_a_generation_cannot_vouch_for_the_cache(self) -> None:
        marks = GenerationMarks()
        marks.follow(_TABLE)
        verdict = _settle(marks, _TABLE, "inc-a:4")
        assert verdict is GenerationVerdict.FIRST_SIGHT
        assert marks.recorded(_TABLE) == "inc-a:4"

    def test_the_same_generation_again_is_current(self) -> None:
        marks = _followed("inc-a:4")
        verdict = _settle(marks, _TABLE, "inc-a:4")
        assert verdict is GenerationVerdict.CURRENT
        assert verdict is GenerationVerdict.CURRENT


class TestAnAdvanceIsAccountedForWhenEveryRowWasHeard:
    def test_one_row_of_one_moves_the_mark(self) -> None:
        marks = _followed()
        marks.hear(_TABLE, "inc-a:1", 1)
        assert _settle(marks, _TABLE, "inc-a:1") is GenerationVerdict.CURRENT
        assert marks.recorded(_TABLE) == "inc-a:1"

    def test_some_rows_of_many_do_not(self) -> None:
        marks = _followed()
        for _ in range(4):
            marks.hear(_TABLE, "inc-a:1", 5)
        assert marks.judge(_TABLE, "inc-a:1") is GenerationVerdict.MISSED
        marks.hear(_TABLE, "inc-a:1", 5)
        assert marks.judge(_TABLE, "inc-a:1") is GenerationVerdict.CURRENT

    def test_advances_heard_out_of_order_are_all_counted(self) -> None:
        marks = _followed()
        marks.hear(_TABLE, "inc-a:3", 1)
        marks.hear(_TABLE, "inc-a:2", 1)
        assert marks.judge(_TABLE, "inc-a:3") is GenerationVerdict.MISSED
        marks.hear(_TABLE, "inc-a:1", 1)
        assert _settle(marks, _TABLE, "inc-a:3") is GenerationVerdict.CURRENT
        assert marks.recorded(_TABLE) == "inc-a:3"

    def test_an_advance_never_heard_is_a_missed_broadcast(self) -> None:
        marks = _followed()
        marks.hear(_TABLE, "inc-a:1", 1)
        marks.hear(_TABLE, "inc-a:3", 1)
        verdict = _settle(marks, _TABLE, "inc-a:3")
        assert verdict is GenerationVerdict.MISSED
        # the drop accounts for everything up to the generation read
        assert _settle(marks, _TABLE, "inc-a:3") is GenerationVerdict.CURRENT

    def test_a_broadcast_that_outran_the_read_still_counts_after_a_drop(self) -> None:
        marks = _followed()
        marks.hear(_TABLE, "inc-a:3", 1)
        assert _settle(marks, _TABLE, "inc-a:2") is GenerationVerdict.MISSED
        assert _settle(marks, _TABLE, "inc-a:3") is GenerationVerdict.CURRENT

    def test_an_older_generation_than_the_mark_is_already_accounted_for(self) -> None:
        marks = _followed()
        marks.hear(_TABLE, "inc-a:1", 1)
        marks.hear(_TABLE, "inc-a:2", 1)
        assert _settle(marks, _TABLE, "inc-a:1") is GenerationVerdict.CURRENT

    def test_a_pods_own_advance_needs_no_broadcast(self) -> None:
        marks = _followed()
        marks.account(_TABLE, "inc-a:1")
        assert _settle(marks, _TABLE, "inc-a:1") is GenerationVerdict.CURRENT


class TestAnotherIncarnationIsAReplacedStore:
    def test_a_new_incarnation_drops_whatever_its_count(self) -> None:
        marks = _followed("inc-a:9")
        verdict = _settle(marks, _TABLE, "inc-b:9")
        assert verdict is GenerationVerdict.REPLACED
        assert marks.recorded(_TABLE) == "inc-b:9"

    def test_hearing_every_row_of_the_new_incarnation_does_not_excuse_the_old_ones_missed(self) -> None:
        marks = _followed("inc-a:9")
        marks.hear(_TABLE, "inc-b:1", 1)
        assert _settle(marks, _TABLE, "inc-b:1") is GenerationVerdict.REPLACED

    def test_a_store_that_lost_the_generation_is_a_replaced_store(self) -> None:
        marks = _followed("inc-a:9")
        assert _settle(marks, _TABLE, None) is GenerationVerdict.REPLACED
        assert marks.recorded(_TABLE) is None
        assert _settle(marks, _TABLE, None) is GenerationVerdict.CURRENT

    def test_the_first_generation_after_none_is_the_marks_own_and_its_advances_are_missed(self) -> None:
        # the store held no generation when the mark was taken, so the first incarnation minted since
        # replaces nothing: its advances are ones this pod may have missed, each with its record
        marks = _followed(None)
        assert marks.judge(_TABLE, "inc-a:1") is GenerationVerdict.MISSED
        marks.advance_to(_TABLE, "inc-a:2")
        assert marks.recorded(_TABLE) == "inc-a:2"

    def test_a_token_that_is_not_a_count_only_ever_equals_itself(self) -> None:
        marks = _followed("opaque-1")
        assert _settle(marks, _TABLE, "opaque-1") is GenerationVerdict.CURRENT
        assert _settle(marks, _TABLE, "opaque-2") is GenerationVerdict.REPLACED


class _CountedLog:
    """a log numbering one table's epochs one apart, under any incarnation: what it was asked, and what it holds."""

    def __init__(self, held: set[str]) -> None:
        self.held = held
        self.asked: list[str] = []

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        self.asked.append(token)
        return EpochChange(table=table_name, token=token, keys_unknown=True) if token in self.held else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class TestAWalkByCountStaysInItsIncarnation:
    async def test_a_mark_and_a_generation_of_different_incarnations_read_nothing_and_are_incomplete(self) -> None:
        """Flips if a walk by count reads the mark's incarnation up to the count of a generation of another: before,
        ``inc-a:3`` to ``inc-b:5`` read ``inc-a:4`` and ``inc-a:5`` and answered complete, so a follower took the old
        log's epochs as the new log's and caught up past epochs of the new log it never read."""
        log = _CountedLog({"inc-a:4", "inc-a:5", "inc-b:4", "inc-b:5"})
        walk = await walk_by_count(log, _TABLE, "inc-a:3", "inc-b:5")
        assert not walk.complete and walk.changes == () and walk.first_missing == "inc-b:5"
        assert log.asked == []

    async def test_a_mark_or_a_generation_that_is_no_token_reads_nothing_and_is_incomplete(self) -> None:
        log = _CountedLog({"inc-a:4"})
        for after, upto in (("inc-a:3", "inc-a:x"), ("opaque", "inc-a:4")):
            walk = await walk_by_count(log, _TABLE, after, upto)
            assert not walk.complete and walk.changes == () and walk.first_missing == upto
        assert log.asked == []

    async def test_one_incarnation_is_walked_count_by_count(self) -> None:
        log = _CountedLog({"inc-a:4", "inc-a:6"})
        walk = await walk_by_count(log, _TABLE, "inc-a:3", "inc-a:6")
        assert [change.token for change in walk.changes] == ["inc-a:4", "inc-a:6"]
        assert not walk.complete and walk.first_missing == "inc-a:5" and log.asked == ["inc-a:4", "inc-a:5", "inc-a:6"]


class TestWhatIsNotFollowedCostsNothing:
    def test_hearing_a_table_nobody_follows_records_nothing(self) -> None:
        marks = GenerationMarks()
        marks.hear(_TABLE, "inc-a:1", 1)
        marks.account(_TABLE, "inc-a:2")
        assert marks.followed == ()
        assert not marks.follows(_TABLE)
        assert marks.recorded(_TABLE) is None

    def test_judging_a_table_nobody_follows_is_refused(self) -> None:
        with pytest.raises(KeyError):
            _settle(GenerationMarks(), _TABLE, "inc-a:1")

    def test_following_twice_keeps_the_mark(self) -> None:
        marks = _followed("inc-a:2")
        marks.follow(_TABLE)
        assert marks.recorded(_TABLE) == "inc-a:2"

    def test_a_follower_nobody_runs_a_pass_for_stops_recording_and_is_dropped_when_one_runs(self) -> None:
        marks = _followed()
        # advance 1 is never heard, so nothing after it is contiguous with the mark
        for count in range(2, 6000):
            marks.hear(_TABLE, f"inc-a:{count}", 1)
        assert _settle(marks, _TABLE, "inc-a:5999") is GenerationVerdict.MISSED
        assert _settle(marks, _TABLE, "inc-a:5999") is GenerationVerdict.CURRENT


class TestTheOptOutCarriesAReason:
    def test_a_reason_is_kept(self) -> None:
        assert NoWriteGeneration(reason="append-only; no pod reads a row by key").reason.startswith("append-only")

    @pytest.mark.parametrize("reason", ["", "   "])
    def test_an_empty_reason_is_refused(self, reason: str) -> None:
        with pytest.raises(ValueError, match="reason"):
            NoWriteGeneration(reason=reason)


class TestTheNewestGenerationHeard:
    def test_it_is_the_mark_when_nothing_waits(self) -> None:
        marks = _followed("inc-a:4")
        assert marks.highest_heard(_TABLE) == "inc-a:4"

    def test_an_advance_waiting_on_a_gap_is_heard_past_the_mark(self) -> None:
        marks = _followed("inc-a:4")
        marks.hear(_TABLE, "inc-a:7", 1)
        assert marks.recorded(_TABLE) == "inc-a:4"
        assert marks.highest_heard(_TABLE) == "inc-a:7"

    def test_a_table_never_sighted_has_none(self) -> None:
        marks = GenerationMarks()
        marks.follow(_TABLE)
        marks.hear(_TABLE, "inc-a:2", 1)
        assert marks.highest_heard(_TABLE) is None


class TestAdoptingAnotherSetOfMarks:
    def test_the_copy_agrees_on_everything_heard_before_it(self) -> None:
        source = _followed("inc-a:4")
        source.hear(_TABLE, "inc-a:6", 2)
        source.hear(_TABLE, "inc-a:6", 2)
        copy = GenerationMarks()
        copy.adopt(_TABLE, source)
        assert copy.follows(_TABLE)
        assert copy.recorded(_TABLE) == "inc-a:4"
        # the gap at 5 heard by the copy alone moves it past both, as it would the source
        copy.hear(_TABLE, "inc-a:5", 1)
        assert copy.recorded(_TABLE) == "inc-a:6"
        assert source.recorded(_TABLE) == "inc-a:4"

    def test_a_table_the_source_does_not_follow_is_followed_unsighted(self) -> None:
        copy = GenerationMarks()
        copy.adopt(_TABLE, GenerationMarks())
        assert copy.follows(_TABLE)
        assert copy.recorded(_TABLE) is None


class TestManyWaitingAdvancesHeardInOneTurn:
    """Flips (through the loop-stall guard, ``threetears.core.testing.loop_stall``) if counting a row of an advance
    copies every advance waiting behind a gap: hearing W waiting advances is then O(W^2), and 20,000 heard in one turn
    held it 0.52 s, counting each one's last rows 0.88 s more (macOS arm64, Python 3.14, 2026-11-25). Each stage runs
    in a turn of its own; the marks it leaves are the ones the copying record left (checked against it)."""

    async def test_twenty_thousand_waiting_advances_hold_no_turn_and_leave_the_same_marks(self) -> None:
        marks = _followed("inc:0")
        waiting = range(2, 2 + _MAX_REMEMBERED_ADVANCES)
        newest = f"inc:{waiting[-1]}"
        # advance 1 is never heard: every one after it waits behind the gap, past what the mark remembers
        for count in range(2, 20_002):
            marks.hear(_TABLE, f"inc:{count}", 3)
        assert marks.recorded(_TABLE) == "inc:0"
        assert marks.highest_heard(_TABLE) == newest
        assert marks.pending(_TABLE) == tuple(f"inc:{count} (1/3)" for count in waiting)
        assert marks.judge(_TABLE, newest) is GenerationVerdict.MISSED
        await asyncio.sleep(0)

        for count in range(2, 20_002):
            marks.hear(_TABLE, f"inc:{count}", 3, rows=2)
        assert marks.pending(_TABLE) == tuple(f"inc:{count} (3/3)" for count in waiting)
        # full: an advance past what it remembers is unheard, and none heard in full is vouched for
        assert not marks.heard_in_full(_TABLE, "inc:2")
        assert not marks.heard_in_full(_TABLE, "inc:9000")
        marks.hear(_TABLE, "inc:1", 1)
        assert marks.recorded(_TABLE) == "inc:0"
        await asyncio.sleep(0)

        marks.applied(_TABLE, newest)
        assert marks.heard_in_full(_TABLE, "inc:2")
        marks.advance_to(_TABLE, "inc:4103")
        assert marks.recorded(_TABLE) == "inc:4103"
        assert marks.pending(_TABLE) == ()
        assert marks.judge(_TABLE, "inc:4103") is GenerationVerdict.CURRENT

    async def test_a_gap_filled_moves_the_mark_past_every_advance_waiting_behind_it(self) -> None:
        marks = _followed("inc:0")
        for count in range(2, 4_002):
            marks.hear(_TABLE, f"inc:{count}", 1)
        assert len(marks.pending(_TABLE)) == 4_000
        marks.hear(_TABLE, "inc:1", 1)
        assert marks.recorded(_TABLE) == "inc:4001"
        assert marks.pending(_TABLE) == ()
        assert marks.heard_in_full(_TABLE, "inc:4001")
        assert marks.judge(_TABLE, "inc:4001") is GenerationVerdict.CURRENT


class TestAMarkAtItsDataFollowsTheTablesRecordsNotTheLogsHead:
    """owner's ruling 2026-12-15: where the data stands (``held``) is the table's newest record at or before the walk's
    mark (``recorded``), so two pods holding the same rows hold the same mark whatever head each vouched to; only a
    record of the table moves it."""

    def test_a_quiet_move_moves_the_walk_and_leaves_the_data_where_it_stood(self) -> None:
        marks = _followed("inc:5")
        marks.vouch(_TABLE, "inc:9")
        assert marks.recorded(_TABLE) == "inc:9", "the walk stays inside the log's retention"
        assert marks.held(_TABLE) == "inc:5"
        assert marks.judge(_TABLE, "inc:5") is GenerationVerdict.CURRENT

    def test_two_marks_vouched_to_different_heads_over_the_same_records_hold_the_same_data(self) -> None:
        early, late = _followed("inc:5"), _followed("inc:5")
        early.vouch(_TABLE, "inc:6")
        late.vouch(_TABLE, "inc:8")
        late.vouch(_TABLE, "inc:30")
        assert early.recorded(_TABLE) != late.recorded(_TABLE)
        assert early.held(_TABLE) == late.held(_TABLE) == "inc:5"

    def test_a_record_heard_applied_or_walked_moves_the_data(self) -> None:
        marks = _followed("inc:5")
        marks.vouch(_TABLE, "inc:9")
        marks.hear(_TABLE, "inc:10", 1)
        assert marks.held(_TABLE) == "inc:10", "heard in full and next: the mark moved onto the record"
        marks.vouch(_TABLE, "inc:14")
        marks.applied(_TABLE, "inc:17")
        assert marks.held(_TABLE) == "inc:10", "waiting behind a gap: not accounted yet"
        marks.advance_to(_TABLE, "inc:20")
        assert marks.held(_TABLE) == "inc:20" == marks.recorded(_TABLE)

    def test_a_vouch_past_records_applied_stands_at_the_newest_of_them(self) -> None:
        marks = _followed("inc:5")
        marks.applied(_TABLE, "inc:7")
        marks.applied(_TABLE, "inc:11")
        marks.vouch(_TABLE, "inc:15")
        assert marks.recorded(_TABLE) == "inc:15"
        assert marks.held(_TABLE) == "inc:11"

    def test_an_older_mark_of_the_walk_is_read_at_the_data_it_stood_at(self) -> None:
        marks = _followed("inc:5")
        marks.vouch(_TABLE, "inc:9")
        marks.advance_to(_TABLE, "inc:12")
        marks.vouch(_TABLE, "inc:20")
        assert marks.held_at(_TABLE, "inc:7") == "inc:5", "a stamp taken before the record 12: at 5"
        assert marks.held_at(_TABLE, "inc:9") == "inc:5"
        assert marks.held_at(_TABLE, "inc:12") == "inc:12"
        assert marks.held_at(_TABLE, "inc:18") == "inc:12"
        assert marks.held_at(_TABLE, "other:9") == "other:9", "another log's mark is its own"
        assert marks.held_at(_TABLE, None) is None

    def test_an_adopted_floor_stands_at_the_tables_newest_record_once_read(self) -> None:
        marks = GenerationMarks()
        marks.follow(_TABLE)
        marks.adopt_generation(_TABLE, "inc:40")  # a full's or a checkpoint's floor: a vouched position
        marks.vouch(_TABLE, "inc:44")
        assert marks.held(_TABLE) == "inc:40", "not known yet: it stays at the floor, never with the head"
        marks.saw_newest(_TABLE, "inc:33")
        assert marks.held(_TABLE) == "inc:33"
        assert marks.held_at(_TABLE, "inc:40") == "inc:33", "the floor the copy's change was stamped at too"
        marks.saw_newest(_TABLE, "inc:30")
        assert marks.held(_TABLE) == "inc:33", "a record known is never lowered by an older read"

    def test_a_read_naming_no_record_says_nothing_of_the_data(self) -> None:
        marks = GenerationMarks()
        marks.follow(_TABLE)
        marks.adopt_generation(_TABLE, "inc:40")
        marks.saw_newest(_TABLE, "inc:0")
        marks.saw_newest(_TABLE, "inc:41")
        assert marks.held(_TABLE) == "inc:40"

    def test_a_new_log_forgets_the_old_ones_stretches(self) -> None:
        marks = _followed("inc:5")
        marks.vouch(_TABLE, "inc:9")
        assert marks.continue_under(_TABLE, "inc", "new", 1)
        assert marks.held(_TABLE) == "new:0" == marks.recorded(_TABLE)
        assert marks.held_at(_TABLE, "inc:9") == "inc:9"
