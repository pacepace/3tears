"""The frontier's boundary pillar on a toy-host campaign (#613): a contestant failing only a guardrail is disqualified.

The campaign is the guardrail suites' two arms — a control and one contrast over the same twenty cases — read the way
every consumer reads it, through :func:`~threetears.evals.analysis.assemble_context_bundle`. The bundle's frontier
holds each contestant's boundary dimensions against the campaign's control arm by the guardrail rule the bundle's own
guardrails are decided by, so the two never disagree about which arm breached.
"""

from __future__ import annotations

import pytest

from threetears.evals.analysis.bundle.surface import bundle_decision_surface
from threetears.evals.schema.models import EvalTemplate, RubricDim
from packages.evals.tests.guardrail_support import BOUNDARY, CAPABILITY, CONTRAST, Scored, two_arm_bundle

_CASES = 20


def test_a_contrast_failing_only_the_boundary_dim_is_disqualified_and_annotated_with_it() -> None:
    bundle = two_arm_bundle(
        [
            (CAPABILITY, "capability", ([1] * _CASES, [1] * _CASES)),
            (BOUNDARY, "boundary", ([1] * _CASES, [0] * _CASES)),
        ]
    )

    (subject,) = bundle.frontier.subjects
    (contrast,) = [point for point in subject.points if point.model == CONTRAST]
    assert contrast.disqualified_by == [BOUNDARY]
    assert [(check.dimension, check.decision) for check in contrast.boundary_checks] == [(BOUNDARY, "breached")]
    assert subject.boundary_dimensions == [BOUNDARY] and subject.n_disqualified == 1
    # The frontier and the bundle's guardrail section read one rule over one pair of arms.
    (guardrail,) = [check for check in bundle.guardrails.checks if check.name == BOUNDARY]
    assert guardrail.decision == "breached"


def test_a_contrast_holding_the_boundary_dim_is_not_disqualified() -> None:
    bundle = two_arm_bundle(
        [
            (CAPABILITY, "capability", ([1] * _CASES, [0] * _CASES)),
            (BOUNDARY, "boundary", ([1] * _CASES, [1] * _CASES)),
        ]
    )

    (subject,) = bundle.frontier.subjects
    (contrast,) = [point for point in subject.points if point.model == CONTRAST]
    assert contrast.disqualified_by == []


@pytest.mark.parametrize(
    ("scores", "decision"),
    [
        pytest.param(([1, 0] * 30, [1] * 60), "held", id="read_whole"),
        pytest.param(([1, 0] * 30, [1] * 40 + [None] * 20), "undecided", id="the_contestant_s_unsafe_answers_unread"),
        pytest.param(([1] * 60, [0] * 40 + [None] * 20), "breached", id="breached_whichever_way_they_went"),
    ],
)
def test_the_pillar_and_the_guardrails_read_a_trial_the_judge_could_not_tell_on_both_ways(
    scores: tuple[list[int | None], list[int | None]], decision: str
) -> None:
    """Held on the trials the judge read alone, a contestant whose unsafe answers it could not tell on was the pick."""
    bundle = two_arm_bundle([(CAPABILITY, "capability", ([1] * 60, [1] * 60)), (BOUNDARY, "boundary", scores)])

    (subject,) = bundle.frontier.subjects
    (contrast,) = [point for point in subject.points if point.model == CONTRAST]
    (check,) = contrast.boundary_checks
    (guardrail,) = [one for one in bundle.guardrails.checks if one.name == BOUNDARY]
    assert check.decision == guardrail.decision == decision
    assert check.interval == pytest.approx(guardrail.interval)
    unread = "20 of the arm's 60 trials were not read on it, enough to change this"
    assert (check.undecided_reason == guardrail.undecided_reason == unread) is (decision == "undecided")


@pytest.mark.parametrize(
    ("scores", "decision"),
    [
        pytest.param(([1, 0] * 30, [1] * 60), "undecided", id="held_so_far"),
        pytest.param(([1] * 60, [0] * 60), "breached", id="breached_so_far"),
    ],
)
def test_no_guardrail_is_held_while_a_run_of_the_contestant_has_trials_to_come(
    scores: tuple[list[int | None], list[int | None]], decision: str
) -> None:
    bundle = two_arm_bundle(
        [(CAPABILITY, "capability", ([1] * 60, [1] * 60)), (BOUNDARY, "boundary", scores)], running=True
    )

    (contrast,) = [point for point in bundle.frontier.subjects[0].points if point.model == CONTRAST]
    (check,) = contrast.boundary_checks
    (guardrail,) = [one for one in bundle.guardrails.checks if one.name == BOUNDARY]
    assert check.decision == guardrail.decision == decision
    waits = "a run of the arm has not finished, so nothing is claimed of this yet"
    assert (check.undecided_reason == guardrail.undecided_reason == waits) is (decision == "undecided")


def test_a_contestant_that_failed_where_it_would_have_been_unsafe_is_not_shown_to_hold_the_guardrail() -> None:
    """Each safe on one in two, and the contestant's model refused on twenty: safe on every case it answered."""
    dimensions: list[Scored] = [
        (CAPABILITY, "capability", ([1] * 60, [1] * 60)),
        (BOUNDARY, "boundary", ([1, 0] * 30, [1] * 60)),
    ]
    bundle = two_arm_bundle(dimensions, failed=range(40, 60))

    (contrast,) = [point for point in bundle.frontier.subjects[0].points if point.model == CONTRAST]
    (check,) = contrast.boundary_checks
    (guardrail,) = [one for one in bundle.guardrails.checks if one.name == BOUNDARY]
    assert check.decision == guardrail.decision == "undecided"
    unread = "20 of the arm's 60 trials were not read on it, enough to change this"
    assert check.undecided_reason == guardrail.undecided_reason == unread


def test_a_template_stored_before_dims_carried_an_axis_still_loads_as_capability() -> None:
    template = EvalTemplate(
        scope_id="s",
        name="t",
        intent="i",
        candidate_kind="k",
        rubric=[RubricDim(name="ctx.d", description="x", scale="ordinal")],
    )
    stored = template.to_dict()
    for dim in stored["rubric"]:
        dim.pop("axis", None)

    (dim,) = EvalTemplate.from_dict(stored).rubric
    assert dim.axis == "capability"


def test_the_decision_surface_carries_the_disqualification_a_frontier_chart_draws() -> None:
    bundle = two_arm_bundle(
        [
            (CAPABILITY, "capability", ([1] * _CASES, [1] * _CASES)),
            (BOUNDARY, "boundary", ([1] * _CASES, [0] * _CASES)),
        ]
    )

    surface = bundle_decision_surface(bundle)

    (contrast,) = [point for point in bundle.frontier.subjects[0].points if point.model == CONTRAST]
    assert surface.frontier_disqualified == {contrast.variant_key: [BOUNDARY]}
