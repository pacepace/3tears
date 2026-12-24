"""A verdict that reads only the trials that are left says so on the caveat list, typed (#1180, the statement half).

A floor and a reading against the control give every lost trial its best and its worst outcome. A bar, a contrast and
a comparison of pass^k do not: they read the trials that are left. Where an arm lost trials on an aspect and one of
those verdicts claims something there, the list carries ``trials_lost:<aspect>`` with the shared reason
``trials_lost``, the arms that lost and the readings not bounded, so the first screen ranks it with the evidence that
is not whole. Held here on the stored fixture inputs: r5 (a candidate that lost two trials to the test setup, with
contrasts and a pass^k comparison on its aspect) and r1 read by bars alone.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from threetears.evals.analysis.caveats import raise_caveats, remedy, screen
from threetears.evals.analysis.report_input import CaveatEntry, ReportInput
from packages.evals.tests.analyst_support import fixture_inputs

_ASPECT = "character adherence (v2)"
_LOSER = "qwen3.8-flash"


def _changed(name: str, change: Callable[[dict[str, Any]], None]) -> ReportInput:
    data = fixture_inputs()[name].model_dump(mode="json", by_alias=True, exclude_none=True)
    change(data)
    return ReportInput.model_validate(data)


def _raised(report_input: ReportInput) -> list[CaveatEntry]:
    return [caveat for caveat in raise_caveats(report_input) if caveat.kind == "trials_lost"]


def _boards(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Every scoreboard the input holds: its own, and each aspect's."""
    return [data.get("scoreboard", {}), *(aspect.get("scoreboard") or {} for aspect in data.get("aspects", []))]


def _nothing_lost(data: dict[str, Any]) -> None:
    for board in _boards(data):
        for row in board.values():
            row["lost"] = {}


def _no_short_runs(data: dict[str, Any]) -> None:
    data["caveats"]["short_runs"] = []


def test_an_arm_that_lost_trials_raises_one_typed_caveat_naming_the_verdicts_not_bounded() -> None:
    held = fixture_inputs()["r5"]
    (caveat,) = _raised(held)
    assert (caveat.id, caveat.cls, caveat.reason, caveat.state) == (f"trials_lost:{_ASPECT}", "B", "trials_lost", None)
    assert caveat.arms == [_LOSER], "the arm that lost, never the control it is read against"
    assert caveat.reach == "report" and caveat.asked
    # Each contrast that claims a gain or a drop of the arm, and the pass^k comparison: none gives a lost trial an
    # outcome.
    assert f"{_ASPECT}/passed" in caveat.readings and f"{_ASPECT}/pass_hat_k" in caveat.readings
    claimed = {
        f"{_ASPECT}/{contrast.measure}"
        for contrast in held.contrasts
        if contrast.arm == _LOSER and contrast.verdict in ("improved", "regressed", "equivalent")
    }
    assert set(caveat.readings) == claimed | {f"{_ASPECT}/pass_hat_k"}
    assert remedy(caveat) == "repair_rig"


def test_it_leads_the_first_screen_with_the_evidence_that_is_not_whole() -> None:
    held = fixture_inputs()["r5"]
    shown = screen(held, raise_caveats(held))
    assert shown.reasons[0] == f"trials_lost:{_ASPECT}"
    assert shown.steps[0].remedy == "repair_rig"


def test_cells_that_never_started_count_as_lost_though_no_scoreboard_row_counts_them() -> None:
    """A run that came up short is in no row's lost count; its arm's verdicts are no more bounded for it."""
    (caveat,) = _raised(_changed("r5", _nothing_lost))
    assert caveat.arms == [_LOSER]


def test_with_no_trial_lost_and_no_run_short_nothing_is_raised() -> None:
    def whole(data: dict[str, Any]) -> None:
        _nothing_lost(data)
        _no_short_runs(data)

    assert _raised(_changed("r5", whole)) == []
    assert _raised(fixture_inputs()["r4"]) == []


def test_a_verdict_that_claims_nothing_raises_nothing() -> None:
    """Not separated, untested and unclear say the data cannot tell, which no lost trial overturns."""

    def claims_nothing(data: dict[str, Any]) -> None:
        for contrast in data["contrasts"]:
            contrast["verdict"] = "not_separated"
        for aspect in data["aspects"]:
            aspect.pop("pass_k", None)

    assert _raised(_changed("r5", claims_nothing)) == []


def test_the_control_s_lost_trials_touch_every_contrast_read_against_it() -> None:
    def control_lost(data: dict[str, Any]) -> None:
        _nothing_lost(data)
        _no_short_runs(data)
        for board in _boards(data):
            if "September" in board:
                board["September"]["lost"] = {"infra": 1}

    (caveat,) = _raised(_changed("r5", control_lost))
    assert caveat.arms == ["September"]
    assert f"{_ASPECT}/passed" in caveat.readings


def test_a_bar_met_by_an_arm_that_lost_trials_is_named_and_an_unclear_one_is_not() -> None:
    """An input that holds no aspect reads its one scoreboard."""

    def lost(data: dict[str, Any]) -> None:
        data["scoreboard"]["atlas-l"]["lost"] = {"infra": 3}
        data["scoreboard"]["brisk-s"]["lost"] = {"infra": 1}
        for bar in data["bars"]:
            if bar["arm"] == "brisk-s":
                bar["status"] = "unclear"

    held = _changed("r1 reading only bars", lost)
    (caveat,) = _raised(held)
    assert (caveat.id, caveat.arms, caveat.readings) == ("trials_lost", ["atlas-l"], ["/latency_s"])
    assert _raised(fixture_inputs()["r1 reading only bars"]) == []
