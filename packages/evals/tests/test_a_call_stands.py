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

from threetears.evals.analysis.gate import gate_verdicts
from threetears.evals.kernel.declaration import RateDrop
from threetears.evals.kernel.metrics import MeritAxis

from packages.evals.tests.campaign_moment_support import (
    BEFORE,
    CHECK,
    CONTROL,
    Launch,
    Moment,
    campaign_at,
    raised,
)
from packages.evals.tests.factories import fixture_variant_key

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


@pytest.mark.parametrize("asks", [["cost"], ["cost", "latency", "reliability"]], ids=["cost", "every axis"])
def test_an_aspect_with_no_result_counts_a_reading_on_each_axis_its_question_names(asks: list[MeritAxis]) -> None:
    """Better on 9 of 20 cases of the first of four declared aspects, with a third version still to run. Counted as one
    reading each, the aspects to come would leave it called at 3.9% and take the call back as they arrive."""
    named, four = dict.fromkeys((CONTROL, "v2", "v3"), BEFORE), dict.fromkeys(("a", "b", "c", "d"), BEFORE)
    arriving = [
        one
        for index, label in enumerate(four)
        for one in _pair(label, _CLEAR if label == "a" else raised(1), 100.0 * index)
    ]
    moments = [
        campaign_at(arriving[:landed], arms=named, aspects=four, asks=asks, planned=1) for landed in (2, 4, 6, 8)
    ]
    sizes = [moment.readings.family_size for moment in moments]
    assert sizes == sorted(sizes, reverse=True) and sizes[-1] == 16, "two readings of two versions on four aspects"
    assert [moment.called for moment in moments] == [set()] * 4


def test_an_aspect_with_no_result_counts_as_many_readings_as_one_already_read() -> None:
    """The question names one axis, and the first aspect read holds two readings on it."""
    aspects = {"billing": BEFORE, "tone": BEFORE}
    for arriving in (_pair("billing", _CLEAR), [*_pair("billing", _CLEAR), *_pair("tone", raised(1), 100)]):
        moment = campaign_at(arriving, aspects=aspects, asks=["cost"], billed=True, planned=1)
        assert moment.readings.family_size == 6


def test_a_run_stopped_and_archived_before_the_control_ran_is_a_look() -> None:
    """Someone could compare its results with the control's before it was archived: when it was is not stored."""
    stopped = Launch("v2", raised(7), status="cancelled", landed=14, stopped=5.0)
    after = [Launch(CONTROL, raised(0), at=100.0), Launch("v2", raised(7), at=200.0)]
    for gone in ({"archived": True}, {"left": 150.0}):
        moment = campaign_at([replace(stopped, **gone), *after], planned=1)
        looks = moment.bundles["billing"].reading_scope.looks
        assert looks is not None and (looks.planned, looks.taken) == (1, 2)
        assert moment.called == set()


def test_a_run_that_was_read_and_then_deleted_is_a_look() -> None:
    """Deleting what was read does not give the look back: the version's next run is the second under a plan of one."""
    control, again = Launch(CONTROL, raised(0)), Launch("v2", _CLEAR, at=100.0)
    moment = campaign_at([control, Launch("v2", raised(1), deleted=90.0), again], planned=1)
    looks = moment.bundles["billing"].reading_scope.looks
    assert looks is not None and (looks.planned, looks.taken, looks.lower_bound) == (1, 2, False)
    assert moment.called == set()
    assert gate_verdicts(moment.verdicts).outcome == "undecided"


def test_a_run_deleted_with_no_result_of_its_own_is_no_look() -> None:
    launched = [Launch(CONTROL, raised(0)), Launch("v2", _CLEAR, at=100.0)]
    failed = Launch("v2", raised(1), status="failed", landed=0, deleted=90.0)
    moment = campaign_at([*launched, failed], planned=1)
    looks = moment.bundles["billing"].reading_scope.looks
    assert looks is not None and (looks.taken, looks.lower_bound) == (1, False)
    assert moment.called == {("billing", "v2")}


def test_a_gate_over_looks_that_could_not_all_be_counted_says_so() -> None:
    """A run deleted before a delete recorded what it held left only that it went, so the count is the fewest there can
    have been."""
    launched = [Launch(CONTROL, raised(0)), Launch("v2", _CLEAR, at=100.0)]
    counted = campaign_at(launched, planned=1)
    moment = campaign_at([*launched, Launch("v2", raised(1), deleted=90.0)], planned=1, unrecorded=True)
    looks = moment.bundles["billing"].reading_scope.looks
    assert looks is not None and (looks.taken, looks.lower_bound) == (1, True)
    said = "not every look was counted (at least 1 taken), so more may have been taken than the level allows for"
    assert said in gate_verdicts(moment.verdicts).render()
    assert said not in gate_verdicts(counted.verdicts).render()


@pytest.mark.parametrize("archived", [True, False], ids=["archived", "taken out"])
def test_running_a_version_again_until_it_is_ahead_is_a_look_each_time_wherever_the_others_went(archived: bool) -> None:
    def gone(launch: Launch) -> Launch:
        return replace(launch, archived=True) if archived else replace(launch, left=launch.at + 95.0)

    control = Launch(CONTROL, raised(0))
    tried = [gone(Launch("v2", raised(1), at=100.0 * index)) for index in range(5)]
    moment = campaign_at([control, *tried, Launch("v2", raised(7), at=500.0)], planned=1)
    looks = moment.bundles["billing"].reading_scope.looks
    assert looks is not None and (looks.planned, looks.taken) == (1, 6)
    assert moment.called == set()
    other = campaign_at([*_pair("billing", raised(7)), gone(Launch("v3", raised(1)))], planned=1)
    looks = other.bundles["billing"].reading_scope.looks
    assert looks is not None and looks.taken == 1, "a run of another version is no look at this one"
    assert other.called == {("billing", "v2")}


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


def test_a_late_version_is_shown_no_worse_than_nothing() -> None:
    """Its looks are out of the aspect's count, so no claim of safety is made of it, however alike it reads."""
    alike = [int(case % 4 != 0) for case in range(200)]
    safe = [int(case % 8 != 0) for case in range(200)]
    launches = [
        Launch(CONTROL, alike, safe=safe),
        Launch("v2", alike, safe=[1] * 200),
        Launch("v9", alike, at=100.0, safe=[1] * 200),
    ]
    moment = campaign_at(launches, margin=20.0, floors=[RateDrop(max_points=20.0)], planned=1)
    assert (moment.row().reading, moment.row().within_margin) == ("within_margin", True)
    late = moment.row("v9")
    assert (late.reading, late.within_margin, late.within_interval) == ("unclear", False, None)
    assert [(floor.arm_label, floor.status) for floor in moment.readings.floors] == [("v2", "held"), ("v9", "unclear")]
    said = moment.readings.floors[1].reason("the pass rate", control=CONTROL)
    assert "before the campaign's first comparison could be read" in said
    guardrails = {one.contrast.variant_key: one for one in moment.bundles["billing"].guardrails.checks}
    points = {point.model: point for point in moment.bundles["billing"].frontier.subjects[0].points}
    for arm, decision in (("v2", "held"), ("v9", "undecided")):
        guardrail, (boundary,) = guardrails[fixture_variant_key(arm)], points[arm].boundary_checks
        assert guardrail.decision == boundary.decision == decision
        for reason in (guardrail.undecided_reason, boundary.undecided_reason):
            assert (reason is not None and "first comparison could be read" in reason) is (arm == "v9")


def test_a_late_version_that_breaks_a_floor_still_warns() -> None:
    launches = [
        Launch(CONTROL, raised(0, base=100, cases=120), safe=[1] * 120),
        Launch("v2", raised(0, base=100, cases=120), safe=[1] * 120),
        Launch("v9", raised(0, base=30, cases=120), at=100.0, safe=[0] * 120),
    ]
    moment = campaign_at(launches, margin=10.0, floors=[RateDrop(max_points=10.0)], planned=1)
    assert [floor.status for floor in moment.readings.floors] == ["held", "broken"]
    broken = {one.contrast.variant_key: one.decision for one in moment.bundles["billing"].guardrails.checks}
    assert broken[fixture_variant_key("v9")] == "breached"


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


_RATE = "the chance that anything is wrongly shown better or worse is at most "
_WHY_MORE = (
    "That is more than 5% because some comparisons joined after the first results and were not counted until then."
)


@pytest.mark.parametrize(
    ("arrivals", "planned", "states"), [(2, None, "5%"), (5, None, "5.8%"), (9, None, "7.1%"), (9, 1, "5%")]
)
def test_comparisons_added_with_no_plan_state_how_often_the_campaign_could_be_wrong(
    arrivals: int, planned: int | None, states: str
) -> None:
    """Each aspect joins once the ones before it were read, so its comparison was read over fewer than the last: half of
    5% for one look each, times one, a half, a third and so on. The page states what that comes to, never less, in its
    methods and in every aspect's own."""
    aspects = {f"a{index}": 100.0 * index - 10 for index in range(arrivals)}
    arriving = [one for index, label in enumerate(aspects) for one in _pair(label, raised(1), 100.0 * index)]
    moment = campaign_at(arriving, aspects=aspects, planned=planned)
    page = moment.page()
    assert f"{_RATE}{states}." in page
    said = [bundle.multiple_comparisons.families[0].disclosure for bundle in moment.bundles.values()]
    called = said if planned is None else said[:1]
    assert all(f"in at most {states} of campaigns whose versions behave alike." in one for one in called)
    for text in (page, *said):
        assert (_WHY_MORE in text) is (states != "5%")


def _billed(aspect: str, at: float) -> list[Launch]:
    """A pair whose trials are read on two costs, where its question names one axis: a pass rate and a cost are foreseen."""
    return [replace(one, billed=True) for one in _pair(aspect, raised(1), at)]


@pytest.mark.parametrize(
    ("later", "planned", "states"),
    [
        ([_billed("tone", 100)], 1, ["5%", "6%"]),
        ([_billed("tone", 100), _billed("refunds", 200)], 1, ["5%", "6.3%", "6.3%"]),
        ([_pair("tone", raised(1), 100)], 1, ["5%", "5%"]),
        ([_billed("tone", 0)], 1, ["5%", "5%"]),
        ([_billed("tone", 100)], None, ["5%", "5%"]),
    ],
    ids=["one more reading", "a third aspect counted anew", "as foreseen", "in the first launch", "no plan"],
)
def test_an_aspect_that_brings_more_readings_than_were_counted_for_it_states_the_higher_rate(
    later: list[list[Launch]], planned: int | None, states: list[str]
) -> None:
    """The first aspect is read on a pass rate and a cost, and each to come is counted at as many. One that then brings a
    third was missing from what the first was read among: 5% x (1 + 1/5). Once it has, a third aspect is counted at three
    too: 5% x (1 + 2/8), before it runs and after. With no plan the first look spends half, which leaves room for it."""
    aspects = {"billing": BEFORE, **{one[0].aspect: BEFORE for one in later}}
    arriving = [_pair("billing", _CLEAR), *later]
    for landed, rate in enumerate(states, start=1):
        launched = [one for each in arriving[:landed] for one in each]
        moment = campaign_at(launched, aspects=aspects, asks=["cost"], planned=planned)
        page = moment.page()
        assert f"{_RATE}{rate}." in page
        said = [family.disclosure for one in moment.bundles.values() for family in one.multiple_comparisons.families]
        read = [one for one in said if "is called better or worse only" in one]
        assert read and all(f"in at most {rate} of campaigns whose versions behave alike." in one for one in read)
        for text in (page, *read):
            assert (_WHY_MORE in text) is (rate != "5%")


def test_an_aspect_whose_first_one_read_brought_as_many_is_counted_at_that_many() -> None:
    aspects = {"billing": BEFORE, "tone": BEFORE}
    arriving = [*_pair("billing", _CLEAR), *_pair("tone", raised(1), 100)]
    assert f"{_RATE}5%." in campaign_at(arriving, aspects=aspects, asks=["cost"], billed=True, planned=1).page()


def test_versions_added_in_one_launch_are_one_arrival_and_each_look_since_is_paid_for() -> None:
    """One comparison, then four in one launch: 5% x 1/2 x (1 + 4/5), under 5%. Read at three looks, 5% x 3/4 x 1.8."""
    four = [Launch(f"v{index}", raised(1), at=100.0, group="more") for index in range(3, 7)]
    first = _pair("billing", raised(1))
    assert f"{_RATE}5%." in campaign_at([*first, *four]).page()
    again = [
        Launch(arm, raised(1), at=at, starts=start)
        for at, start in ((200.0, 20), (300.0, 40))
        for arm in (CONTROL, "v2")
    ]
    assert f"{_RATE}6.8%." in campaign_at([*first, *four, *again]).page()


def test_a_rate_that_turns_on_an_arrival_nobody_timed_is_not_stated() -> None:
    named = {CONTROL: BEFORE, "v2": BEFORE, "v3": None}
    moment = campaign_at(_pair("billing", raised(1)), arms=named)
    page = moment.page()
    assert _RATE not in page
    assert "is the level the calls of better and worse are held to together over every look taken; " in page
    (family,) = moment.bundles["billing"].multiple_comparisons.families
    assert "which is not shown to hold" in page and family.family_size == 2


def test_an_aspect_read_without_its_campaign_says_so_in_the_reason_a_host_stores() -> None:
    aspects = {"billing": BEFORE, "tone": BEFORE}
    arriving = [*_pair("billing", _CLEAR), *_pair("tone", raised(1))]
    row = campaign_at(arriving, aspects=aspects, planned=1, apart=True).row()
    assert row.reading == "unclear"
    assert "this aspect was read on its own" in row.reason and "is a lead" not in row.reason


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
