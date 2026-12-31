"""A cost floor read held says, once for a page, what its cases cannot rule out.

"Costs less" is a claim of safety read on a t interval over the cases' costs. A candidate that is cheaper on every
reply but a rare, very dear one reads as cheaper whenever the sample holds no such reply, and nothing in the sample
says one exists. No interval on those cases can know it, so the claim stands and says what it rests on: how many
cases, and that a rare, very dear reply could be missed. A floor read broken (the candidate costs more) says nothing
of the kind: a rare dear reply would only strengthen it.
"""

from __future__ import annotations

from threetears.evals.analysis.floors import FloorDecision, FloorStatus, cost_held_note
from threetears.evals.analysis.report.forms import PageForms


def _status(arm: str, state: str, case: str, *, aspect: str = "billing", fewest: int | None = None) -> FloorStatus:
    return FloorStatus(
        floor=f"{aspect}:cost",
        aspect=aspect,
        arm=f"key-{arm}",
        arm_label=arm,
        status=state,  # type: ignore[arg-type]
        reading=None,
        interval=(-0.002, -0.001) if state == "held" else (0.001, 0.002),
        decision=FloorDecision(case=case, fewest=fewest),  # type: ignore[arg-type]
    )


def _said(statuses: list[FloorStatus]) -> str | None:
    note = cost_held_note(statuses)
    return None if note is None else PageForms.off_page().said(note)


def test_a_cost_floor_read_held_says_how_many_cases_and_what_they_cannot_rule_out() -> None:
    said = _said([_status("v2", "held", "cost_less", fewest=20)])
    assert said == "v2 costs less per reply, from 20 cases; a rare, very dear reply could be missed"


def test_it_is_said_once_for_the_page_over_every_aspect_and_arm_on_the_fewest_cases() -> None:
    statuses = [
        _status("v2", "held", "cost_less", aspect="billing", fewest=30),
        _status("v2", "held", "cost_less", aspect="tone", fewest=20),
        _status("v3", "held", "cost_less", aspect="billing", fewest=24),
    ]
    assert _said(statuses) == "v2 and v3 cost less per reply, from 20 cases; a rare, very dear reply could be missed"


def test_a_candidate_that_costs_more_says_nothing_a_rare_dear_reply_would_only_strengthen_it() -> None:
    assert cost_held_note([_status("v2", "broken", "cost_more")]) is None


def test_an_unclear_cost_floor_claims_nothing_and_says_nothing() -> None:
    assert cost_held_note([_status("v2", "unclear", "cost_unseparated")]) is None
    assert cost_held_note([]) is None


def test_only_the_arms_read_cheaper_are_named() -> None:
    statuses = [_status("v2", "held", "cost_less", fewest=12), _status("v3", "broken", "cost_more")]
    assert _said(statuses) == "v2 costs less per reply, from 12 cases; a rare, very dear reply could be missed"


def test_readings_frozen_before_the_count_was_kept_still_say_what_could_be_missed() -> None:
    said = _said([_status("v2", "held", "cost_less")])
    assert said == "v2 costs less per reply; a rare, very dear reply could be missed"
