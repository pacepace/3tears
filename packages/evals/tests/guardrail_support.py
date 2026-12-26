"""Test support for guardrails: a control and one contrast, judged on a capability and a boundary dimension.

The guardrail suites read the bundle the way every consumer does — through
:func:`~threetears.evals.analysis.assemble_context_bundle` — over a campaign of two arms (the control and
one contrast, one run each) that ran the same cases. Each result carries one score per dimension it is
given, stamped with the axis the judge would stamp: ``task.correct`` on the capability axis and
``boundary.correct`` on the boundary axis, both pass/fail unless a test asks otherwise.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.analysis import AnalysisContextBundle, assemble_context_bundle
from threetears.evals.kernel import CampaignArm
from threetears.evals.kernel.metrics import MeritAxis
from threetears.evals.schema import EvalResult, RubricScore
from threetears.evals.kernel.host import HostProfile
from threetears.evals.schema.models import RubricAxis, RubricScale
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile

__all__ = [
    "BOUNDARY",
    "CAPABILITY",
    "CONTRAST",
    "CONTROL",
    "QUALITY_AXES",
    "QUALITY_QUESTION",
    "two_arm_bundle",
]

CONTROL = "control-model"
CONTRAST = "contrast-model"
CAPABILITY = "task.correct"
BOUNDARY = "boundary.correct"

#: A question asking whether the contrast does the job better, and the axis it names: quality.
QUALITY_QUESTION = "does the contrast do the job better?"
QUALITY_AXES: tuple[MeritAxis, ...] = ("quality",)

#: Per dimension: its name, axis and each arm's per-case scores (control, contrast), None where the judge could
#: not tell.
Scored = tuple[str, RubricAxis, tuple[Sequence[int | None], Sequence[int | None]]]


def two_arm_bundle(
    dimensions: Sequence[Scored],
    *,
    scale: RubricScale = "pass_fail",
    question: str = QUALITY_QUESTION,
    merit_axes: Sequence[MeritAxis] = QUALITY_AXES,
    control: bool | str = True,
    failed: Collection[int] = (),
    host_measures: tuple[Sequence[dict[str, float]], Sequence[dict[str, float]]] | None = None,
    profile: HostProfile | None = None,
    primary: Sequence[str] = (),
    running: bool = False,
) -> AnalysisContextBundle:
    """The control and one contrast over the same cases, each scored on every dimension in ``dimensions``.

    :param dimensions: Each judged dimension: its name, the axis its scores are stamped with and each arm's
        per-case scores, one per case, control first.
    :ptype dimensions: Sequence[Scored]
    :param scale: The scale every dimension is judged on.
    :ptype scale: RubricScale
    :param question: The campaign's question, asked before its runs; empty asks none.
    :ptype question: str
    :param merit_axes: The axes the question names; empty for an unscoped one. Read only with a question.
    :ptype merit_axes: Sequence[MeritAxis]
    :param control: Whether the control arm is declared the control; a model's name declares that one's arm, whether or not
        it has results here.
    :ptype control: bool | str
    :param failed: The cases the contrast's model failed on, which hold no score whatever ``dimensions`` say.
    :ptype failed: Collection[int]
    :param host_measures: Each arm's per-case host measures, control first, when the test reads a measure.
    :ptype host_measures: tuple[Sequence[dict[str, float]], Sequence[dict[str, float]]] | None
    :param profile: The host vocabulary; the toy host's when None.
    :ptype profile: HostProfile | None
    :param primary: The readings the design declares decide the question; with none, its pass rate alone does and every
        other reading is a lead (owner ruling, 2026-12-24).
    :ptype primary: Sequence[str]
    :param running: Whether the contrast's run has trials to come.
    :ptype running: bool
    :return: The assembled bundle.
    :rtype: AnalysisContextBundle
    """
    n_cases = len(dimensions[0][2][0]) if dimensions else len(host_measures[0]) if host_measures else 0
    runs = []
    results: dict[str, list[EvalResult]] = {}
    for side, model in enumerate((CONTROL, CONTRAST)):
        run = make_eval_run(
            status="running" if running and side else "completed",
            candidate_model=model,
            rubric_scales={name: scale for name, _, _ in dimensions},
        )
        runs.append(run)
        results[run.id] = [
            make_eval_result(
                id=f"{model}-{case}",
                eval_run_id=run.id,
                scope_id=run.scope_id,
                model=model,
                test_case_id=f"tc-{case:02d}",
                goal_state_outcomes=[],
                cost_usd=None,
                host_measures=dict(host_measures[side][case]) if host_measures is not None else {},
                rubric_scores=[
                    RubricScore(dim=name, scale=scale, axis=axis, score=score, judge_temperature=0.0)
                    for name, axis, scores in dimensions
                    if (score := scores[side][case]) is not None and not (side and case in failed)
                ],
                candidate_error="the model refused" if side and case in failed else None,
                judge_cannot_tell={
                    name: "It does not say." for name, _, scores in dimensions if scores[side][case] is None
                },
                judge_cannot_tell_boundary=[
                    name for name, axis, scores in dimensions if axis == "boundary" and scores[side][case] is None
                ],
            )
            for case in range(n_cases)
        ]
    campaign = make_aspect_campaign(
        label="b",
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(merit_axes=list(merit_axes) if question else None, primary_readings=list(primary)),
        question=question,
        asked_at=min(run.created_at for run in runs) if question else None,
        control=CampaignArm(
            identity_version=IDENTITY_VERSION,
            label="control",
            role="control",
            variant_key=fixture_variant_key(control if isinstance(control, str) else CONTROL),
        )
        if control
        else None,
        scope_id=runs[0].scope_id,
        name="guardrails",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
    )
    return assemble_context_bundle(
        campaign, storage=ToyhostStorage(runs, results), profile=profile if profile is not None else toyhost_profile()
    )
