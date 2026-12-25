"""What is called better or worse early is still called at the end (owner ruling, 2026-12-24: at most 1 campaign in 20
whose versions behave alike calls anything, however its results arrive).

Two rules hold it. Every comparison a campaign is decided on counts from its first read, whether it holds results yet, no
longer does or never will; and a comparison is called only once every run it reads has finished. A version or an aspect
nobody named before the first comparison could be read is called nothing under a plan of looks, and moves no other call.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from threetears.evals.kernel.declaration import RateDrop

from packages.evals.tests.campaign_moment_support import (
    BEFORE,
    CHECK,
    CONTROL,
    Launch,
    Moment,
    campaign_at,
    raised,
)

_THREE = {"billing": BEFORE, "tone": BEFORE, "refunds": BEFORE}

#: Better on 6 of 20 cases and worse on none: luck alone gives that 3.1% of the time.
_LEANS = raised(6)
_LUCK = 0.03125

#: Better on 9: 0.4%.
_CLEAR = raised(9)


def _pair(aspect: str, passes: list[int], at: float = 0.0) -> list[Launch]:
    return [Launch(CONTROL, raised(0), aspect, at), Launch("v2", passes, aspect, at)]


def _corrected_over(moment: Moment, comparisons: int) -> bool:
    """Whether ``v2``'s figure is its own luck over that many comparisons."""
    row = moment.row()
    return row.p is not None and row.p_holm == pytest.approx(comparisons * row.p)


@pytest.mark.parametrize(("passes", "called"), [(_LEANS, False), (_CLEAR, True)])
def test_three_declared_aspects_are_one_family_as_each_of_them_arrives(passes: list[int], called: bool) -> None:
    arriving = [*_pair("billing", passes), *_pair("tone", raised(1), 100), *_pair("refunds", raised(0), 200)]
    for landed in (2, 4, 6):
        moment = campaign_at(arriving[:landed], aspects=_THREE, planned=1)
        assert moment.readings.family_size == 3
        assert moment.called == ({("billing", "v2")} if called else set())
        assert _corrected_over(moment, 3)


@pytest.mark.parametrize("ahead", [False, True], ids=["named", "declared ahead of its runs"])
def test_a_version_named_before_any_run_of_it_counts(ahead: bool) -> None:
    named = {CONTROL: BEFORE, "v2": BEFORE, **({} if ahead else {"v3": BEFORE})}
    moment = campaign_at(_pair("billing", _LEANS), arms=named, ahead={"v3": BEFORE} if ahead else {}, planned=1)
    assert (moment.readings.family_size, moment.row().p_holm, moment.called) == (2, 2 * _LUCK, set())


@pytest.mark.parametrize("gone", [{"archived": True}, {"left": 100.0}], ids=["archived", "taken out"])
def test_a_version_counts_after_its_run_is_archived_or_taken_out(gone: dict[str, Any]) -> None:
    third = Launch("v3", raised(1))
    before = campaign_at([*_pair("billing", _LEANS), third], planned=1)
    after = campaign_at([*_pair("billing", _LEANS), replace(third, **gone)], planned=1)
    assert before.readings.family_size == after.readings.family_size == 2
    assert (before.called, after.called) == (set(), set())


def test_a_comparison_counts_after_its_run_leaves_another_aspect() -> None:
    aspects = {"billing": BEFORE, "tone": BEFORE}
    control, moved = _pair("tone", raised(1))
    after = campaign_at([*_pair("billing", _LEANS), control, replace(moved, left=100.0)], aspects=aspects, planned=1)
    assert (after.readings.family_size, after.called) == (2, set())


def _with_a_late_version(planned: int | None, **late: Any) -> Moment:
    """``v2`` read alone, then ``v9``, which nobody had named, launched once that comparison could be read."""
    return campaign_at([*_pair("billing", _LEANS), Launch("v9", _CLEAR, **{"at": 100.0, **late})], planned=planned)


def test_a_version_added_under_a_plan_is_called_nothing_and_moves_no_other_call() -> None:
    moment = _with_a_late_version(1)
    assert moment.readings.family_size == 1
    assert moment.called == {("billing", "v2")}, "as it was before v9 was added"
    assert moment.row().p_holm == _LUCK
    late = moment.row("v9")
    assert (late.reading, late.p_holm, late.interval) == ("unclear", None, None)
    assert late.change == pytest.approx(45.0)
    assert moment.comparison("v9").held_back == "late"
    assert "before the campaign's first comparison could be read" in late.reason
    assert "campaign of their own" in late.reason
    assert moment.bundles["billing"].reading_scope.looks is not None
    assert moment.bundles["billing"].reading_scope.looks.taken == 1


def test_a_version_added_with_no_plan_joins_the_family() -> None:
    moment = campaign_at([*_pair("billing", _CLEAR), Launch("v9", _CLEAR, at=100.0)])
    assert moment.readings.family_size == 2
    assert moment.called == {("billing", "v2"), ("billing", "v9")}


@pytest.mark.parametrize(
    "launched", [{"at": 0.5}, {"at": 100.0, "group": "sweep"}], ids=["already launched", "still to run in its launch"]
)
def test_a_version_whose_launch_began_before_the_first_comparison_is_not_late(launched: dict[str, Any]) -> None:
    pair = [replace(one, group="sweep") for one in _pair("billing", _CLEAR)]
    moment = campaign_at([*pair, Launch("v9", _CLEAR, **launched)], planned=1)
    assert moment.called == {("billing", "v2"), ("billing", "v9")}
    assert moment.readings.family_size == 2


def test_an_aspect_declared_after_the_first_comparison_is_called_nothing_under_a_plan() -> None:
    aspects = {"billing": BEFORE, "tone": 100.0}
    moment = campaign_at([*_pair("billing", _LEANS), *_pair("tone", _CLEAR, 110)], aspects=aspects, planned=1)
    assert (moment.readings.family_size, moment.called) == (1, {("billing", "v2")})
    assert moment.comparison(aspect="tone").held_back == "late"


def test_a_comparison_waits_for_every_run_it_reads() -> None:
    running = replace(Launch("v2", raised(9, base=2)), status="running", landed=14)
    control = Launch(CONTROL, raised(0, base=2))
    moment = campaign_at([control, running], planned=1)
    row = moment.row()
    assert (row.reading, row.p_holm, row.interval, row.confidence) == ("unclear", None, None, None)
    assert row.change == pytest.approx(100 * 9 / 14)
    assert "has not finished" in row.reason
    assert moment.comparison().held_back == "unfinished"
    done = campaign_at([control, replace(running, status="completed", landed=None)], planned=1)
    assert done.called == {("billing", "v2")}


def test_a_stopped_run_holds_nothing_up_once_another_run_of_its_version_ran_what_it_left() -> None:
    passes = raised(9, base=2)
    control = Launch(CONTROL, raised(0, base=2))
    stopped = Launch("v2", passes, status="cancelled", landed=14)
    assert campaign_at([control, stopped]).called == set()
    rest = Launch("v2", passes[14:], at=100.0, starts=14)
    assert campaign_at([control, stopped, replace(rest, passes=passes[14:19])]).called == set(), (
        "one case still to come"
    )
    moment = campaign_at([control, stopped, rest])
    assert moment.called == {("billing", "v2")} and moment.row().reading == "better"


def test_an_unfinished_comparison_holds_up_no_other_version_s() -> None:
    running = Launch("v3", _CLEAR, status="running", landed=14)
    moment = campaign_at([*_pair("billing", _CLEAR), running], planned=1)
    assert (moment.readings.family_size, moment.called) == (2, {("billing", "v2")})
    assert _corrected_over(moment, 2)


@pytest.mark.parametrize("arm", [CONTROL, "v2"])
def test_no_claim_of_no_worse_is_made_while_a_run_it_reads_has_not_finished(arm: str) -> None:
    alike = [int(case % 4 != 0) for case in range(200)]
    launches = [Launch(CONTROL, alike), Launch("v2", alike)]
    done = campaign_at(launches, margin=20.0, floors=[RateDrop(max_points=20.0)])
    assert done.row().within_margin and [floor.status for floor in done.readings.floors] == ["held"]
    running = [replace(one, status="running", landed=180) if one.arm == arm else one for one in launches]
    moment = campaign_at(running, margin=20.0, floors=[RateDrop(max_points=20.0)])
    assert not moment.row().within_margin
    (floor,) = moment.readings.floors
    assert floor.status == "unclear"
    assert "has not finished" in floor.reason("the pass rate", control=CONTROL)


def test_a_broken_floor_still_warns_while_a_run_it_reads_has_not_finished() -> None:
    control = Launch(CONTROL, raised(0, base=100, cases=120))
    falling = Launch("v2", raised(0, base=30, cases=120), status="running", landed=100)
    moment = campaign_at([control, falling], margin=10.0, floors=[RateDrop(max_points=10.0)])
    assert [floor.status for floor in moment.readings.floors] == ["broken"]
    assert moment.called == set()


def test_a_launch_out_of_budget_and_taken_up_again_is_one_look_called_once_at_its_end() -> None:
    control = Launch(CONTROL, raised(0, base=2), group="g", status="budget_stopped", landed=14, stopped=30.0)
    arm = Launch("v2", raised(9, base=2), group="g", status="budget_stopped", landed=14, stopped=30.0)
    stopped = campaign_at([control, arm], planned=1)
    assert (stopped.called, stopped.row().p_holm) == (set(), None)
    resumed = [replace(one, status="completed", again=100.0) for one in (control, arm)]
    finished = campaign_at(resumed, planned=1)
    looks = finished.bundles["billing"].reading_scope.looks
    assert looks is not None and (looks.planned, looks.taken) == (1, 1)
    assert finished.called == {("billing", "v2")}


def test_taking_out_an_unfinished_run_is_a_look_only_where_a_row_still_reads_its_version() -> None:
    cut: dict[str, Any] = {"status": "budget_stopped", "landed": 14, "stopped": 30.0, "left": 60.0}

    def taken(*launches: Launch) -> int:
        looks = campaign_at(launches, planned=3).bundles["billing"].reading_scope.looks
        assert looks is not None and looks.taken is not None
        return looks.taken

    pair = [replace(one, group="g") for one in _pair("billing", _CLEAR)]
    assert taken(*pair, Launch("v3", _CLEAR, group="g", **cut)) == 1, "the whole of v3"
    assert taken(*pair, Launch("v2", _CLEAR, group="g", starts=20, **cut)) == 2, "part of v2"


def test_a_check_whose_lost_trials_could_close_its_gap_is_called_nothing() -> None:
    """Production fails 13 cases and loses 7, v2 passes 7 of 20: had production passed the 7 it lost, they would be level."""
    production = Launch(CONTROL, [0] * 20, lost=range(13, 20))
    moment = campaign_at([production, Launch("v2", raised(7, base=0))], primary=[CHECK], planned=1, two_checks=True)
    check = moment.comparison(name="goal_state:reply.total == case.total")
    assert (check.held_back, check.verdict) == ("lost", "not_separated")
    assert check.delta == pytest.approx(7 / 13), "what it shows still leaves them out"


def test_a_choice_counts_every_pair_of_the_versions_it_named() -> None:
    named = {"v1": BEFORE, "v2": BEFORE, "v3": BEFORE}
    launches = [Launch("v1", raised(0)), Launch("v2", _LEANS)]
    moment = campaign_at(launches, arms=named, choice=True, planned=1)
    (pair,) = moment.readings.pairs
    assert (moment.readings.family_size, pair.ahead) == (3, None)
    assert pair.p_holm == pytest.approx(3 * _LUCK)


def test_a_choice_calls_no_pair_while_a_run_it_reads_has_not_finished() -> None:
    launches = [
        Launch("v1", raised(0, base=2)),
        Launch("v2", raised(9, base=2), status="running", landed=14),
        Launch("v3", raised(9, base=2)),
    ]
    moment = campaign_at(launches, arms=dict.fromkeys(("v1", "v2", "v3"), BEFORE), choice=True, planned=1)
    ahead = {(pair.first_label, pair.second_label): pair.ahead_label for pair in moment.readings.pairs}
    assert ahead == {("v1", "v2"): None, ("v1", "v3"): "v3", ("v2", "v3"): None}
    waiting = next(pair for pair in moment.readings.pairs if pair.second_label == "v2")
    assert (waiting.p_holm, waiting.interval) == (None, None)
    assert "has not finished" in waiting.reason
