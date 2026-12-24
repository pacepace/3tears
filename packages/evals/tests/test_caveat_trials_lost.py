"""A verdict that reads only the trials that are left says so on the caveat list, typed, and leads the first screen
only where the lost trials could change what is claimed (#1180).

A floor and a reading against the control give every lost trial its best and its worst outcome. A bar, a contrast and
a comparison of pass^k do not: they read the trials that are left. Where an arm lost trials on an aspect and one of
those verdicts claims something there, the list carries ``trials_lost:<aspect>`` with the shared reason
``trials_lost``, the arms that lost and the readings that read past them.

**It leads only where the claim's side could change** (``stats.lost_trials_could_flip``): the lost trials counted as
all failed and then all passed for a claim about the pass rate, and from one trial in twenty of an arm's for a claim
no count bounds. Otherwise it is a note in the method. Held here on the stored fixture inputs: r5 (a candidate that
lost 2 of its 897 trials, with contrasts and a pass^k comparison on its aspect) and r1 read by bars alone.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from threetears.evals.analysis.caveats import caveat_step, raise_caveats, remedy, screen
from threetears.evals.analysis.report_input import CaveatEntry, ReportInput
from threetears.evals.analysis.stats import lost_trials_could_flip
from packages.evals.tests.analyst_support import fixture_inputs

_ASPECT = "character adherence (v2)"
_LOSER, _CONTROL = "qwen3.8-flash", "September"


def _changed(name: str, *changes: Callable[[dict[str, Any]], None]) -> ReportInput:
    data = fixture_inputs()[name].model_dump(mode="json", by_alias=True, exclude_none=True)
    for change in changes:
        change(data)
    return ReportInput.model_validate(data)


def _raised(report_input: ReportInput) -> list[CaveatEntry]:
    return [caveat for caveat in raise_caveats(report_input) if caveat.kind == "trials_lost"]


def _nothing_lost(data: dict[str, Any]) -> None:
    for row in data["scoreboard"].values():
        row["lost"] = {}
        if row.get("ran") is not None:
            row["usable"] = row["ran"]


def _no_short_runs(data: dict[str, Any]) -> None:
    data["caveats"]["short_runs"] = []


def _lost(arm: str, lost: int, *, passed: int | None = None) -> Callable[[dict[str, Any]], None]:
    """``arm`` lost ``lost`` of the 897 trials it ran, and passed ``passed`` of the rest (as stored where None)."""

    def change(data: dict[str, Any]) -> None:
        row = data["scoreboard"][arm]
        row["lost"], row["usable"] = {"infra": lost}, row["ran"] - lost
        if passed is not None:
            row["passed"] = passed

    return change


# =============================================================================
# The rule
# =============================================================================


def test_no_trial_lost_changes_nothing() -> None:
    assert lost_trials_could_flip(0, 100) is False
    assert lost_trials_could_flip(0, 100, passed=60, against=(50, 100, 0)) is False


def test_a_contrast_of_pass_rates_gives_each_lost_trial_both_outcomes() -> None:
    """695 of 895 against 765 of 897: two lost trials cannot close seven points. Fifty of a hundred against fifty-one
    of a hundred, with four lost: all passed the candidate leads, all failed it trails."""
    assert lost_trials_could_flip(2, 897, passed=695, against=(765, 897, 0)) is False
    assert lost_trials_could_flip(4, 104, passed=50, against=(51, 100, 0)) is True
    # The other arm's lost trials count the same, taken the other way.
    assert lost_trials_could_flip(0, 100, passed=51, against=(50, 104, 4)) is True
    assert lost_trials_could_flip(0, 897, passed=765, against=(695, 897, 2)) is False


def test_a_bar_on_a_pass_rate_changes_side_where_the_line_lies_between_the_two_outcomes() -> None:
    """Eighty-eight passed of ninety-six usable, four lost: between 88% and 92% of the hundred it ran."""
    assert lost_trials_could_flip(4, 100, passed=88, line=0.90) is True
    assert lost_trials_could_flip(4, 100, passed=88, line=0.80) is False
    assert lost_trials_could_flip(4, 100, passed=88, line=0.95) is False


def test_a_claim_no_count_bounds_is_read_by_the_stated_share() -> None:
    """A mean cost, a score, a pass^k: from more than one trial in twenty."""
    assert lost_trials_could_flip(1, 897) is False
    assert lost_trials_could_flip(5, 100) is False
    assert lost_trials_could_flip(6, 100) is True


def test_an_arm_that_lost_every_trial_could_change_any_claim() -> None:
    assert lost_trials_could_flip(10, 10, passed=0, against=(5, 10, 0)) is True
    assert lost_trials_could_flip(10, 10, passed=0, line=0.5) is True


def test_counts_that_cannot_be_are_refused() -> None:
    with pytest.raises(ValueError, match="passed 9 and lost 3 of the 10"):
        lost_trials_could_flip(3, 10, passed=9, line=0.5)
    with pytest.raises(ValueError, match="not both"):
        lost_trials_could_flip(1, 10, passed=5, against=(5, 10, 0), line=0.5)


# =============================================================================
# The caveat
# =============================================================================


def test_two_trials_lost_of_897_are_a_note_in_the_method_naming_what_read_past_them() -> None:
    """r5 as stored: the candidate's seven-point drop cannot change side on two trials, and two of 897 is no share
    that moves a mean. Typed, with its arm and readings, and off the first screen."""
    held = fixture_inputs()["r5"]
    (caveat,) = _raised(held)
    assert (caveat.id, caveat.cls, caveat.reason, caveat.state) == (f"trials_lost:{_ASPECT}", "B", "trials_lost", None)
    assert caveat.reach == "method"
    assert caveat.arms == [_LOSER], "the arm that lost, never the control it is read against"
    claimed = {
        f"{_ASPECT}/{contrast.measure}"
        for contrast in held.contrasts
        if contrast.arm == _LOSER and contrast.verdict in ("improved", "regressed", "equivalent")
    }
    assert set(caveat.readings) == claimed | {f"{_ASPECT}/pass_hat_k"}
    assert remedy(caveat) == "repair_rig"
    assert caveat.id not in screen(held, raise_caveats(held)).reasons


def test_it_leads_the_first_screen_where_an_arm_lost_more_than_one_trial_in_twenty() -> None:
    held = _changed("r5", _lost(_LOSER, 90, passed=630))
    (caveat,) = _raised(held)
    assert caveat.reach == "report" and caveat.asked
    shown = screen(held, raise_caveats(held))
    assert shown.reasons[0] == f"trials_lost:{_ASPECT}"
    assert shown.steps[0].remedy == "repair_rig"


def test_it_leads_where_the_lost_trials_could_change_the_side_of_the_pass_rate_s_contrast() -> None:
    """Under one in twenty, and enough: the candidate trails by 5 trials of 897, and lost 12."""
    held = _changed("r5", _lost(_LOSER, 12, passed=760))
    (caveat,) = _raised(held)
    assert caveat.reach == "report"
    # One trial fewer lost than it trails by: no outcome of them closes the gap.
    quiet = _changed("r5", _lost(_LOSER, 4, passed=760))
    assert [caveat.reach for caveat in _raised(quiet)] == ["method"]


def test_the_control_s_lost_trials_touch_every_contrast_read_against_it() -> None:
    held = _changed("r5", _nothing_lost, _no_short_runs, _lost(_CONTROL, 90))
    (caveat,) = _raised(held)
    assert caveat.arms == [_CONTROL] and caveat.reach == "report"
    assert f"{_ASPECT}/passed" in caveat.readings


def test_cells_that_never_started_lead_though_no_scoreboard_row_counts_them() -> None:
    """A run that came up short is in no row's lost count: how many it lost is not known, so it leads."""
    (caveat,) = _raised(_changed("r5", _nothing_lost))
    assert caveat.arms == [_LOSER] and caveat.reach == "report"


def test_with_no_trial_lost_and_no_run_short_nothing_is_raised() -> None:
    assert _raised(_changed("r5", _nothing_lost, _no_short_runs)) == []
    assert _raised(fixture_inputs()["r4"]) == []


def test_a_verdict_that_claims_nothing_raises_nothing() -> None:
    """Not separated, untested and unclear say the data cannot tell, which no lost trial overturns."""

    def claims_nothing(data: dict[str, Any]) -> None:
        for contrast in data["contrasts"]:
            contrast["verdict"] = "not_separated"
        for aspect in data["aspects"]:
            aspect.pop("pass_k", None)

    assert _raised(_changed("r5", claims_nothing, _lost(_LOSER, 90, passed=630))) == []


def test_a_bar_met_by_an_arm_that_lost_trials_is_named_and_an_unclear_one_is_not() -> None:
    """An input that holds no aspect reads its one scoreboard; its rows count no trials, so the loss leads."""

    def lost(data: dict[str, Any]) -> None:
        data["scoreboard"]["atlas-l"]["lost"] = {"infra": 3}
        data["scoreboard"]["brisk-s"]["lost"] = {"infra": 1}
        for bar in data["bars"]:
            if bar["arm"] == "brisk-s":
                bar["status"] = "unclear"

    (caveat,) = _raised(_changed("r1 reading only bars", lost))
    assert (caveat.id, caveat.arms, caveat.readings, caveat.reach) == (
        "trials_lost",
        ["atlas-l"],
        ["/latency_s"],
        "report",
    )
    assert _raised(fixture_inputs()["r1 reading only bars"]) == []


# =============================================================================
# A bar on a rate is read on its own counts
# =============================================================================

_RATE, _SCORE = "persona.booth_stays_offstage", "__outcome__"


def _bar(measure: str, line: float, *, held: int | None = None) -> Callable[[dict[str, Any]], None]:
    """The candidate lost 37 of its 897 trials (4.1%, under one in twenty), and meets a bar at ``line`` on
    ``measure``; for the pass/fail dimension it held ``held`` of the 860 observations left."""

    def change(data: dict[str, Any]) -> None:
        _lost(_LOSER, 37)(data)
        _no_short_runs(data)
        for contrast in data["contrasts"]:
            contrast["verdict"] = "not_separated"
        for aspect in data["aspects"]:
            aspect.pop("pass_k", None)
        stat = data["judged"][measure]["per_arm"][_LOSER]
        if held is not None:
            stat["mean"], stat["n"] = held / 860, 860
        data["bars"] = [
            {
                "aspect": _ASPECT,
                "arm": _LOSER,
                "measure": measure,
                "bar": line,
                "direction": "higher_is_better",
                "status": "met",
                "value": stat["mean"],
            }
        ]

    return change


def test_a_bar_on_a_rate_leads_where_the_lost_trials_could_put_it_on_the_other_side_of_its_line() -> None:
    """800 of 860 held, a 90% bar met, 37 trials lost: had they all failed it is 800 of 897, 89.2%. Under one trial
    in twenty, so the share alone would have left it a note."""
    assert lost_trials_could_flip(37, 897) is False
    (caveat,) = _raised(_changed("r5", _bar(_RATE, 0.90, held=800)))
    assert (caveat.reach, caveat.arms, caveat.readings) == ("report", [_LOSER], [f"{_ASPECT}/{_RATE}"])
    held = _changed("r5", _bar(_RATE, 0.90, held=800))
    assert screen(held, raise_caveats(held)).reasons[0] == f"trials_lost:{_ASPECT}"


def test_a_bar_on_a_rate_that_no_outcome_of_the_lost_trials_could_turn_is_a_note() -> None:
    """The same loss against an 80% bar: all failed it is still 89.2%."""
    (caveat,) = _raised(_changed("r5", _bar(_RATE, 0.80, held=800)))
    assert caveat.reach == "method"


def test_a_bar_on_a_score_has_no_count_to_bound_it_and_is_read_by_the_share() -> None:
    """A 1-to-5 score's lost trials have no best and worst outcome a count gives: under one in twenty, a note."""
    (caveat,) = _raised(_changed("r5", _bar(_SCORE, 4.4)))
    assert (caveat.reach, caveat.readings) == ("method", [f"{_ASPECT}/{_SCORE}"])


# =============================================================================
# The remedy follows the cause
# =============================================================================


def _lost_by(arm: str, **causes: int) -> Callable[[dict[str, Any]], None]:
    """``arm`` lost trials of the 897 it ran, by cause, and passed 630 of the rest; no run of its came up short."""

    def change(data: dict[str, Any]) -> None:
        _no_short_runs(data)
        row = data["scoreboard"][arm]
        row["lost"], row["usable"], row["passed"] = dict(causes), row["ran"] - sum(causes.values()), 630

    return change


def test_trials_the_rig_lost_are_closed_by_its_repair() -> None:
    (caveat,) = _raised(_changed("r5", _lost_by(_LOSER, infra=90)))
    assert (caveat.id, caveat.reason) == (f"trials_lost:{_ASPECT}", "trials_lost")
    assert remedy(caveat) == caveat_step(caveat).remedy == "repair_rig"
    assert f"{_ASPECT}/production_replicating_cost" in caveat.readings, "every claim read past them"


def test_trials_no_declared_pass_check_was_read_on_are_closed_by_recording_the_checks_and_running_again() -> None:
    """Nothing in the rig broke: the checks were not recorded. They are lost to the pass alone, so only the pass
    rate's contrast and the pass^k comparison are named."""
    (caveat,) = _raised(_changed("r5", _lost_by(_LOSER, pass_unread=90)))
    assert (caveat.id, caveat.reason) == (f"trials_lost:{_ASPECT}:pass_unread", "not_recorded")
    assert remedy(caveat) == caveat_step(caveat).remedy == "record_and_rerun"
    assert caveat.readings == [f"{_ASPECT}/pass_hat_k", f"{_ASPECT}/passed"]
    assert (caveat.kind, caveat.cls, caveat.arms, caveat.reach) == ("trials_lost", "B", [_LOSER], "report")


def test_an_arm_that_lost_trials_both_ways_says_both_each_with_its_own_remedy() -> None:
    rig, unread = _raised(_changed("r5", _lost_by(_LOSER, infra=50, pass_unread=40)))
    assert (rig.id, rig.reason, remedy(rig)) == (f"trials_lost:{_ASPECT}", "trials_lost", "repair_rig")
    assert (unread.id, unread.reason) == (f"trials_lost:{_ASPECT}:pass_unread", "not_recorded")
    assert remedy(unread) == caveat_step(unread).remedy == "record_and_rerun"
    # The rig's loss is behind every claim; the unread checks only behind the pass's.
    assert set(unread.readings) == {f"{_ASPECT}/pass_hat_k", f"{_ASPECT}/passed"} < set(rig.readings)
    assert rig.reach == unread.reach == "report", "one loss, weighed whole: ninety trials of 897"


def test_two_arms_each_losing_one_way_are_each_named_under_their_cause() -> None:
    held = _changed("r5", _lost_by(_LOSER, infra=90), _lost_by(_CONTROL, pass_unread=90))
    rig, unread = _raised(held)
    assert (rig.arms, unread.arms) == ([_LOSER], [_CONTROL])
    assert (remedy(rig), remedy(unread)) == ("repair_rig", "record_and_rerun")
