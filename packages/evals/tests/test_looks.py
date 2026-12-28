"""Looks: how often a contrast's test could have been read again on more or different evidence, and the plan in force.

A look is an occasion on which a contrast's test could have been read again on more or different evidence: one more
chance for a test with no true difference behind it to separate (judges design §6). Held here:

- **What counts** (:func:`~threetears.evals.analysis.significance.looks_taken`): the first look is the first moment
  both arms held a result; each later occasion that changed what the test reads is one more, counted once however many
  results it brought: a launch, a membership write (runs joining after their results were scored, runs leaving), a
  re-measure, a re-judge. More cases run on one arm and then on the other are one look, at the launch that paired them.
  Re-judges are stored per result, so their count is a lower bound. A judge repeat, a second judge's pass and a measure
  attestation change no value the test reads, and are not counted.
- **What the bundle says** (``reading_scope.looks``): the most looks any contrast of the aspect had, from the runs and
  the aspect's append-only membership record, so a run removed or deleted never erases the look it made; whether the
  count is a lower bound (a fact it needs is not stored); the plan in force, and a plan declared after the first look
  as ``late_plan`` and no plan.
- **What a plan changes**, through the bundle: the aspect's family reads each look at α/L and states α; a floor's
  ``held`` (rate and cost), a guardrail's ``held`` and a campaign row's ``within_margin`` read on the interval at
  ``1 − (1 − level)/L``, and the cases an unclear row projects are sized at that level. With no plan a call and a row's
  ``within_margin`` are read at the part of the 5% this look may spend, and a floor and a guardrail do not move.
- **What a reader of a campaign that took an undeclared second look is told**, as typed values: the aspect's looks
  ``{planned: None, taken: 2}`` and one caveat of kind ``looks``, class D, naming the aspect's claims and carrying the
  looks and the false-separation rate measured for them; at method reach where the aspect claims nothing or the
  campaign was created before looks were counted; raised under a plan whose keeping a lower-bound count cannot show.
- **The engine records membership** on create, add, remove and delete, and stamps a campaign it creates.

What the plan buys, and what looking without one costs, is measured in ``test_simulated_looks.py``.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from threetears.evals.analysis import (
    AnalysisContextBundle,
    CampaignReport,
    assemble_context_bundle,
    build_code_only_report,
    campaigns,
)
from threetears.evals.analysis.report.campaign.page import build_campaign_report
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.bundle.assemble import assemble_aspects
from threetears.evals.analysis.campaign_bundle import build_campaign_bundle
from threetears.evals.analysis.campaign_readings import CampaignReadings, campaign_readings
from threetears.evals.analysis.caveats import UnkeptPlan, caveat_list, plan_unshown, unkept_plan
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.floors import (
    floor_projection,
    floor_readings,
    margin_held,
    project_sample,
    read_floor,
)
from threetears.evals.analysis.analyst.facts import contrasts_list, readings_list
from threetears.evals.analysis.report.block_spec import block_look, complete_chart
from threetears.evals.analysis.report.charts import drawn_head
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import format_figure, resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.vocabulary import joint_level, looks_of
from threetears.evals.analysis.report.model import DisclosureBlock, TableBlock
from threetears.evals.analysis.report.number_forms.intervals import interval_level, level_text
from threetears.evals.analysis.report.parts.full_results import every_table
from threetears.evals.analysis.report.blocks import ChartBlock
from threetears.evals.analysis.report.parts.resolve import resolve_chart
from threetears.evals.analysis.report.parts.appendix_words import CALLED_LEAD_DECIDED
from threetears.evals.analysis.report.parts.words import UNSHOWN_LOOKS_LEVEL, UNSHOWN_PLAN_LEVEL
from threetears.evals.analysis.report_input import (
    Aspect,
    CaveatEntry,
    ContrastFamily,
    FalseSeparation,
    ReportInput,
    report_input_digest,
)
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.significance import (
    FALSE_SEPARATION,
    SeparationTest,
    look_sizes,
    looks_alpha,
    looks_confidence,
    looks_false_separation,
    looks_taken,
    measured_upper_bound,
    plan_kept,
    read_share,
)
from threetears.evals.analysis.stats import (
    INTERVAL_LEVEL,
    SIGNIFICANCE_ALPHA,
    bounded_difference_interval,
    difference_interval,
    t_critical_two_sided,
)
from threetears.evals.kernel import CampaignArm
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.chart_query import ChartQuery, PlannedChart
from threetears.evals.kernel.host import HostProfile, MeasureRegistry
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.kernel.declaration import CostLower, DecisionClause, Floor, MembershipChange, RateDrop
from threetears.evals.run.curation import delete_run
from threetears.evals.schema import EvalResult, RoleUsage
from threetears.evals.schema.models import (
    ClaimRegrade,
    ClaimRegradePrior,
    ClaimRescore,
    EvalRun,
    GoalStateOutcome,
    JudgeRepeat,
    JudgeRescore,
    MeasureRemeasure,
    RepeatedScore,
    RunLifetime,
)
from threetears.evals.schema.job_lease import JobLoss
from packages.evals.tests.campaign_moment_support import CONTROL as NAMED_CONTROL
from packages.evals.tests.campaign_moment_support import Launch, campaign_at, raised
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    memory_storage,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.report_shapes_support import Shape, s1_change, s2_choice
from packages.evals.tests.simulation_support import SeededDraws, family_verdicts

_START = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
_CONTROL, _CANDIDATE = "control-model", "candidate-model"
_ASPECT = "b"
_PLAN = 3

#: Which arms one launch runs.
Sides = Literal["both", "control", "candidate"]


def _at(minutes: float) -> datetime:
    return _START + timedelta(minutes=minutes)


def _stamp(minutes: float) -> str:
    return _at(minutes).isoformat()


# --- what counts -------------------------------------------------------------------------------------------------------


def _cases(arm: str, at: float, cases: range, occasion: str) -> list[tuple[datetime, str, str, str]]:
    """One launch's results on one arm, a minute apart."""
    return [(_at(at + index), arm, f"c{case}", occasion) for index, case in enumerate(cases)]


_AB = ("a", "b")


def test_one_launch_of_both_arms_is_one_look() -> None:
    assert looks_taken([*_cases("a", 0, range(20), "g1"), *_cases("b", 0, range(20), "g1")], arms=_AB) == (1, False)


def test_two_arms_launched_alone_one_after_the_other_are_one_look() -> None:
    """Nothing could be read across the two arms until the second held a result: that moment is the first look."""
    assert looks_taken([*_cases("a", 0, range(20), "run-a"), *_cases("b", 90, range(20), "run-b")], arms=_AB) == (
        1,
        False,
    )


def test_a_launch_that_adds_cases_after_the_first_look_is_one_more_look() -> None:
    """The step a remedy proposes (add cases, read again) launches runs: each such launch is a look."""
    first = [*_cases("a", 0, range(20), "g1"), *_cases("b", 0, range(20), "g1")]
    second = [*_cases("a", 60, range(20, 40), "g2"), *_cases("b", 60, range(20, 40), "g2")]
    third = [*_cases("a", 120, range(40, 60), "g3"), *_cases("b", 120, range(40, 60), "g3")]
    assert looks_taken([*first, *second], arms=_AB) == (2, False)
    assert looks_taken([*first, *second, *third], arms=_AB) == (3, False)


def test_new_cases_run_on_one_arm_and_then_the_other_are_one_look() -> None:
    """The first launch's cases pair with nothing yet, so the test reads what it read; the second pairs them."""
    first = [*_cases("a", 0, range(20), "g1"), *_cases("b", 0, range(20), "g1")]
    one_arm = _cases("a", 60, range(20, 40), "run-a2")
    assert looks_taken([*first, *one_arm], arms=_AB) == (1, False), "cases one arm alone ran change no paired read"
    other_arm = _cases("b", 90, range(20, 40), "run-b2")
    assert looks_taken([*first, *one_arm, *other_arm], arms=_AB) == (2, False)


def test_more_trials_of_held_cases_on_one_arm_are_a_look() -> None:
    """A repeat of cases both arms hold changes what the paired test reads at once."""
    first = [*_cases("a", 0, range(20), "g1"), *_cases("b", 0, range(20), "g1")]
    assert looks_taken([*first, *_cases("a", 60, range(20), "run-a2")], arms=_AB) == (2, False)


def test_changes_after_the_first_look_count_and_changes_before_it_do_not() -> None:
    deliveries = [*_cases("a", 0, range(20), "run-a"), *_cases("b", 30, range(20), "run-b")]
    assert looks_taken(deliveries, arms=_AB, changes=[(_at(10), "remeasure-1")]) == (1, False)
    assert looks_taken(deliveries, arms=_AB, changes=[(_at(60), "remeasure-1"), (_at(70), "remeasure-2")]) == (3, False)


def test_a_departed_run_s_look_is_counted_and_dates_the_first_look() -> None:
    """A swap: the first launch's runs left in the write that joined their replacements, which were scored earlier and
    joined then. The look at the first launch happened, and the write is one more."""
    replaced = [*_cases("a", 300, range(20), "join-1"), *_cases("b", 300, range(20), "join-1")]
    swap = [(_at(300), "join-1")]
    assert looks_taken(replaced, arms=_AB, changes=swap, departed=[(_at(0), "g1")]) == (2, False)
    assert looks_taken(replaced, arms=_AB, changes=swap) == (1, False), "with the departure unrecorded, it is erased"


def test_a_re_judge_pass_is_one_look_and_the_count_a_lower_bound() -> None:
    """One pass re-judging a result on each arm is one look; a result re-judged twice was in two passes at least."""
    deliveries = [*_cases("a", 0, range(20), "g1"), *_cases("b", 0, range(20), "g1")]
    assert looks_taken(deliveries, arms=_AB, rejudges=[[_at(100)], [_at(101)]]) == (2, True)
    assert looks_taken(deliveries, arms=_AB, rejudges=[[_at(100), _at(200)], [_at(101)]]) == (3, True)
    assert looks_taken(deliveries, arms=_AB, rejudges=[[_at(-5)]]) == (1, False), "before the first look: no look"


def test_with_fewer_than_two_arms_holding_a_result_there_is_no_contrast_to_look_at() -> None:
    assert looks_taken(_cases("a", 0, range(20), "g1"), arms=_AB) is None
    assert looks_taken([], arms=_AB) is None


def test_a_plan_reads_each_look_at_alpha_over_its_looks_and_a_held_claim_at_its_tail_over_them() -> None:
    assert looks_alpha(None) == looks_alpha(1) == SIGNIFICANCE_ALPHA
    assert looks_alpha(4) == pytest.approx(SIGNIFICANCE_ALPHA / 4)
    assert looks_confidence(INTERVAL_LEVEL, None) == looks_confidence(INTERVAL_LEVEL, 1) == INTERVAL_LEVEL
    assert looks_confidence(INTERVAL_LEVEL, 5) == pytest.approx(1 - (1 - INTERVAL_LEVEL) / 5)


# --- the bundle --------------------------------------------------------------------------------------------------------


def _bundle(
    launches: Sequence[tuple[str | None, float, range] | tuple[str | None, float, range, Sides]],
    *,
    planned: int | None = None,
    stamped: bool = True,
    shift: float = 0.0,
    seed: str = "looks",
    rescores: int = 0,
    claim_rescores: int = 0,
    claim_regrades: int = 0,
    repeats: int = 0,
    joined: dict[int, float] | None = None,
    recorded: bool = True,
    unrecorded: Collection[int] = (),
    left: Sequence[MembershipChange] = (),
    record: Sequence[MembershipChange] | None = None,
    declared: float = -1440.0,
    pass_rates: tuple[float, float] | None = None,
    costs: tuple[float, float] | None = None,
    cost_noise: float = 0.0,
    margin: float | None = None,
    floors: Sequence[DecisionClause] = (),
    guardrail_margin: float | None = None,
    stripped: bool = True,
    second_check: bool = False,
    amend_run: Callable[[EvalRun], EvalRun] = lambda run: run,
    amend_result: Callable[[EvalResult], EvalResult] = lambda result: result,
    label: str = _ASPECT,
    decided_on: Sequence[str] | None = None,
    beside: tuple[list[EvalRun], dict[str, list[EvalResult]]] | None = None,
) -> tuple[AnalysisContextBundle, EvalCampaign, dict[str, dict[str, float]]]:
    """A two-arm campaign asked a question, its runs launched as ``launches`` says: each a launch group (None: each
    arm launched alone, the candidate five minutes after the control), when it started in minutes, the cases it ran,
    and which arms. The candidate is shifted by ``shift`` on ``field_accuracy``; each arm passes its one check at its
    ``pass_rates`` share and costs its ``costs`` per reply (plus noise). Each run joins the aspect a minute before it
    starts, or at ``joined[launch index]``, as the membership record says (none where not ``recorded``, nor for the
    launches in ``unrecorded``); ``left`` is
    appended, and ``record`` replaces it whole. The design, its plan and the question are declared at ``declared``. The candidate makes up to one
    destructive call a case, read as a guardrail on its declared range at ``guardrail_margin``. With ``second_check``
    every trial is graded on a second check too, which it always passes: its pass rate is then no one check's, so the
    family holds it beside the checks. Where the arms pass a check, the design declares every reading they carry primary,
    so each is in the family (owner ruling, 2026-12-24: undeclared, the pass rate decides alone). ``amend_run`` and ``amend_result`` rewrite each run and result as stored, for a
    fact no launch says (a take-up, a re-measure, a time). ``label`` names the aspect. ``decided_on`` is
    what its design declares primary, in place of every reading it carries. ``beside`` takes the runs and results stored
    here too, for a campaign that asks several aspects. Returns the bundle, the campaign and each arm's per-case accuracy as written."""
    rng = random.Random(seed)
    # Each other draw on a stream of its own, so the accuracy a seed was chosen for is drawn as it always was.
    passes, spend, calls = (random.Random(f"{seed}:{stream}") for stream in ("passes", "spend", "calls"))
    runs: list[EvalRun] = []
    results: dict[str, list[EvalResult]] = {}
    written: dict[str, dict[str, float]] = {_CONTROL: {}, _CANDIDATE: {}}
    levels: dict[int, float] = {}
    membership: list[MembershipChange] = []
    for index, launch in enumerate(launches):
        group, start, cases = launch[0], launch[1], launch[2]
        sides: Sides = launch[3] if len(launch) == 4 else "both"  # the optional fourth
        for side, model in enumerate((_CONTROL, _CANDIDATE)):
            if sides != "both" and sides != ("control", "candidate")[side]:
                continue
            began = _at(start + (0 if group is not None else side * 5))
            run = make_eval_run(
                id=f"run-{index}-{model}" if label == _ASPECT else f"{label}-{index}-{model}",
                status="completed",
                candidate_model=model,
                launch_group_id=group,
                created_at=began.isoformat(),
            )
            runs.append(run)
            join = (joined or {}).get(index, start - 1)
            if index not in unrecorded:
                membership.append(MembershipChange(run_id=run.id, change="joined", at=_stamp(join)))
            members = []
            for case_index in cases:
                case = f"tc-{case_index:03d}"
                level = levels.setdefault(case_index, rng.gauss(0.0, 0.08))
                value = min(1.0, max(0.0, 0.6 + level + rng.gauss(0.0, 0.05) + (shift if side else 0.0)))
                written[model][case] = round(value, 6)
                destructive = float(side == 1 and calls.random() < 0.1)
                written.setdefault(f"{model}:destructive", {})[case] = destructive
                cost = None if costs is None else round(max(0.0, costs[side] + spend.gauss(0.0, cost_noise)), 7)
                members.append(
                    make_eval_result(
                        id=f"{run.id}-{case}",
                        eval_run_id=run.id,
                        scope_id=run.scope_id,
                        model=model,
                        test_case_id=case,
                        goal_state_outcomes=(
                            []
                            if pass_rates is None
                            else [
                                GoalStateOutcome(expression="ok", passed=passes.random() < pass_rates[side]),
                                *([GoalStateOutcome(expression="filed", passed=True)] if second_check else []),
                            ]
                        ),
                        cost_usd=cost,
                        usage=[] if cost is None else [RoleUsage(role="candidate", model=model, cost_usd=cost)],
                        rubric_scores=[],
                        host_measures={"field_accuracy": round(value, 6)}
                        | ({"fields_stripped": 5.0} if stripped else {})
                        | ({} if guardrail_margin is None else {"destructive_calls": destructive}),
                        scored_at=(began + timedelta(seconds=case_index)).isoformat(),
                        judge_rescores=[
                            JudgeRescore(
                                dims=["extract.d"],
                                prior_judge_error="cut off",
                                judge_model="judge",
                                cost_usd=None,
                                rejudged_at=_stamp(start + 600 + 60 * each),
                            )
                            for each in range(rescores if case_index == cases[0] else 0)
                        ],
                        claim_rescores=[
                            ClaimRescore(
                                criteria=["extract.claims"],
                                prior={"extract.claims": "provider_error"},
                                judge_model="judge",
                                cost_usd=None,
                                rejudged_at=_stamp(start + 600 + 60 * each),
                            )
                            for each in range(claim_rescores if case_index == cases[0] else 0)
                        ],
                        claim_regrades=[
                            ClaimRegrade(
                                criteria=["extract.claims"],
                                prior={"extract.claims": ClaimRegradePrior(fingerprint="a" * 64, loss="unreadable")},
                                fingerprints={"extract.claims": "b" * 64},
                                judge_model="judge",
                                cost_usd=None,
                                rejudged_at=_stamp(start + 600 + 60 * each),
                            )
                            for each in range(claim_regrades if case_index == cases[0] else 0)
                        ],
                        judge_repeats=[
                            JudgeRepeat(
                                judge_model="judge",
                                scores=[
                                    RepeatedScore(
                                        dim="extract.d",
                                        scale="ordinal",
                                        first_score=3,
                                        first_served_model="judge",
                                        first_judge_config_id="judge-config",
                                        error="cut off",
                                    )
                                ],
                                repeated_at=_stamp(start + 700 + 60 * each),
                            )
                            for each in range(repeats if case_index == cases[0] else 0)
                        ],
                    )
                )
            results[run.id] = members
    carried = ["field_accuracy", *(["fields_stripped"] if stripped else []), "ok", *(["filed"] if second_check else [])]
    primary = list(decided_on) if decided_on is not None else [] if pass_rates is None else [*carried, "passed"]
    campaign = make_aspect_campaign(
        label=label,
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(merit_axes=["quality"], planned_looks=planned, primary_readings=primary),
        question="is the candidate better?",
        asked_at=_stamp(declared),
        control=CampaignArm(
            label="control",
            role="control",
            variant_key=fixture_variant_key(_CONTROL),
            identity_version=IDENTITY_VERSION,
            named_at=_stamp(declared),
        ),
        margin=margin,
        floors=floors,
        scope_id=runs[0].scope_id,
        name="looks",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
        looks_rule=1 if stamped else None,
    )
    changes = [*membership, *left] if recorded else list(left)
    # One id for every campaign built, so two that differ in one stored fact differ in nothing else.
    held = campaign.aspects[0].model_copy(update={"membership": changes if record is None else list(record)})
    campaign = campaign.model_copy(update={"id": "looks-campaign", "aspects": [held]})
    profile = _unranged_accuracy() if guardrail_margin is None else _with_guardrail(guardrail_margin)
    runs = [amend_run(run) for run in runs]
    results = {run_id: [amend_result(result) for result in members] for run_id, members in results.items()}
    bundle = assemble_context_bundle(campaign, storage=ToyhostStorage(runs, results), profile=profile)
    if beside is not None:
        beside[0].extend(runs)
        beside[1].update(results)
    return bundle, campaign, written


#: The toy host's measures with ``field_accuracy`` declaring no range, so a family reads its contrast by the t test:
#: a reading on 0 to 1 is read by the bounded test, and a plan's keeping is shown on the bounded test and not on the t
#: test, so these campaigns read a family by each, the accuracy on the t test and the pass rate on the bounded one.
_MEASURES = tuple(
    descriptor.model_copy(update={"value_range": None}) if descriptor.name == "field_accuracy" else descriptor
    for descriptor in TOYHOST_MEASURES
)


def _unranged_accuracy() -> HostProfile:
    """The toy host with ``field_accuracy`` declaring no range (:data:`_MEASURES`)."""
    profile = toyhost_profile()
    return dataclass_replace(profile, measures=MeasureRegistry(_MEASURES, families=profile.measures.families))


def _with_guardrail(margin: float | None) -> HostProfile:
    """The toy host with a destructive-call count declared a guardrail (lower is better) on ``[0, 1]``, and
    ``field_accuracy`` declaring no range (:data:`_MEASURES`)."""
    profile = toyhost_profile()
    family = next(descriptor.family for descriptor in TOYHOST_MEASURES if descriptor.name == "field_accuracy")
    destructive = MetricDescriptor(
        name="destructive_calls",
        reader_name="Destructive calls",
        data_type="numeric",
        family=family,
        transferability_class="mechanical",
        attribution_scope="end_to_end",
        description="Destructive tool calls the candidate made.",
        higher_is_better=False,
        materiality_threshold=margin,
        guardrail=True,
        value_range=(0.0, 1.0),
    )
    return dataclass_replace(
        profile, measures=MeasureRegistry((*_MEASURES, destructive), families=profile.measures.families)
    )


def _counted(bundle: AnalysisContextBundle) -> Looks | None:
    """The bundle's looks, without the tests its readings use and its sizes (held on their own below)."""
    looks = bundle.reading_scope.looks
    return None if looks is None else looks.model_copy(update={"tests": [], "launched": None, "largest_step": None})


def test_a_campaign_launched_once_with_no_plan_states_no_looks_and_is_written_as_before() -> None:
    """One look and no plan qualify no reading, so the bundle leaves its looks out, as every bundle did before looks
    were counted; with a plan stated, the one look is carried beside it."""
    bundle, _, _ = _bundle([("g1", 0, range(20))])
    assert bundle.reading_scope.looks is None
    assert "looks" not in bundle.to_dict()["reading_scope"]
    planned, _, _ = _bundle([("g1", 0, range(20))], planned=_PLAN)
    assert _counted(planned) == Looks(planned=_PLAN, taken=1)


def test_a_campaign_that_added_cases_and_read_again_reads_two_looks() -> None:
    bundle, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))])
    assert _counted(bundle) == Looks(planned=None, taken=2)


def test_more_cases_launched_alone_on_each_arm_are_one_look() -> None:
    """One extend run arm by arm: the control's new cases pair with nothing until the candidate's run them."""
    bundle, _, _ = _bundle([(None, 0, range(20)), (None, 120, range(20, 40))])
    assert _counted(bundle) == Looks(planned=None, taken=2)


def test_one_re_judge_pass_over_both_arms_is_one_look_and_a_lower_bound() -> None:
    bundle, _, _ = _bundle([("g1", 0, range(20))], rescores=1)
    assert _counted(bundle) == Looks(planned=None, taken=2, lower_bound=True)


@pytest.mark.parametrize(("claim_rescores", "claim_regrades"), [(1, 0), (0, 1)], ids=["rejudge", "regrade"])
def test_a_claim_rejudge_or_regrade_pass_after_the_first_look_is_a_look_and_a_lower_bound(
    claim_rescores: int, claim_regrades: int
) -> None:
    """A re-judge of a result's claim criteria, or their re-grade under a later definition, changes the claim
    readings its contrasts read, as a re-judge of its judged dims does: each pass after the first look is one more."""
    bundle, _, _ = _bundle([("g1", 0, range(20))], claim_rescores=claim_rescores, claim_regrades=claim_regrades)
    assert _counted(bundle) == Looks(planned=None, taken=2, lower_bound=True)


def test_judge_repeats_change_no_value_the_test_reads_and_are_no_look() -> None:
    bundle, _, _ = _bundle([("g1", 0, range(20))], repeats=2)
    assert bundle.reading_scope.looks is None, "one look, as with no repeat"


def test_an_old_run_joined_after_the_first_look_is_a_look_when_it_joins() -> None:
    """Control at 0, candidate at 20, read; then a control run scored at 12, on the cases both arms hold, joins at 300:
    one more look, though its results were scored before both arms first held one."""
    bundle, _, _ = _bundle(
        [("a", 0, range(20), "control"), ("b", 20, range(20), "candidate"), ("d", 12, range(20), "control")],
        joined={2: 300},
    )
    assert _counted(bundle) == Looks(planned=None, taken=2)


def test_a_run_removed_after_its_look_keeps_the_look_and_its_leaving_is_another() -> None:
    """The first launch's control run left at 300, recorded as it left: the look it made and its leaving both count."""
    gone = MembershipChange(run_id="gone", change="left", at=_stamp(300), first_result_at=_stamp(-60), launch="g0")
    kept, _, _ = _bundle([("g1", 0, range(20))], left=[gone])
    assert _counted(kept) == Looks(planned=None, taken=3)


def test_a_deleted_run_s_departure_is_counted_and_makes_the_count_a_lower_bound() -> None:
    gone = MembershipChange(run_id="gone", change="left", at=_stamp(300))
    bundle, _, _ = _bundle([("g1", 0, range(20))], left=[gone])
    assert _counted(bundle) == Looks(planned=None, taken=2, lower_bound=True)


def _minutes_apart(result: EvalResult) -> EvalResult:
    """The result scored a minute after the case before it, its run's first case when the run started."""
    started = 5 if result.eval_run_id.endswith(_CANDIDATE) else 0
    return result.model_copy(update={"scored_at": _stamp(started + int(result.test_case_id.removeprefix("tc-")))})


def test_arms_launched_alone_that_ran_at_the_same_time_are_one_look() -> None:
    """#1218: a candidate launched alone five minutes into its control's twenty is the other half of one comparison.
    The control's results after the first pair are no second look."""
    together, _, _ = _bundle([(None, 0, range(20))], amend_result=_minutes_apart)
    assert together.reading_scope.looks is None, "one look, as a launch of both arms in one group is"


def test_an_arm_extended_after_it_finished_is_a_look_however_long_the_other_arm_ran() -> None:
    """The control ran alone for the whole hour; the candidate ran its first cases, finished, and was launched again on
    more: two launches of one arm, so two looks, though both overlap the control."""

    def hour(result: EvalResult) -> EvalResult:
        case = int(result.test_case_id.removeprefix("tc-"))
        return result.model_copy(update={"scored_at": _stamp(case)}) if "run-0" in result.eval_run_id else result

    extended, _, _ = _bundle(
        [(None, 0, range(40), "control"), (None, 25, range(20), "candidate"), (None, 32, range(20, 32), "candidate")],
        amend_result=hour,
    )
    assert _counted(extended) == Looks(planned=None, taken=2)


def test_a_batch_launched_alone_once_the_first_had_results_is_a_look_though_the_first_still_runs() -> None:
    """The control ran for the hour and the candidate's first cases were in when more of them were launched: what the
    second launch could be chosen by was there to see, so running beside the first makes it no part of it."""

    def slowly(result: EvalResult) -> EvalResult:
        case = int(result.test_case_id.removeprefix("tc-"))
        first = case if result.eval_run_id.startswith("run-0") else case - 15
        return result.model_copy(update={"scored_at": _stamp(first + 5 * result.eval_run_id.endswith(_CANDIDATE))})

    extended, _, _ = _bundle([(None, 0, range(40)), (None, 20, range(40, 60))], amend_result=slowly)
    assert _counted(extended) == Looks(planned=None, taken=2)


# --- runs that join as they finish, leave and come back ------------------------------------------------------------------


def _joins(at: dict[str, float], change: Literal["joined", "left"] = "joined") -> list[MembershipChange]:
    """Each run joining (or leaving) the aspect at its minute."""
    return [MembershipChange(run_id=run, change=change, at=_stamp(minute)) for run, minute in at.items()]


_FOUR = ("run-0-control-model", "run-0-candidate-model", "run-1-control-model", "run-1-candidate-model")


def _ending(ends: dict[str, float]) -> Callable[[EvalResult], EvalResult]:
    """Each run's results a second apart, its last at the minute given."""

    def amend(result: EvalResult) -> EvalResult:
        back = 19 - int(result.test_case_id.removeprefix("tc-")) % 20
        at = _at(ends[result.eval_run_id]) - timedelta(seconds=back)
        return result.model_copy(update={"scored_at": at.isoformat()})

    return amend


@pytest.mark.parametrize("groups", [("g1", "g1"), ("g1", "g2"), (None, None)], ids=["group", "groups", "alone"])
def test_runs_launched_together_and_joined_one_at_a_time_as_they_finish_are_one_look(
    groups: tuple[str | None, str | None],
) -> None:
    """Four runs launched before any had a result, each joined a minute after it finished. Nothing read on the way
    chose what was collected, whether one launch group holds them, two, or none."""
    joined_late, _, _ = _bundle(
        [(groups[0], 0, range(20)), (groups[1], 0, range(20, 40))],
        amend_result=_ending(dict(zip(_FOUR, (30, 40, 50, 60)))),
        record=_joins(dict(zip(_FOUR, (31, 41, 51, 61)))),
    )
    assert joined_late.reading_scope.looks is None, "one look, as if each had joined when it was launched"


def test_a_second_batch_launched_after_the_first_had_results_is_a_second_look_however_its_runs_join() -> None:
    second, _, _ = _bundle(
        [("g1", 0, range(20)), ("g2", 45, range(20, 40))],
        amend_result=_ending(dict(zip(_FOUR, (30, 40, 70, 80)))),
        record=_joins(dict(zip(_FOUR, (31, 41, 71, 81)))),
    )
    assert _counted(second) == Looks(planned=None, taken=2)
    chosen_early, _, _ = _bundle(
        [("g1", 0, range(20)), ("g2", 35, range(20, 40))],
        amend_result=_ending(dict(zip(_FOUR, (30, 40, 70, 80)))),
        record=_joins(dict(zip(_FOUR, (31, 41, 71, 81)))),
    )
    assert _counted(chosen_early) == Looks(planned=None, taken=2), "one arm's results were there to choose by"


def test_finished_runs_left_out_of_the_first_comparison_and_joined_later_are_a_look() -> None:
    """All four finished within the hour; two were compared and the others put in afterwards. They were left out with
    their results there to see, so putting them in is a second chance to separate."""
    held_back, _, _ = _bundle(
        [("g1", 0, range(20)), ("g1", 0, range(20, 40))],
        amend_result=_ending(dict(zip(_FOUR, (30, 40, 50, 60)))),
        record=_joins(dict(zip(_FOUR, (100, 100, 200, 200)))),
    )
    assert _counted(held_back) == Looks(planned=None, taken=2)


def test_a_launch_whose_time_cannot_be_ordered_is_never_excused_as_made_with_another() -> None:
    def unordered(run: EvalRun) -> EvalRun:
        return run.model_copy(update={"created_at": _UNORDERED}) if run.id.startswith("run-1") else run

    bundle, _, _ = _bundle([("g1", 0, range(20)), ("g2", 0, range(20, 40))], amend_run=unordered)
    assert _counted(bundle) == Looks(planned=None, taken=2)


def test_runs_taken_out_and_put_back_are_the_same_evidence_and_no_look() -> None:
    """Every run removed and joined again after they finished: with none held there was nothing to read, and what came
    back had been read. One run taken out leaves a comparison nobody had read, so that is a look, its return is none,
    and a run left out with others put back is one."""
    two = [("g1", 0.0, range(20)), ("g1", 0.0, range(20, 40))]
    in_once = _joins(dict.fromkeys(_FOUR, 100))
    all_back, _, _ = _bundle(
        two, record=[*in_once, *_joins(dict.fromkeys(_FOUR, 200), "left"), *_joins(dict.fromkeys(_FOUR, 201))]
    )
    assert all_back.reading_scope.looks is None
    one_out, _, _ = _bundle(two, record=[*in_once, *_joins({_FOUR[3]: 200}, "left"), *_joins({_FOUR[3]: 201})])
    assert _counted(one_out) == Looks(planned=None, taken=2)
    in_parts, _, _ = _bundle(
        two,
        record=[
            *in_once,
            *_joins(dict.fromkeys(_FOUR, 200), "left"),
            *_joins(dict.fromkeys(_FOUR[:2], 201)),
            *_joins(dict.fromkeys(_FOUR[2:], 202)),
        ],
    )
    assert _counted(in_parts) == Looks(planned=None, taken=2), "the first two alone had not been read; all four had"


def test_a_removed_run_that_held_no_result_is_no_look() -> None:
    """It brought no evidence, so neither its joining nor its leaving changed what was read, and the count is exact.
    A departure that does not say it held none stays a look and a lower bound."""
    gone = MembershipChange(run_id="gone", change="left", at=_stamp(300), empty=True)
    bundle, _, _ = _bundle([("g1", 0, range(20))], left=[*_joins({"gone": -1}), gone])
    assert bundle.reading_scope.looks is None


def _taken_up(*, lost: bool) -> Callable[[EvalRun], EvalRun]:
    """Each run stopped (or, ``lost``, its process gone) at 60 minutes and taken up again at 100."""

    def amend(run: EvalRun) -> EvalRun:
        ended = RunLifetime(
            started_at=run.created_at,
            status="cancelled",
            ended_at=_stamp(60),
            lost=JobLoss(at=_stamp(60), cause="its process stopped") if lost else None,
        )
        again = RunLifetime(started_at=_stamp(100), status="completed", ended_at=_stamp(140))
        return run.model_copy(update={"lifetimes": [ended, again]})

    return amend


def _half_after_the_take_up(result: EvalResult) -> EvalResult:
    case = int(result.test_case_id.removeprefix("tc-"))
    return result.model_copy(update={"scored_at": _stamp(120 + case)}) if case >= 10 else result


@pytest.mark.parametrize("ordered", [True, False], ids=["dated", "at a time that cannot be ordered"])
@pytest.mark.parametrize("lost", [False, True], ids=["stopped", "its process died"])
def test_a_run_taken_up_again_is_the_launch_it_was(lost: bool, ordered: bool) -> None:
    """#1218: nothing a run feeds is called while it has trials to come, so what it had when it stopped was never
    called, and finishing it is no further look, whoever stopped it."""
    amend = _taken_up(lost=lost) if ordered else _unordered_take_up
    bundle, _, _ = _bundle([("g1", 0, range(20))], amend_run=amend, amend_result=_half_after_the_take_up)
    assert bundle.reading_scope.looks is None


@pytest.mark.parametrize(("reread", "looks"), [(["field_accuracy"], Looks(planned=None, taken=2)), ([], None)])
def test_a_re_measure_of_both_arms_is_one_look_and_one_that_read_nothing_again_is_none(
    reread: list[str], looks: Looks | None
) -> None:
    """#1218: a re-measure is stored on each run it covered, and the runs moved to the same definitions are one pass."""

    def remeasured(run: EvalRun) -> EvalRun:
        done = _stamp(300 if run.id.endswith(_CONTROL) else 310)
        entry = MeasureRemeasure(
            remeasured_at=done, completed_at=done, was=None, now={"field_accuracy": "b" * 64}, reread=reread
        )
        return run.model_copy(update={"measure_remeasures": [entry]})

    bundle, _, _ = _bundle([("g1", 0, range(20))], amend_run=remeasured)
    assert _counted(bundle) == looks


#: A stored time with no offset, which cannot be ordered against another.
_UNORDERED = "2026-11-01T09:00:00"


def _unordered_rejudge(result: EvalResult) -> EvalResult:
    moved = [rescore.model_copy(update={"rejudged_at": _UNORDERED}) for rescore in result.judge_rescores]
    return result.model_copy(update={"judge_rescores": moved})


def _unordered_score(result: EvalResult) -> EvalResult:
    return result.model_copy(update={"scored_at": _UNORDERED})


def _unordered_remeasure(run: EvalRun) -> EvalRun:
    entry = MeasureRemeasure(
        remeasured_at=_UNORDERED, was=None, now={"field_accuracy": "b" * 64}, reread=["field_accuracy"]
    )
    return run.model_copy(update={"measure_remeasures": [entry]})


def _unordered_take_up(run: EvalRun) -> EvalRun:
    taken_up = _taken_up(lost=False)(run)
    ended, again = taken_up.lifetimes
    unordered = again.model_copy(update={"started_at": _UNORDERED})
    return taken_up.model_copy(update={"lifetimes": [ended, unordered]})


@pytest.mark.parametrize(
    "stored",
    [
        {"amend_result": _unordered_score},
        {"rescores": 1, "amend_result": _unordered_rejudge},
        {"amend_run": _unordered_remeasure},
        {"left": [MembershipChange(run_id="gone", change="left", at=_UNORDERED, first_result_at=_stamp(-60))]},
        {
            "left": [
                MembershipChange(run_id="gone", change="joined", at=_UNORDERED),
                MembershipChange(run_id="gone", change="left", at=_stamp(300), first_result_at=_stamp(-60)),
            ]
        },
    ],
    ids=["scored", "rejudged", "remeasured", "left", "rejoined"],
)
def test_a_time_that_cannot_be_ordered_makes_the_count_a_lower_bound(stored: dict[str, Any]) -> None:
    """#1218: a look whose time cannot be ordered may be missing from the count, which then says so."""
    bundle, _, _ = _bundle([("g1", 0, range(20))], **stored)
    looks = bundle.reading_scope.looks
    assert looks is not None and looks.lower_bound


def test_when_a_re_judge_was_made_moves_the_looks_and_what_a_call_pays_for_them_alone() -> None:
    """#1218: ``rejudged_at`` dates a look. Two campaigns that differ in it alone differ in their looks, and in what a call
    of better or worse pays for them (owner ruling, 2026-12-24: the second look spends a sixth of the 5%, the first a
    half), and read every test, guardrail and margin alike, over one evidence and so under one fingerprint."""

    def before_the_first_look(result: EvalResult) -> EvalResult:
        moved = [rescore.model_copy(update={"rejudged_at": _stamp(-30)}) for rescore in result.judge_rescores]
        return result.model_copy(update={"judge_rescores": moved})

    after, campaign, _ = _bundle([("g1", 0, range(20))], rescores=1, **_TWO_LOOKS_AND_A_GAIN)
    before, _, _ = _bundle(
        [("g1", 0, range(20))], rescores=1, amend_result=before_the_first_look, **_TWO_LOOKS_AND_A_GAIN
    )
    assert _counted(after) == Looks(planned=None, taken=2, lower_bound=True)
    assert before.reading_scope.looks is None
    (paid,), (first,) = after.multiple_comparisons.families, before.multiple_comparisons.families
    assert [one.p_raw for one in paid.comparisons] == [one.p_raw for one in first.comparisons]
    assert [one.paired_values for one in paid.comparisons] == [one.paired_values for one in first.comparisons]
    gained, held = (next(one for one in family.comparisons if one.name == "field_accuracy") for family in (paid, first))
    assert gained.p_adjusted is not None and held.p_adjusted is not None
    assert gained.p_adjusted == pytest.approx(3 * held.p_adjusted), "a sixth of the 5% against a half"
    assert (after.guardrails, after.floor_contrasts) == (before.guardrails, before.floor_contrasts)
    assert after.fingerprint() == before.fingerprint()
    # A document is written on the figures it quotes, so the input it is bound to moves with them.
    assert report_input_digest(_built(after, campaign)) != report_input_digest(_built(before, campaign))


def test_an_aspect_whose_members_joining_was_never_recorded_states_its_looks_were_not_recorded() -> None:
    """Joined before durable 17.3 recorded membership: no count of looks, as neither bound; the evidence changes as
    what they are."""
    bundle, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], recorded=False)
    assert _counted(bundle) == Looks(planned=None, recorded=False, evidence_changes=2)
    assert bundle.reading_scope.looks is not None and bundle.reading_scope.looks.taken is None
    dumped = _counted(bundle).model_dump()  # type: ignore[union-attr]  # counted above
    assert dumped == {"planned": None, "taken": None, "recorded": False, "evidence_changes": 2}


def test_a_campaign_extended_after_the_record_counts_the_looks_recorded_since_as_a_lower_count() -> None:
    """A campaign stored before the record and extended twice after it: the looks before are not recorded, and the
    first comparison and the two recorded launches since are three looks at least."""
    bundle, _, _ = _bundle(
        [("g1", 0, range(20)), ("g2", 120, range(20, 40)), ("g3", 240, range(40, 60))], unrecorded={0}
    )
    assert _counted(bundle) == Looks(planned=None, taken=3, lower_bound=True, recorded=False, evidence_changes=3)


def test_unrecorded_launches_after_the_first_comparison_are_not_counted_as_looks_since() -> None:
    """Two launches stored before the record and one recorded join since: the unrecorded second launch is no
    recorded look, so the count since is the first comparison and the recorded launch."""
    bundle, _, _ = _bundle(
        [("g1", 0, range(20)), ("g2", 120, range(20, 40)), ("g3", 240, range(40, 60))], unrecorded={0, 1}
    )
    assert _counted(bundle) == Looks(planned=None, taken=2, lower_bound=True, recorded=False, evidence_changes=3)


def test_an_aspect_carries_the_cases_its_first_look_read_and_its_largest_step() -> None:
    bundle, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 50))])
    assert bundle.reading_scope.looks is not None
    assert (bundle.reading_scope.looks.launched, bundle.reading_scope.looks.largest_step) == (20, 30)
    assert look_sizes(
        [*_cases("a", 0, range(20), "run-a"), *_cases("b", 90, range(20), "run-b"), *_cases("a", 200, range(20), "r")],
        arms=_AB,
    ) == (20, 0), "arms launched alone are one launch; more trials of held cases add no cases"


def test_unrecorded_looks_carry_no_count_and_recorded_looks_no_evidence_changes() -> None:
    with pytest.raises(ValueError, match="unrecorded"):
        Looks(recorded=False, taken=2, evidence_changes=2)
    assert Looks(recorded=False, taken=2, lower_bound=True, evidence_changes=2).taken == 2, "a lower count since"
    with pytest.raises(ValueError, match="unrecorded"):
        Looks(recorded=False, evidence_changes=2, lower_bound=True)
    with pytest.raises(ValueError, match="recorded looks carry taken"):
        Looks(taken=2, evidence_changes=2)


def test_the_tests_an_aspect_s_readings_use_ride_with_its_looks() -> None:
    """Accuracy on the t test, a pass rate on the sign-flip where it is called better or worse and on the bounded test where
    it is read against a margin (owner ruling, 2026-12-24)."""
    rated, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], pass_rates=(0.8, 0.8))
    assert rated.reading_scope.looks is not None and rated.reading_scope.looks.tests == ["bounded", "sign_flip", "t"]
    families = rated.multiple_comparisons.families
    bases = {comparison.interval_basis for family in families for comparison in family.comparisons}
    assert "t" in bases, "the accuracy comparison reads the t test"
    assert {contrast.reading for contrast in rated.floor_contrasts} >= {"trial"}, "the pass rate reads the bounded test"


def test_the_plan_in_force_is_carried_beside_the_looks_taken() -> None:
    bundle, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], planned=_PLAN)
    assert _counted(bundle) == Looks(planned=_PLAN, taken=2)


def test_a_plan_declared_after_the_first_look_is_no_plan_and_is_disclosed() -> None:
    """Runs scored, then a campaign declared over them with a plan: the looks it would count were already taken."""
    bundle, _, _ = _bundle([("g1", 0, range(30))], planned=_PLAN, declared=60, joined={0: 90}, shift=0.03)
    assert _counted(bundle) == Looks(planned=None, taken=1, late_plan=_PLAN)
    (family,) = bundle.multiple_comparisons.families
    assert family.look_alpha == SIGNIFICANCE_ALPHA / 2, "a late plan is none: a first look spends half of the 5%"


def test_a_campaign_created_before_looks_were_counted_says_its_looks_could_not_have_been_planned() -> None:
    bundle, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], stamped=False)
    assert _counted(bundle) == Looks(planned=None, taken=2, plannable=False)
    assert _counted(bundle).model_dump() == {"planned": None, "taken": 2, "plannable": False}  # type: ignore[union-attr]
    stamped, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))])
    assert "plannable" not in stamped.to_dict()["reading_scope"]["looks"], "a stamped campaign's looks say no more"


# --- the engine records membership -------------------------------------------------------------------------------------


def test_the_engine_stamps_a_campaign_it_creates_and_records_each_run_joining_and_leaving() -> None:
    storage, _ = memory_storage()
    for run_id in ("run-1", "run-2", "run-3", "run-4"):
        storage.save_eval_run(make_eval_run(id=run_id, scope_id="scope-a", launch_group_id="g"))
    storage.save_eval_result(make_eval_result(id="r-2", eval_run_id="run-2", scope_id="scope-a", scored_at=_stamp(-30)))
    definition = {
        "name": "c",
        "subject_id": "subject-1",
        "behavior": "conversation",
        "aspects": [{"label": "conversation", "run_ids": ["run-1"]}],
        "looks_rule": None,
    }
    created = campaigns.create_campaign(
        storage, definition, scope_id="scope-a", created_by="op", profile=toyhost_profile(), exploratory=True
    )
    assert created.looks_rule == 1
    assert "looks_rule" in campaigns.CAMPAIGN_SERVER_FIELDS
    assert [(change.run_id, change.change) for change in created.aspects[0].membership] == [("run-1", "joined")]
    added = campaigns.add_runs_to_campaign(
        storage, created.id, "scope-a", ["run-2", "run-3"], profile=toyhost_profile()
    )
    removed = campaigns.remove_runs_from_campaign(storage, added.id, "scope-a", ["run-2"])
    record = removed.aspects[0].membership
    assert [(change.run_id, change.change) for change in record] == [
        ("run-1", "joined"),
        ("run-2", "joined"),
        ("run-3", "joined"),
        ("run-2", "left"),
    ]
    assert (record[-1].first_result_at, record[-1].launch) == (_stamp(-30), "g"), "the look it made is kept"
    assert record[1].at == record[2].at, "one write, one time"
    assert "empty" not in record[-1].model_dump(), "written only where a run held no result"
    emptied = campaigns.remove_runs_from_campaign(
        storage,
        campaigns.add_runs_to_campaign(storage, created.id, "scope-a", ["run-4"], profile=toyhost_profile()).id,
        "scope-a",
        ["run-4"],
    )
    assert emptied.aspects[0].membership[-1].empty, "run-4 held no result when it left"
    delete_run(storage, storage.load_eval_run("run-3", "scope-a"), "scope-a", confirm="run-3")  # type: ignore[arg-type]
    after = storage.load_campaign(created.id, "scope-a")
    assert after is not None and after.run_ids == ["run-1"]
    assert [(change.run_id, change.change) for change in after.aspects[0].membership][-1] == ("run-3", "left")


def test_a_stored_campaign_without_the_stamp_or_the_record_stores_as_it_was() -> None:
    old = make_aspect_campaign(label=_ASPECT)
    assert old.looks_rule is None
    dumped = old.model_dump(mode="json")
    assert "looks_rule" not in dumped and "membership" not in dumped["aspects"][0]


# --- what a plan changes -----------------------------------------------------------------------------------------------


def _accuracy_family(bundle: AnalysisContextBundle):  # type: ignore[no-untyped-def]  # the family's shape
    (family,) = bundle.multiple_comparisons.families
    return family


@pytest.mark.parametrize("planned", [None, 1, 3])
def test_the_family_reads_each_look_at_its_share_of_alpha_and_states_alpha(planned: int | None) -> None:
    """A plan's looks share the 5% equally; with none planned the first spends half (owner ruling, 2026-12-24)."""
    bundle, _, written = _bundle([("g1", 0, range(30))], planned=planned, shift=0.02, seed="family-0")
    family = _accuracy_family(bundle)
    look = SIGNIFICANCE_ALPHA * read_share(planned, 1)
    assert family.alpha == SIGNIFICANCE_ALPHA, "what a reader is told: the error held over every planned look"
    assert family.look_alpha == (None if planned == 1 else pytest.approx(look))
    assert family.interval_level == pytest.approx(1 - look / family.family_size)
    accuracy = next(
        comparison
        for comparison in family.comparisons
        if comparison.name == "field_accuracy" and comparison.contrast.variant_key == fixture_variant_key(_CANDIDATE)
    )
    expected = family_verdicts(
        [(written[_CONTROL], written[_CANDIDATE], True), ({"x": 0.0, "y": 0.0}, {"x": 0.0, "y": 0.0}, True)],
        value_ranges=[None, None],
        alpha=look,
    )[0]
    assert accuracy.p_raw == pytest.approx(expected.p_raw)


def test_a_p_between_alpha_over_three_and_alpha_over_two_separates_with_no_plan_and_not_under_a_plan_of_three() -> None:
    """The branch the plan exists for: one seeded contrast whose p, corrected over its family, falls between the α/3 a
    look of three may spend and the α/2 a first look with none planned may."""
    unplanned, _, _ = _bundle([("g1", 0, range(30))], shift=0.035, seed="between-5")
    planned, _, _ = _bundle([("g1", 0, range(30))], planned=3, shift=0.035, seed="between-5")

    def accuracy(bundle: AnalysisContextBundle):  # type: ignore[no-untyped-def]  # a family comparison
        return next(
            comparison for comparison in _accuracy_family(bundle).comparisons if comparison.name == "field_accuracy"
        )

    corrected = accuracy(unplanned).p_adjusted
    assert corrected is not None
    p = corrected / 2
    assert SIGNIFICANCE_ALPHA / 3 < p < SIGNIFICANCE_ALPHA / 2, f"the seed drifted off its branch: p={p}"
    assert accuracy(planned).p_adjusted == pytest.approx(3 * p)
    assert accuracy(unplanned).verdict == "improved"
    assert accuracy(planned).verdict == "not_separated"
    assert "This is look 1 of the 3 its design planned, each of which may spend an even share of that 5%." in (
        _accuracy_family(planned).disclosure
    )


def _candidate_arm() -> CampaignArm:
    return CampaignArm(
        label="candidate",
        role="candidate",
        variant_key=fixture_variant_key(_CANDIDATE),
        identity_version=IDENTITY_VERSION,
    )


def _readings(bundle: AnalysisContextBundle, campaign: EvalCampaign) -> CampaignReadings:
    return campaign_readings(campaign, {_ASPECT: bundle}, arms=[*campaign.arms, _candidate_arm()])


#: Sixty cases, the control passing nineteen in twenty and the candidate a little less: a drop held within a margin
#: at the nominal level and not at the level a plan of three looks tightens it to, at the margin between them.
_DROP = dict(seed="floor-held-0", pass_rates=(0.97, 0.93))


def _margins() -> tuple[float, float]:
    """Two margins on the pass rate's drop, read off the bundle itself: one between the largest drop its interval allows
    at the nominal level and the largest it allows at the level a plan of three looks reads ``held`` at (held with no
    plan, unclear under one); and one between the drop observed and the nominal largest (unclear either way)."""
    bundle, _, _ = _bundle([("g1", 0, range(60))], **_DROP)  # type: ignore[arg-type]
    (rate, *_) = floor_readings(bundle, fixture_variant_key(_CONTROL), fixture_variant_key(_CANDIDATE)).rates
    assert rate.samples is not None
    nominal = rate.worst_drop()
    tight = bounded_difference_interval(
        *rate.samples, paired=rate.paired, value_range=(0.0, 1.0), confidence=looks_confidence(INTERVAL_LEVEL, _PLAN)
    )
    assert nominal is not None and tight is not None
    planned = -100 * tight[0]
    observed = 100 * (rate.control_passed / rate.control_n - rate.candidate_passed / rate.candidate_n)
    assert 0 < observed < nominal < planned < 30, (observed, nominal, planned)
    return round((nominal + planned) / 2, 3), round((observed + nominal) / 2, 3)


def _between_margin() -> float:
    """The margin held with no plan and unclear under a plan of three looks (:func:`_margins`)."""
    return _margins()[0]


@pytest.mark.parametrize("planned", [1, None, _PLAN])
def test_a_rate_floor_and_a_row_within_the_margin_read_held_with_one_look_planned_and_unclear_under_more(
    planned: int | None,
) -> None:
    """Through the bundle: the plan reaches the floor's held and the row's within_margin. With none a floor is read at 95%
    at every look, and the margin pays for this one as a call does."""
    margin = _between_margin()
    bundle, campaign, _ = _bundle(
        [("g1", 0, range(60))],
        planned=planned,
        margin=margin,
        floors=[RateDrop(max_points=margin)],
        **_DROP,  # type: ignore[arg-type]
    )
    readings = _readings(bundle, campaign)
    (row,) = readings.readings
    statuses = {status.status for status in readings.floors}
    if planned == 1:
        assert statuses == {"held"} and row.reading == "within_margin" and row.within_level == INTERVAL_LEVEL
        return
    if planned is None:
        assert statuses == {"held"} and row.reading == "unclear" and row.within_level == pytest.approx(0.975)
        return
    assert statuses == {"unclear"} and row.reading == "unclear"
    assert readings.alpha == SIGNIFICANCE_ALPHA
    assert row.within_interval is not None and -row.within_interval[0] > margin, "the interval held is read on"


def test_the_cases_an_unclear_row_projects_are_sized_at_the_level_its_held_is_read_at() -> None:
    """At one margin every row is unclear; under a plan of three looks the row's held is read on a wider interval, so
    the cases that would lift it are more. With none, the next look may spend less than a third: they are more again."""
    low = _margins()[1]

    def projected(planned: int | None) -> int:
        bundle, campaign, _ = _bundle(
            [("g1", 0, range(60))],
            planned=planned,
            margin=low,
            floors=[RateDrop(max_points=low)],
            **_DROP,  # type: ignore[arg-type]
        )
        (row,) = _readings(bundle, campaign).readings
        assert row.reading == "unclear" and row.projection is not None
        assert row.projection.if_none.cases is not None
        return row.projection.if_none.cases

    assert projected(None) > projected(_PLAN) > projected(1), "sized at the tighter level"


#: Forty cases, the candidate cheaper by a little against noisy costs: cheaper shown at the nominal level, not at the
#: level a plan of three looks reads held at.
_COST = dict(seed="cost-held-0", costs=(0.0100, 0.0095), cost_noise=0.0012)


@pytest.mark.parametrize("planned", [None, _PLAN])
def test_a_cost_floor_reads_held_with_no_plan_and_unclear_under_one(planned: int | None) -> None:
    bundle, campaign, _ = _bundle([("g1", 0, range(40))], planned=planned, floors=[CostLower()], **_COST)  # type: ignore[arg-type]
    readings = floor_readings(bundle, fixture_variant_key(_CONTROL), fixture_variant_key(_CANDIDATE))
    assert readings.cost_interval is not None and readings.cost_interval[1] < 0, "the seed drifted off its branch"
    (status,) = _readings(bundle, campaign).floors
    if planned is None:
        assert readings.cost_held_interval is None and status.status == "held"
    else:
        assert readings.cost_held_interval is not None and readings.cost_held_interval[1] >= 0
        assert status.status == "unclear"


def test_the_cases_an_unclear_cost_floor_projects_show_it_held_at_the_level_its_plan_holds_it_at() -> None:
    """Under a plan of three looks a cost floor is held on a tighter interval, so its projected cases are read off that
    one: about four simulated reruns in five of that many hold it there. The nominal interval's count is a quarter
    smaller, and two in three do."""
    bundle, _, _ = _bundle([("g1", 0, range(40))], planned=_PLAN, floors=[CostLower()], **_COST)  # type: ignore[arg-type]
    readings = floor_readings(bundle, fixture_variant_key(_CONTROL), fixture_variant_key(_CANDIDATE))
    floor = read_floor(Floor(aspect="g1", clause=CostLower()), readings, control=_CONTROL, candidate=_CANDIDATE)
    projection = floor_projection(floor)
    assert floor.outcome == "unclear" and projection is not None and readings.cost_interval is not None
    low, high = readings.cost_interval
    observed, half_width = (low + high) / 2, (high - low) / 2
    spread = half_width * 40**0.5 / t_critical_two_sided(INTERVAL_LEVEL, 39)

    def held(cases: int) -> float:
        draws, shown = SeededDraws(20270104), 0
        for _ in range(1000):
            cheaper = [draws.gauss(observed, spread) for _ in range(cases)]
            tight = looks_confidence(INTERVAL_LEVEL, _PLAN)
            interval = difference_interval([0.0] * cases, cheaper, paired=True, confidence=tight)
            assert interval is not None
            shown += interval[1] < 0
        return shown / 1000

    nominal = project_sample(half_width=half_width, cases=40, margin=0.0, observed=observed)
    assert 40 < nominal.if_observed.cases < projection.if_observed.cases
    assert 0.76 <= held(projection.if_observed.cases) <= 0.88
    assert held(nominal.if_observed.cases) <= 0.72


def test_a_guardrail_held_with_no_plan_is_undecided_under_one_whose_tighter_interval_reaches_its_margin() -> None:
    """A guardrail's held is a claim of safety made at every look: under a plan it is read on the tighter interval."""

    def check(planned: int | None, margin: float | None):  # type: ignore[no-untyped-def]  # a guardrail check
        bundle, _, _ = _bundle([("g1", 0, range(60))], planned=planned, seed="guard-0", guardrail_margin=margin)
        (found,) = [one for one in bundle.guardrails.checks if one.name == "destructive_calls"]
        return found

    probe = check(None, 0.5)
    assert probe.decision == "held" and probe.interval is not None
    _, _, written = _bundle([("g1", 0, range(60))], seed="guard-0", guardrail_margin=0.5)
    control = [written[f"{_CONTROL}:destructive"][case] for case in sorted(written[f"{_CONTROL}:destructive"])]
    candidate = [written[f"{_CANDIDATE}:destructive"][case] for case in sorted(written[f"{_CANDIDATE}:destructive"])]
    tight = bounded_difference_interval(
        control, candidate, paired=True, value_range=(0.0, 1.0), confidence=looks_confidence(INTERVAL_LEVEL, _PLAN)
    )
    assert tight is not None and probe.interval[1] < tight[1], (probe.interval, tight)
    margin = (probe.interval[1] + tight[1]) / 2
    assert check(None, margin).decision == "held"
    planned = check(_PLAN, margin)
    assert planned.decision == "undecided" and planned.interval == pytest.approx(tight)


def test_a_late_plan_moves_no_floor() -> None:
    margin = _between_margin()
    bundle, campaign, _ = _bundle(
        [("g1", 0, range(60))],
        planned=_PLAN,
        declared=600,
        joined={0: 700},
        margin=margin,
        floors=[RateDrop(max_points=margin)],
        **_DROP,  # type: ignore[arg-type]
    )
    assert bundle.reading_scope.looks is not None and bundle.reading_scope.looks.late_plan == _PLAN
    assert {status.status for status in _readings(bundle, campaign).floors} == {"held"}


def test_a_first_look_s_call_spends_an_equal_share_of_alpha_under_a_plan_and_half_with_none() -> None:
    """Owner ruling, 2026-12-24: every look a call may be made at is paid for, planned or not. A row's figure is its
    luck over the share its look spends, so it is held to the one 5% whatever the plan."""
    for planned, share in ((None, 1 / 2), (4, 1 / 4)):
        bundle, campaign, _ = _bundle([("g1", 0, range(20))], planned=planned, pass_rates=(0.1, 1.0))
        readings = _readings(bundle, campaign)
        (row,) = readings.readings
        # The pass rate and the two accuracies the design declares: it is called, and they are not.
        assert readings.alpha == SIGNIFICANCE_ALPHA and readings.family_size == 3
        assert row.p is not None and row.p_holm == pytest.approx(3 * row.p / share)
        assert row.reading == "better" and row.confidence == pytest.approx(1 - SIGNIFICANCE_ALPHA * share / 2)


# --- what a reader is told, and what moves no digest -------------------------------------------------------------------


def _built(bundle: AnalysisContextBundle, campaign: EvalCampaign):  # type: ignore[no-untyped-def]  # a report input
    arms = [*campaign.arms, _candidate_arm()]
    readings = campaign_readings(campaign, {_ASPECT: bundle}, arms=arms)
    return report_input(build_campaign_bundle(campaign, [bundle], arms=arms, readings=readings))


def _looks_caveats(built: ReportInput) -> list[CaveatEntry]:  # the input's caveats on looks
    return [entry for entry in caveat_list(built) if entry.kind == "looks"]


#: Two launches and a candidate clearly ahead on accuracy: the aspect claims a gain.
_TWO_LOOKS_AND_A_GAIN: dict[str, Any] = dict(shift=0.08, seed="gain-0")


def _quoted(test: SeparationTest, planned: int | None, taken: int, *, launched: int | None = None) -> FalseSeparation:
    """What the caveat quotes for ``test``: the named row's figure and setting, read straight off the table."""
    measured = looks_false_separation(test, planned, taken, launched=launched)
    return FalseSeparation(
        test=test,
        rate=measured.rate,
        upper=measured.upper,
        row=measured.row,
        looks=measured.looks,
        setting=measured.setting,
        launched=list(measured.launched),
        largest_step=measured.largest_step,
        unquoted=measured.unquoted,
    )


def test_a_reader_of_a_campaign_that_took_an_undeclared_second_look_is_told_two_looks_none_planned_and_one_caveat() -> (
    None
):
    """A gain called at a second look nobody planned paid for it (owner ruling, 2026-12-24), so the caveat names no claim
    the look loosened: it says how strictly the look was judged, with the method."""
    built = _built(*_bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], **_TWO_LOOKS_AND_A_GAIN)[:2])
    (aspect,) = built.aspects
    assert aspect.looks is not None
    assert aspect.looks.model_copy(update={"tests": [], "launched": None, "largest_step": None}) == Looks(
        planned=None, taken=2
    )
    (looks,) = _looks_caveats(built)
    assert (looks.id, looks.cls, looks.reach) == (f"looks:{_ASPECT}", "D", "method")
    assert any(one.verdict == "improved" for one in built.contrasts), "the control: a gain is called at that look"
    assert looks.looks == aspect.looks
    assert looks.call_alpha == pytest.approx(SIGNIFICANCE_ALPHA / 6)
    assert looks.false_separation == []


def test_a_floor_pays_for_no_look_so_a_second_one_nobody_planned_names_it_with_its_rate_and_never_the_margin() -> None:
    launches = [("g1", 0, range(20)), ("g2", 120, range(20, 40))]
    paid = _built(*_bundle(launches, pass_rates=(0.9, 0.95), margin=60.0)[:2])
    (row,) = [reading for reading in paid.aspects[0].readings]
    assert row.within_margin, "the control: the aspect shows the candidate no worse than its margin"
    (looks,) = _looks_caveats(paid)
    assert (looks.reach, looks.false_separation) == ("method", []), "that claim paid for its look, as a call does"
    built = _built(*_bundle(launches, pass_rates=(0.9, 0.95), margin=60.0, floors=[RateDrop(max_points=60.0)])[:2])
    (looks,) = _looks_caveats(built)
    assert [floor.status for floor in built.floors] == ["held"]
    assert (looks.reach, looks.readings) == ("report", [f"{_ASPECT}/passed"])
    # A pass rate is read against a margin by the bounded test, never by the sign-flip that calls it better or worse.
    assert {quote.test for quote in looks.false_separation} == {"bounded", "t"}
    assert _quoted("bounded", None, 2) in looks.false_separation


def _restated(built: ReportInput, **looks: object) -> ReportInput:
    """``built`` with its aspect's looks set as ``looks`` says, what its calls then promise restated as a build would (a
    plan read past is no reason, since it calls nothing), and its caveat list raised again on read."""
    restated = Looks(**looks)  # type: ignore[arg-type]
    unshown = plan_unshown(restated)
    kept = unshown is None or unshown.why == "past"
    decided = built.meta.called_at_most is not None or built.meta.called_unknown is not None
    promised = {
        "called_at_most": SIGNIFICANCE_ALPHA if kept else None,
        "called_unknown": None if kept or unshown is None else unshown.why,
    }
    return built.model_copy(
        update={
            "meta": built.meta.model_copy(update=promised if decided else {}),
            "aspects": [aspect.model_copy(update={"looks": restated}) for aspect in built.aspects],
            "caveat_list": None,
        }
    )


@pytest.fixture(scope="module")
def gained() -> ReportInput:
    """A campaign whose aspect claims a gain, read once."""
    return _built(*_bundle([("g1", 0, range(20))], **_TWO_LOOKS_AND_A_GAIN)[:2])  # type: ignore[no-any-return]


@pytest.fixture(scope="module")
def kept() -> ReportInput:
    """A campaign whose aspect holds the candidate to a floor it keeps, and claims no gain."""
    held = _bundle([("g1", 0, range(40))], pass_rates=(0.9, 0.95), floors=[RateDrop(max_points=60.0)])
    return _built(*held[:2])  # type: ignore[no-any-return]


#: Each situation a caveat on looks quotes for, and the row it quotes (None: not measured for it, no rate stated).
_SITUATIONS: list[tuple[SeparationTest, int | None, int, str | None]] = [
    # A t-test aspect extended without a plan: the planner-sized t row, which errs more than fixed batches do.
    ("t", None, 2, "t, planner-sized, no plan"),
    ("t", None, 3, "t, planner-sized, no plan"),
    ("t", None, 4, "t, planner-sized, no plan"),
    # A pass-rate aspect: the bounded test's rows, never the t test's.
    ("bounded", None, 2, "bounded, planner-sized, no plan"),
    ("bounded", None, 4, "bounded, planner-sized, no plan"),
    # Past a plan.
    ("t", 2, 3, "t, planner-sized, plan of 2"),
    ("bounded", 3, 4, "bounded, planner-sized, plan of 3"),
    # Within a plan a t-test aspect's planner-sized extends are not shown to hold alpha: the caveat is raised.
    ("t", 2, 2, "t, planner-sized, plan of 2"),
    # Past the last count measured, or under a plan no row measured: not measured, nothing quoted as a bound.
    ("t", None, 5, None),
    ("bounded", None, 5, None),
    ("t", 4, 5, None),
]


@pytest.mark.parametrize(("test", "planned", "taken", "row"), _SITUATIONS)
def test_the_caveat_quotes_the_row_measured_for_its_situation(
    kept: ReportInput, test: SeparationTest, planned: int | None, taken: int, row: str | None
) -> None:
    """A floor read held, which a plan alone pays for: each look past it is read at the level."""
    (looks,) = _looks_caveats(_restated(kept, planned=planned, taken=taken, tests=[test]))
    (quote,) = looks.false_separation
    assert (quote.test, quote.row, quote.looks) == (test, row, taken)
    if row is None:
        assert (quote.rate, quote.upper, quote.unquoted) == (None, None, "not_measured"), "not measured: no rate"
        return
    measured = FALSE_SEPARATION[row]
    assert (measured.test, measured.planned) == (test, planned)
    assert quote.rate == measured.rates[taken - 1], "the named row's own figure"
    assert quote.setting == measured.setting, "the reference setting rides with it"
    assert quote.launched and quote.largest_step is not None
    assert quote.upper == pytest.approx(measured_upper_bound(measured.rates[taken - 1], measured.replicates))
    others = [
        other.rates[taken - 1]
        for other in FALSE_SEPARATION.values()
        if (other.test, other.planned) == (test, planned) and len(other.rates) >= taken
    ]
    assert quote.rate == max(others), "the procedure that errs more: how the looks were added is not stored"


@pytest.mark.parametrize(
    ("planned", "taken", "row"),
    [
        # A plan's t test looked at after a planner-sized extend is measured past the level.
        (2, 2, "t, planner-sized, plan of 2"),
        (2, 3, "t, planner-sized, plan of 2"),
        # Each look with none planned pays for itself, measured to four of them.
        (None, 5, None),
    ],
)
def test_a_call_is_named_only_where_its_level_is_not_shown_over_the_looks(
    gained: ReportInput, planned: int | None, taken: int, row: str | None
) -> None:
    (looks,) = _looks_caveats(_restated(gained, planned=planned, taken=taken, tests=["t"]))
    assert f"{_ASPECT}/field_accuracy" in looks.readings
    assert [quote.row for quote in looks.false_separation] == [row]
    (paid,) = _looks_caveats(_restated(gained, planned=None, taken=4, tests=["t"]))
    assert f"{_ASPECT}/field_accuracy" not in paid.readings and not paid.false_separation


def test_a_guardrail_held_on_a_count_is_loosened_by_no_look(kept: ReportInput) -> None:
    """One that must never get worse makes no test: its bound is right at every look (``unseen_share``)."""
    held = {"aspect": _ASPECT, "arm": "v2", "decision": "held"}
    guarded = [{**held, "name": "tested"}, {**held, "name": "counted", "count": {"cases": 60, "worse": 0}}]
    read = kept.model_copy(update={"guardrails": guarded})
    (looks,) = _looks_caveats(_restated(read, planned=None, taken=3, tests=["bounded"]))
    assert f"{_ASPECT}/tested" in looks.readings and f"{_ASPECT}/counted" not in looks.readings


def test_an_aspect_read_by_both_tests_quotes_each_its_own_row(kept: ReportInput) -> None:
    (looks,) = _looks_caveats(_restated(kept, planned=None, taken=3, tests=["bounded", "t"]))
    assert looks.false_separation == [_quoted("bounded", None, 3), _quoted("t", None, 3)]
    assert looks.false_separation[0].rate != looks.false_separation[1].rate


def test_a_t_test_aspect_extended_by_the_planner_is_quoted_more_than_fixed_batches_err() -> None:
    """The Critic's case: a score contrast extended twice. The fixed-batch t figure understates the planner-sized one."""
    quoted = looks_false_separation("t", None, 3)
    assert quoted.row == "t, planner-sized, no plan"
    assert quoted.rate is not None and quoted.rate > FALSE_SEPARATION["t, fixed batches, no plan"].rates[2]


def test_looks_within_a_plan_raise_nothing_only_where_keeping_it_is_shown(gained: ReportInput) -> None:
    """A pass-rate aspect within its plan: the planner-sized rows' upper bounds clear alpha, so nothing is raised. A
    t-test aspect within the same plan: they do not, so the caveat is raised and quotes the measured rate."""
    assert plan_kept("bounded", 2, 2) and plan_kept("bounded", 3, 3)
    assert not _looks_caveats(_restated(gained, planned=2, taken=2, tests=["bounded"]))
    assert not plan_kept("t", 2, 2)
    (looks,) = _looks_caveats(_restated(gained, planned=2, taken=2, tests=["bounded", "t"]))
    assert looks.false_separation == [_quoted("bounded", 2, 2), _quoted("t", 2, 2)]
    t_row = FALSE_SEPARATION["t, planner-sized, plan of 2"]
    assert measured_upper_bound(t_row.rates[1], t_row.replicates) > SIGNIFICANCE_ALPHA


def test_plan_kept_reads_the_planner_sized_row_s_upper_bound() -> None:
    """Shown only where the planner-sized row's upper bound is at most alpha at that count; one look is the plan's
    first, read at alpha over L; a plan or count no planner-sized row measured is not shown."""
    for name, row in FALSE_SEPARATION.items():
        if row.procedure != "planner_extends" or row.planned is None:
            continue
        for taken in range(2, row.planned + 1):
            shown = measured_upper_bound(row.rates[taken - 1], row.replicates) <= SIGNIFICANCE_ALPHA
            assert plan_kept(row.test, row.planned, taken) is shown, (name, taken)
    assert plan_kept("t", 5, 1)
    assert not plan_kept("t", 5, 2) and not plan_kept("bounded", 5, 2)


# --- what a page prints of a plan's level (#1220) -----------------------------------------------------------------------


def _page_lines(bundle: AnalysisContextBundle) -> tuple[str, list[str], list[dict[str, str]]]:
    """An aspect page's stricter test's table's interval head, every line under it, and each row's reading and interval."""
    report = build_code_only_report(bundle, assembled_at=_stamp(0))
    (table,) = [
        block for block in report.blocks if isinstance(block, TableBlock) and block.name == "comparison_statistics"
    ]
    head = next(column.header for column in table.columns if column.key == "interval")
    rows = [{key: str(row[key].value) for key in ("reading", "interval")} for row in table.rows]
    return head, [block.text for block in report.blocks if isinstance(block, DisclosureBlock)], rows


#: The head over a family's likely ranges, and the line that states the level each is read at.
_ADJUSTED = "Likely range (adjusted for {size} comparisons)"
_READ_AT = (
    "The {size} comparisons the campaign is decided on are adjusted together, so each likely range of theirs is read at "
    "{level}."
)


def _levels(lines: list[str]) -> list[str]:
    return [line for line in lines if "likely range" in line and " is read " in line]


def _conditions(lines: list[str]) -> list[str]:
    return [line for line in lines if "looks the design plans" in line]


def _with_looks(bundle: AnalysisContextBundle, **looks: object) -> AnalysisContextBundle:
    """``bundle`` with its aspect's looks restated as ``looks`` says."""
    held = bundle.reading_scope.looks
    assert held is not None
    scope = bundle.reading_scope.model_copy(update={"looks": held.model_copy(update=looks)})
    return bundle.model_copy(update={"reading_scope": scope})


#: Two looks within a plan of two, field accuracy read by the t test and the pass rates by the bounded one.
_GAIN_TWICE = dict(shift=0.08, seed="gain-0", pass_rates=(0.6, 0.8))


def test_a_page_prints_a_plan_s_level_only_where_keeping_it_is_shown_and_otherwise_states_its_condition() -> None:
    """Within a plan of two looks, field accuracy is read by the t test, whose planner-sized extends are not shown to
    hold the plan's level (``plan_kept``); the pass rates, on the sign-flip, are. Read once, the plan is kept on
    every test, and the method states the level each likely range is read at. Read twice, no line states it: one states the
    joint level with its condition, which says the family's level is not shown and names the t-test reading behind that. The
    head says how many comparisons a range is adjusted for either way, and no level (owner ruling, 2026-12-25)."""
    once, _, _ = _bundle([("g1", 0, range(40))], planned=2, **_GAIN_TWICE)  # type: ignore[arg-type]
    twice, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], planned=2, **_GAIN_TWICE)  # type: ignore[arg-type]
    for bundle, taken in ((once, 1), (twice, 2)):
        looks = bundle.reading_scope.looks
        assert looks is not None and (looks.planned, looks.taken, looks.tests) == (
            2,
            taken,
            ["bounded", "sign_flip", "t"],
        )
    assert plan_kept("t", 2, 1) and plan_kept("sign_flip", 2, 2) and not plan_kept("t", 2, 2)

    (family,) = once.multiple_comparisons.families
    head, lines, _ = _page_lines(once)
    assert head == _ADJUSTED.format(size=family.family_size)
    # Each range's own: the 95% the calls are held to together is no range's (owner ruling, 2026-12-24).
    assert _levels(lines) == [_READ_AT.format(size=family.family_size, level="98.8%")], "kept: the level is stated"
    assert not _conditions(lines)

    (family,) = twice.multiple_comparisons.families
    bases = {comparison.name: comparison.interval_basis for comparison in family.comparisons}
    # An eval of one check: its pass rate is that check case for case, and the family holds it once, as the check.
    assert bases["field_accuracy"] == "t" and bases["goal_state:ok"] == "sign_flip" and "passed" not in bases
    head, lines, rows = _page_lines(twice)
    assert head == _ADJUSTED.format(size=family.family_size) and not _levels(lines), "not kept: no line states a level"
    assert not [row for row in rows if "%" in row["interval"]], "nor does any cell"
    assert _conditions(lines) == [
        f"95% (adjusted for {family.family_size} comparisons) is the level the calls of better and worse are held to together "
        "over the 2 looks the design plans; it holds where each look's cases were fixed before its results, and is "
        "not shown where a look's cases were sized from an earlier reading, which is not shown to keep it for Field "
        "accuracy."
    ]


def test_looks_past_a_plan_or_short_counted_say_what_the_count_is_and_name_every_reading_of_the_family() -> None:
    """Past the plan, the sentence states the count as what it is, the most looks any contrast behind the readings
    had, and that the family's level is not shown; a count that may be short says more looks may have been taken. Both
    name every reading of the family, whatever its test."""
    twice, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], planned=2, **_GAIN_TWICE)  # type: ignore[arg-type]
    (family,) = twice.multiple_comparisons.families
    level = f"95% (adjusted for {family.family_size} comparisons) is the level the calls of better and worse are held to together"
    head, lines, _ = _page_lines(_with_looks(twice, taken=3))
    assert head == _ADJUSTED.format(size=family.family_size) and not _levels(lines)
    assert _conditions(lines) == [
        f"{level} over the 2 looks the design plans; the most looks any contrast behind Field accuracy and Ok check "
        "had is 3, past the plan, so it is not shown."
    ]
    head, lines, _ = _page_lines(_with_looks(twice, lower_bound=True))
    assert head == _ADJUSTED.format(size=family.family_size) and not _levels(lines)
    assert _conditions(lines) == [
        f"{level} over the 2 looks the design plans; not every look behind Field accuracy and Ok check was counted, so "
        "more than planned may have been taken, and it is not shown."
    ]


def test_a_page_of_families_kept_and_not_states_the_kept_family_s_level_and_a_condition_for_the_other() -> None:
    """Two families on one aspect under a plan of two looks taken: the t test's (a family of one) is not shown to keep
    the plan, the sign-flip's is. The method states the level the kept family's ranges are read at and nothing of the
    other's, whose one condition line states the plan's level, a family of one's 95%, never its interval's 97.5% at each
    look. No head or cell says any."""
    twice, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], planned=2, **_GAIN_TWICE)  # type: ignore[arg-type]
    (family,) = twice.multiple_comparisons.families
    look_alpha = family.look_alpha
    assert look_alpha is not None
    halves = [
        [comparison for comparison in family.comparisons if comparison.interval_basis != "t"],
        [comparison for comparison in family.comparisons if comparison.interval_basis == "t"],
    ]
    families = [
        family.model_copy(
            update={"comparisons": half, "family_size": len(half), "interval_level": 1 - look_alpha / len(half)}
        )
        for half in halves
    ]
    comparisons = twice.multiple_comparisons.model_copy(update={"families": families})
    head, lines, rows = _page_lines(twice.model_copy(update={"multiple_comparisons": comparisons}))
    assert "%" not in head and not [row for row in rows if "%" in row["interval"]]
    assert _levels(lines) == [_READ_AT.format(size=2, level="98.8%")]
    assert _conditions(lines) == [
        "95% is the level the calls of better and worse are held to together over the 2 looks the design plans; it holds where "
        "each look's cases were fixed before its results, and is not shown where a look's cases were sized from an "
        "earlier reading, which is not shown to keep it for Field accuracy."
    ]


def test_a_written_page_prints_no_level_where_its_plan_is_not_shown_kept() -> None:
    """The written page's heads and level cells (``interval_level``) print the level each interval is read at, and
    ``{weakest.interval}`` the joint level a margin holds at, where the plan is shown kept, and no level where it is not:
    neither holds any better over looks it did not pay for."""
    # Two checks, so the pass rate, which a margin's worst case is read on, is in the family and no one check's.
    bundle, campaign, _ = _bundle(
        [("g1", 0, range(20)), ("g2", 120, range(20, 40))],
        planned=2,
        margin=0.05,
        second_check=True,
        **_GAIN_TWICE,  # type: ignore[arg-type]
    )
    unkept = _built(bundle, campaign)
    kept = _restated(unkept, planned=2, taken=2, tests=["bounded"])
    (written,) = unkept.contrast_families
    level = written.level
    assert written.aspect is not None and level is not None

    assert interval_level(level, written, looks_of(kept, written.aspect)) == (
        f"{level_text(level)} (adjusted for {written.family_size} comparisons)"
    )
    assert joint_level(written, looks_of(kept, written.aspect)) == (0.95, written.family_size)
    assert interval_level(level, written, looks_of(unkept, written.aspect)) == UNSHOWN_PLAN_LEVEL
    assert not any(character.isdigit() for character in UNSHOWN_PLAN_LEVEL)
    assert joint_level(written, looks_of(unkept, written.aspect)) is None

    def weakest(held: ReportInput) -> str:
        return format_figure(resolve("weakest.interval", held), forms=PageForms.of(held))

    assert weakest(kept) == f"the 95% interval, adjusted for {written.family_size} comparisons"
    # A margin is read by the bounded test, whose plan is shown kept whatever the calls' own test is; past the plan
    # nothing is.
    assert weakest(unkept) == weakest(kept)
    assert weakest(_restated(unkept, planned=2, taken=3, tests=["bounded", "t"])) == (
        "the multiplicity-corrected interval"
    )


#: The candidate arm's id on a written page built from :func:`_bundle` (:func:`_candidate_arm`).
_CANDIDATE_ARM = "candidate"


def _written_level(held: ReportInput) -> dict[str, str]:
    """A written page's level cell for its one contrast (the full results' contrast table), and the head of a chart
    comparing the two arms on that contrast's measure (``compare``, drawn on the contrast's own interval), each as the
    page prints it."""
    forms = PageForms.of(held)
    look = block_look(held, fact_arms(held))
    (table,) = [table for table in every_table(held, look, forms=forms) if table.name == "contrasts"]
    (row,) = table.rows
    query = ChartQuery.model_validate(
        {
            "source": "compare",
            "aspect": "",
            "measures": ["field_accuracy"],
            "arms": [_CANDIDATE_ARM, "control"],
            "strata": [],
            "limit": 0,
            "transform": "none",
            "small_multiples_by": "none",
        }
    )
    planned = PlannedChart.model_validate(
        {"kind": "dot_interval", "title": "", "query": query, "reference": [], "emphasis": ""}
    )
    spec, faults = complete_chart(planned, held, "chart", forms=forms)
    assert not faults
    chart = resolve_chart(spec, look, title="", forms=forms).chart
    return {"level cell": str(row["level"].value), "chart head": drawn_head(cast("ChartBlock", chart).data)}


@pytest.mark.parametrize("where", ["level cell", "chart head"])
def test_a_written_page_prints_no_level_for_a_family_of_one_where_its_plan_is_not_shown_kept(where: str) -> None:
    """A family of one states no joint level (``joint_guarantee``); under a plan of two looks its stated level, 97.5%,
    is the one each look reads at. Read twice on the t test, the plan is not shown kept, so the written page's level
    cell prints no level, as the aspect page's method states none for the same family; kept, it prints its level. The
    plan's decision comes first for a family of any size. A chart's head names its range and no level either way (owner
    ruling, 2026-12-25)."""
    bundle, campaign, _ = _bundle(
        [("g1", 0, range(20)), ("g2", 120, range(20, 40))],
        planned=2,
        stripped=False,
        **_TWO_LOOKS_AND_A_GAIN,
    )
    (family,) = bundle.multiple_comparisons.families
    assert (family.family_size, family.interval_level) == (1, 0.975)
    head, lines, _ = _page_lines(bundle)
    assert head == "Likely range" and not _levels(lines), "the aspect page prints no level for this family"
    unkept = _built(bundle, campaign)
    (written,) = unkept.contrast_families
    assert (written.family_size, written.level) == (1, "97.5%")
    assert plan_unshown(looks_of(unkept, written.aspect)) is not None

    kept = _restated(unkept, planned=2, taken=2, tests=["bounded"])
    said = ("Likely range", "Likely range") if where == "chart head" else (UNSHOWN_PLAN_LEVEL, "97.5%")
    assert (_written_level(unkept)[where], _written_level(kept)[where]) == said


def test_the_one_decision_of_a_plan_s_keeping_reads_past_short_unrecorded_and_sized_looks() -> None:
    """``caveats.unkept_plan`` decides for the caveat on looks and every page alike, planned or not (#1245). With none
    planned each look pays for itself (owner ruling, 2026-12-24), so the level is shown as far as it was measured. A page
    (``plan_unshown``) parts from it only where looks were never recorded and none were planned: how the evidence was
    stored is no sign it was read twice, so the level stands and the caveat says, at method reach, what is not known."""
    assert unkept_plan(Looks(planned=2, taken=2, tests=["bounded"])) is None
    assert unkept_plan(Looks(planned=2, taken=3, tests=["bounded"])) == UnkeptPlan(2, 3, "past", ("bounded",))
    assert unkept_plan(Looks(planned=2, taken=2, lower_bound=True, tests=["bounded"])) == UnkeptPlan(
        2, 2, "uncounted", ("bounded",)
    )
    assert unkept_plan(Looks(planned=2, taken=2, tests=["bounded", "t"])) == UnkeptPlan(2, 2, "sized", ("t",))
    assert unkept_plan(Looks(planned=2, recorded=False, evidence_changes=3)) == UnkeptPlan(2, None, "uncounted", ())
    assert unkept_plan(Looks(planned=None, taken=2, tests=["t"])) is None
    assert unkept_plan(Looks(planned=None, taken=5, tests=["t"])) == UnkeptPlan(None, 5, "sized", ("t",))
    assert plan_unshown(Looks(planned=None, taken=5, tests=["t"])) == UnkeptPlan(None, 5, "sized", ("t",))
    assert plan_unshown(Looks(planned=None, taken=2, lower_bound=True, tests=["t"])) == UnkeptPlan(
        None, 2, "uncounted", ("t",)
    )
    assert plan_unshown(Looks(planned=1, taken=2, tests=["t"])) == UnkeptPlan(1, 2, "past", ("t",))
    assert plan_unshown(Looks(planned=None, taken=1, lower_bound=True, tests=["t"])) is None, "read once"
    assert plan_unshown(Looks(planned=None, recorded=False, evidence_changes=3, tests=["t"])) is None
    assert plan_unshown(Looks(planned=2, recorded=False, evidence_changes=3)) == UnkeptPlan(2, None, "uncounted", ())
    assert plan_unshown(Looks(planned=2, taken=3, tests=["t"])) == UnkeptPlan(2, 3, "past", ("t",))


def test_a_family_read_again_with_no_plan_states_its_level_while_the_looks_it_paid_for_are_all_there_were() -> None:
    """#1245, by the owner's ruling of 2026-12-24: read twice with no plan, a family's second look spends its part of the
    5%, so the method states its level. Where more looks may have been taken than were counted, no line states it, and one
    sentence says why. No head or cell prints a level (owner ruling, 2026-12-25)."""
    once, _, _ = _bundle([("g1", 0, range(40))], **_GAIN_TWICE)  # type: ignore[arg-type]
    twice, _, _ = _bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], **_GAIN_TWICE)  # type: ignore[arg-type]
    (family,) = twice.multiple_comparisons.families
    assert family.look_alpha == pytest.approx(SIGNIFICANCE_ALPHA / 6) and family.family_size > 1

    head, lines, _ = _page_lines(once)
    assert once.reading_scope.looks is None
    # Each at its own level: half of the 5% over the rows Holm leaves standing, then a sixth of it.
    assert head == _ADJUSTED.format(size=family.family_size)
    assert _levels(lines) == [_READ_AT.format(size=family.family_size, level="98.8%")]
    assert any(
        "so this one, look 1, may spend half of that 5% and leaves the rest to later ones" in one for one in lines
    )

    head, lines, _ = _page_lines(twice)
    assert head == _ADJUSTED.format(size=family.family_size)
    assert _levels(lines) == [_READ_AT.format(size=family.family_size, level="99.58%")]
    assert any("this one, look 2, may spend one part in 6 of that 5% and leaves the rest" in one for one in lines)
    assert not [line for line in lines if "is the level" in line or "not shown to hold" in line]

    head, lines, rows = _page_lines(_with_looks(twice, lower_bound=True))
    assert head == _ADJUSTED.format(size=family.family_size) and not _levels(lines)
    assert not [row for row in rows if "%" in row["interval"]]
    assert [line for line in lines if "is the level" in line] == [
        f"95% (adjusted for {family.family_size} comparisons) is the level the calls of better and worse are held to together over "
        "every look taken; not every look behind Field accuracy and Ok check was counted, so more may have been taken "
        "than were paid for, and it is not shown."
    ]
    assert any("behave alike, which is not shown to hold over the looks taken." in one for one in lines)


def test_a_written_page_read_again_with_no_plan_prints_the_level_its_looks_paid_for_and_none_past_what_is_shown() -> (
    None
):
    """#1245, on the written page, by the owner's ruling of 2026-12-24: a look nobody planned pays for itself, so a cell
    prints the level its intervals are read at; past the looks measured none does, for a family of several or of one. A
    chart of them is headed by what they are and no level (owner ruling, 2026-12-25)."""
    launches = [("g1", 0, range(20)), ("g2", 120, range(20, 40))]
    several = _built(*_bundle(launches, **_GAIN_TWICE)[:2])  # type: ignore[arg-type]
    (family,) = several.contrast_families
    assert family.level is not None
    looks = looks_of(several, family.aspect)
    assert interval_level(family.level, family, looks) == f"99.58% (adjusted for {family.family_size} comparisons)"
    assert joint_level(family, looks) == joint_level(family) == (0.95, family.family_size)
    fifth = looks_of(_restated(several, planned=None, taken=5, tests=["t"]), family.aspect)
    assert interval_level(family.level, family, fifth) == UNSHOWN_PLAN_LEVEL and joint_level(family, fifth) is None

    one = _built(*_bundle(launches, stripped=False, **_TWO_LOOKS_AND_A_GAIN)[:2])
    assert _written_level(one) == {"level cell": "99.17%", "chart head": "Likely range"}
    assert _written_level(_restated(one, planned=None, taken=5, tests=["t"])) == {
        "level cell": UNSHOWN_LOOKS_LEVEL,
        "chart head": "Likely range",
    }
    read_once = _built(*_bundle([("g1", 0, range(40))], stripped=False, **_TWO_LOOKS_AND_A_GAIN)[:2])
    assert _written_level(read_once) == {"level cell": "97.5%", "chart head": "Likely range"}


def _cited(held: ReportInput, *keys: str) -> list[str]:
    """What each figure key prints on a written page over ``held``."""
    return [format_figure(resolve(key, held), forms=PageForms.of(held)) for key in keys]


#: The keys stating a level of the campaign's one family and its accuracy contrast: the family's level, the contrast's
#: own, and the same contrast as two arms compared (#1244).
_LEVEL_KEYS = (
    "family.level",
    "contrast.candidate.field_accuracy.level",
    f"aspects.{_ASPECT}.contrast.candidate.field_accuracy.level",
    "compare.candidate.control.field_accuracy.overall.level",
)


def test_a_key_states_a_level_plainly_only_where_the_looks_taken_keep_it() -> None:
    """#1244: a writer citing the family's alpha, its level or a contrast's gets it plainly where the looks taken are
    shown to have paid for themselves, planned or not (owner ruling, 2026-12-24), and otherwise said of what it does hold
    for."""
    launches = [("g1", 0, range(20)), ("g2", 120, range(20, 40))]
    unkept = _built(*_bundle(launches, planned=2, **_GAIN_TWICE)[:2])  # type: ignore[arg-type]
    kept = _restated(unkept, planned=2, taken=2, tests=["bounded"])
    (family,) = unkept.contrast_families
    assert family.level is not None
    levels = [family.level] * 3 + [level_text(family.level)]
    assert _cited(kept, *_LEVEL_KEYS) == levels
    assert _cited(kept, "family.alpha") == ["0.05"]
    assert _cited(unkept, *_LEVEL_KEYS) == [f"{level} at each look" for level in levels]
    assert _cited(unkept, "family.alpha") == ["0.05 over the 2 looks planned, which is not shown to hold"]
    unshown = "whose versions behave alike, which is not shown to hold over the looks taken."
    assert unshown in _cited(unkept, "family.disclosure")[0] and unshown not in (family.disclosure or "")

    unplanned = _built(*_bundle(launches, **_GAIN_TWICE)[:2])  # type: ignore[arg-type]
    (family,) = unplanned.contrast_families
    assert _cited(unplanned, "family.level", "family.alpha", "family.disclosure") == [
        family.level,
        "0.05",
        family.disclosure,
    ]
    fifth = _restated(unplanned, planned=None, taken=5, tests=["t"])
    assert _cited(fifth, "family.level") == [f"{family.level} at each look"]
    assert all(said.endswith("% at each look") for said in _cited(fifth, *_LEVEL_KEYS))
    assert _cited(fifth, "family.alpha") == ["0.05 at each look"]
    assert unshown in _cited(fifth, "family.disclosure")[0]
    once = _built(*_bundle([("g1", 0, range(40))], **_GAIN_TWICE)[:2])  # type: ignore[arg-type]
    assert not [said for said in _cited(once, *_LEVEL_KEYS) if "look" in said]
    assert _cited(once, "family.alpha", "family.disclosure") == ["0.05", once.contrast_families[0].disclosure]


def test_a_pass_rate_reading_s_level_is_the_one_its_interval_is_read_at() -> None:
    """A reading's interval is tightened by its plan of looks, and its level key said the nominal 95% beside it."""
    launches = [("g1", 0, range(20)), ("g2", 120, range(20, 40))]
    key = f"aspects.{_ASPECT}.reading.candidate.level"
    planned = _built(*_bundle(launches, planned=2, margin=0.05, second_check=True, **_GAIN_TWICE)[:2])  # type: ignore[arg-type]
    assert _cited(_restated(planned, planned=2, taken=2, tests=["bounded"]), key) == ["97.5%"]
    unplanned = _built(*_bundle(launches, margin=0.05, second_check=True, **_GAIN_TWICE)[:2])  # type: ignore[arg-type]
    assert _cited(unplanned, key) == ["99.17%"], "the second look may spend a sixth"
    once = _built(*_bundle([("g1", 0, range(40))], margin=0.05, second_check=True, **_GAIN_TWICE)[:2])  # type: ignore[arg-type]
    assert _cited(once, key) == ["97.5%"], "and a first one half"


def test_the_analyst_reads_a_family_s_level_as_a_writer_cites_it() -> None:
    """#1244: the analyst's contrast and reading listings give the family's alpha and level by the same keys, so an
    unkept plan's are said of what they hold for and a kept plan's plainly."""
    launches = [("g1", 0, range(20)), ("g2", 120, range(20, 40))]
    unkept = _built(*_bundle(launches, planned=2, **_GAIN_TWICE)[:2])  # type: ignore[arg-type]
    kept = _restated(unkept, planned=2, taken=2, tests=["bounded"])
    level = unkept.contrast_families[0].level
    for held, alpha, stated in (
        (kept, "0.05", level),
        (unkept, "0.05 over the 2 looks planned, which is not shown to hold", f"{level} at each look"),
    ):
        (family,) = contrasts_list(held).families
        (aspect,) = readings_list(held).aspects
        for figures in (family.figures, aspect.family):
            read = {figure.key.rpartition(".")[2]: figure.reads for figure in figures}
            assert (read["alpha"], read["level"]) == (alpha, stated)


def test_a_family_naming_no_aspect_is_read_by_the_looks_of_every_aspect_it_covers() -> None:
    """#1247: such a family holds only where it holds on each aspect it corrects, so one read past its plan withholds
    its level. An aspect another family names is not its."""
    built = _built(*_bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], planned=2, **_GAIN_TWICE)[:2])  # type: ignore[arg-type]
    (aspect,), (named,) = built.aspects, built.contrast_families
    family = named.model_copy(update={"aspect": None})
    level = named.level
    assert level is not None
    kept, past = Looks(planned=2, taken=2, tests=["bounded"]), Looks(planned=2, taken=3, tests=["bounded"])
    aspects = [
        aspect.model_copy(update={"id": "first", "looks": kept}),
        aspect.model_copy(update={"id": "second", "looks": past}),
    ]

    def held(*families: ContrastFamily, reads: list[Aspect] = aspects) -> ReportInput:
        return cast(ReportInput, built.model_copy(update={"aspects": reads, "contrast_families": list(families)}))

    spans = held(family)
    assert looks_of(spans, None) == past
    assert interval_level(level, family, looks_of(spans, None)) == UNSHOWN_PLAN_LEVEL
    assert _cited(spans, "family.level") == [f"{level} at each look"]
    both_kept = held(family, reads=[one.model_copy(update={"looks": kept}) for one in aspects])
    assert _cited(both_kept, "family.level") == [level]
    beside = held(family, named.model_copy(update={"aspect": "second"}))
    assert _cited(beside, "families.0.level", "families.1.level") == [level, f"{level} at each look"]


# --- a pass rate inside its margin, read again and again with no plan -------------------------------------------------


def _read_after(looks: int) -> AnalysisContextBundle:
    """Twenty cases an arm at each look, with no plan, held to a margin of 20 points."""
    launches = [
        Launch(arm, [1] * 20, at=60.0 * at, starts=20 * at) for at in range(looks) for arm in (NAMED_CONTROL, "v2")
    ]
    return campaign_at(launches, margin=20.0).bundles["billing"]


def _where_v2_failed(read: AnalysisContextBundle, failed: Sequence[bool]) -> AnalysisContextBundle:
    """The same evidence with v2 failing those cases, in their order, and the control none."""
    control, v2 = read.scoreboard
    kept = [float(not one) for one in failed]
    passed = int(sum(kept))
    return read.model_copy(
        update={
            "scoreboard": [control, v2.model_copy(update={"passed": passed, "failed": len(kept) - passed})],
            "floor_contrasts": [
                one.model_copy(update={"case_values": ([1.0] * len(kept), kept), "case_passed": None})
                if one.reading == "trial"
                else one
                for one in read.floor_contrasts
            ],
        }
    )


def test_a_drop_as_big_as_the_margin_is_rarely_shown_inside_it_however_often_it_is_read() -> None:
    """v2 truly loses exactly the margin, one case in five, the lost ones anywhere among the cases: the test bets on them in
    their order, so a run of good ones comes to say what sorted cases never would. Read five times with no plan, the margin
    is shown kept at some look in at most 1 campaign in 40, one side of the 1 in 20. A floor declared at the same points is
    read at 95% at every look and is held in more of them, and wherever the margin is shown kept so is the floor."""
    read = {looks: _read_after(looks) for looks in range(1, 6)}
    floor = Floor(aspect="billing", clause=RateDrop(max_points=20.0))
    draws, campaigns = SeededDraws(20261225), 200
    margin_kept = floor_held = 0
    for _ in range(campaigns):
        failed = [draws.random() < 0.2 for _ in range(100)]
        seen = []
        for looks, scheduled in read.items():
            evidence = _where_v2_failed(scheduled, failed[: 20 * looks])
            arms = [board.variant_key for board in evidence.scoreboard]
            status = read_floor(floor, floor_readings(evidence, *arms), control=NAMED_CONTROL, candidate="v2")
            seen.append((margin_held(evidence, *arms), status.outcome == "held"))
        assert all(held for inside, held in seen if inside)
        margin_kept += any(inside for inside, _ in seen)
        floor_held += any(held for _, held in seen)
    assert margin_kept / campaigns <= 0.025, margin_kept
    assert floor_held / campaigns > 0.04, "the control: these draws do pass a test that pays for no look"


# --- the pages of campaigns looked at twice, pinned (#1246) -----------------------------------------------------------

#: The pinned pages. ``python -m packages.evals.tests.test_looks`` writes them again; read the diff before keeping it.
_PAGES = Path(__file__).parent / "fixtures" / "looks_pages"


def _pinned_page(planned: int | None) -> str:
    """What a campaign of two aspects prints of its levels: the scorecard, each aspect's contrasts and what is said
    under them, and the Methods paragraph. Under a plan of two looks both aspects are read twice, and the plan is shown
    kept on the one decided on its pass rate and not on the one the t test decides too, by its accuracy. With no plan one
    is read once and the other twice, each paying for the looks it had. Every row is called with the other aspect's."""
    twice = [("g1", 0, range(20)), ("g2", 120, range(20, 40))]
    kept, unkept = ("kept", "not shown kept") if planned else ("read once", "read twice")
    stored: tuple[list[EvalRun], dict[str, list[EvalResult]]] = ([], {})
    _, campaign, _ = _bundle(
        twice if planned else [("g1", 0, range(40))],
        planned=planned,
        label=kept,
        decided_on=["passed"],
        beside=stored,
        **_GAIN_TWICE,  # type: ignore[arg-type]
    )
    _, other, _ = _bundle(twice, planned=planned, label=unkept, beside=stored, **_GAIN_TWICE)  # type: ignore[arg-type]
    campaign = campaign.model_copy(update={"aspects": [*campaign.aspects, *other.aspects]})
    assembled = assemble_aspects(campaign, storage=ToyhostStorage(*stored), profile=_unranged_accuracy())
    bundles = {bundle.aspect: bundle for bundle in assembled}
    read = campaign_readings(campaign, bundles, arms=[*campaign.arms, _candidate_arm()])
    reports = {
        label: build_code_only_report(bundle, assembled_at=_stamp(0), arm_labels=read.arm_labels())
        for label, bundle in bundles.items()
    }
    sections: list[tuple[str, list[str]]] = []
    for line in campaign_report_markdown(build_campaign_report(campaign, read, reports)).splitlines():
        if line.startswith(("## ", "### ")):
            sections.append((line, []))
        elif sections:
            sections[-1][1].append(line)
    said: list[str] = []
    for title, lines in sections:
        if title == "### Aspect methods":
            # The table of the evidence and the test setup say nothing of a level; the notes on what is called do.
            lines = lines[lines.index(CALLED_LEAD_DECIDED) :]
        elif title not in ("## Scorecard", f"## {kept}", f"## {unkept}", "### Contrasts", "## Methods"):
            continue
        said += [title, *lines]
    return "\n".join(said).strip() + "\n"


@pytest.mark.parametrize(("name", "planned"), [("planned.md", 2), ("unplanned.md", None)])
def test_the_page_of_a_campaign_looked_at_twice_is_the_one_pinned(name: str, planned: int | None) -> None:
    assert _pinned_page(planned) == (_PAGES / name).read_text(encoding="utf-8")


def test_a_campaign_s_scorecard_states_its_plan_s_error_rate_only_where_keeping_it_is_shown() -> None:
    """Pass rates are called by the count of luck. Two looks within a plan of two are shown kept on it, and the Methods
    paragraph states the error rate. Within a plan of four no planner-sized row measured it, and a campaign decided on
    accuracy too is read by the t test, which is not shown to keep either: the rate is not stated, and one line states
    the level with its condition, naming each reading behind that."""
    for planned, decided_on, unshown in (
        (2, ["passed"], None),
        (4, ["passed"], "the pass rate on b"),
        (2, None, "Field accuracy on b"),
    ):
        bundle, campaign, _ = _bundle(
            [("g1", 0, range(20)), ("g2", 120, range(20, 40))],
            planned=planned,
            shift=0.08,
            seed="gain-0",
            pass_rates=(0.6, 0.85),
            decided_on=decided_on,
        )
        arms = [*campaign.arms, _candidate_arm()]
        read = campaign_readings(campaign, {_ASPECT: bundle}, arms=arms)
        reports = {_ASPECT: build_code_only_report(bundle, assembled_at=_stamp(0), arm_labels=read.arm_labels())}
        page = build_campaign_report(campaign, read, reports)
        (methods,) = [
            block.text
            for block in page.blocks
            if isinstance(block, DisclosureBlock) and block.section == "methods" and " is read " in block.text
        ]
        assert ("wrongly shown better or worse is at most 5%" in methods) is (unshown is None), planned
        if unshown is not None:
            level = "95%" if read.family_size == 1 else f"95% (adjusted for {read.family_size} comparisons)"
            assert (
                f"{level} is the level the calls of better and worse are held to together over the {planned} looks the "
                "design plans; it holds where each look's cases were fixed before its results, and is not shown where "
                f"a look's cases were sized from an earlier reading, which is not shown to keep it for {unshown}."
            ) in methods


def _read_past(shape: Shape, planned: int | None) -> CampaignReport:
    """``shape``'s page with its readings read under a plan of ``planned`` looks, or none, and every aspect looked at
    three times."""
    looks = Looks(planned=planned, taken=3, tests=["bounded"])
    reports = {
        label: report.model_copy(
            update={
                "bundle": report.bundle.model_copy(
                    update={"reading_scope": report.bundle.reading_scope.model_copy(update={"looks": looks})}
                )
            }
        )
        for label, report in shape.reports.items()
    }
    return build_campaign_report(shape.campaign, shape.readings, reports)


def _glyph_key(page: CampaignReport) -> str:
    (key,) = [block.glyph_key for block in page.blocks if isinstance(block, TableBlock) and block.glyph_key]
    return key


def test_the_line_under_a_matrix_names_what_its_marks_draw_and_what_a_declared_margin_s_band_is() -> None:
    """Each mark draws the change's likely range, as the next table heads it; where a margin is declared the band beside it
    is that margin, and only there does the line say so."""
    launched = [Launch(NAMED_CONTROL, raised(0)), Launch("v2", raised(9))]
    plain, declared = (_glyph_key(campaign_at(launched, planned=1, margin=margin).report) for margin in (None, 80.0))
    drawn = f"Each mark is v2's change from {NAMED_CONTROL} (the tick) with its likely range;"
    assert plain.endswith(f"{drawn} right is better.")
    assert declared.endswith(f"{drawn} the band is the margin; right is better.")


def test_a_change_of_several_candidates_states_the_chance_of_any_wrong_call_however_often_it_is_read() -> None:
    """Owner ruling, 2026-12-24: every row a campaign is decided on is corrected together, across its candidates, its
    aspects and its looks. So the Methods paragraph states one chance, that anything is wrongly called: read once, read again
    with no plan, since each look pays for its calls, and past a plan, since nothing is left to call with. The glyph key
    prints none on any (owner ruling, 2026-12-25)."""
    shape = s1_change()
    for page in (shape.page(), _read_past(shape, None), _read_past(shape, 2)):
        assert _glyph_key(page).endswith("with its interval; the band is the margin; right is better.")
        said = campaign_report_markdown(page)
        assert "the chance that anything is wrongly shown better or worse is at most 5%" in said
        assert "past the plan, so it is not shown" not in said


def test_a_choice_past_its_plan_states_no_level_its_pairs_are_called_at() -> None:
    """s2's pairs are one step-down over every pair, so the level is the intervals' together; past the plan none is judged,
    so no line says what a call is read at, and the first says which read this is."""
    shape = s2_choice()
    held = "Which arm is shown better is read at 95% (adjusted for 3 comparisons)."
    assert held in campaign_report_markdown(shape.page()).splitlines()
    said = campaign_report_markdown(_read_past(shape, 2))
    assert held not in said.splitlines() and "past the plan, so it is" not in said
    assert "**No pair is judged, since this is read 3 of a plan of 2. " in said


def test_a_second_look_at_an_aspect_that_claims_nothing_qualifies_the_method_only() -> None:
    built = _built(*_bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))])[:2])
    (looks,) = _looks_caveats(built)
    assert looks.reach == "method"


def test_a_second_look_at_a_campaign_created_before_looks_were_counted_qualifies_the_method_only() -> None:
    built = _built(
        *_bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], stamped=False, **_TWO_LOOKS_AND_A_GAIN)[:2]
    )
    (looks,) = _looks_caveats(built)
    assert looks.reach == "method" and looks.looks is not None and looks.looks.plannable is False


def test_a_plan_whose_keeping_the_count_cannot_show_raises_the_caveat_with_the_count_alone() -> None:
    """A run deleted after its look: the count is a lower count, so looks past the plan cannot be ruled out. More looks
    may have been taken and no row is a floor, so the count is shown alone, with no rate."""
    gone = MembershipChange(run_id="gone", change="left", at=_stamp(300))
    built = _built(*_bundle([("g1", 0, range(20))], planned=2, left=[gone], **_TWO_LOOKS_AND_A_GAIN)[:2])
    (aspect,) = built.aspects
    assert aspect.looks is not None
    stripped = aspect.looks.model_copy(update={"tests": [], "launched": None, "largest_step": None})
    assert stripped == Looks(planned=2, taken=2, lower_bound=True)
    (looks,) = _looks_caveats(built)
    assert (looks.reach, looks.looks, looks.false_separation) == ("report", aspect.looks, [])


def test_a_campaign_whose_looks_were_not_recorded_says_so_with_no_rate_and_no_count_of_looks() -> None:
    """Joined before durable 17.3 recorded membership, its evidence changed by two launches: one entry at method
    reach, the looks carried as not recorded, no rate."""
    built = _built(
        *_bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))], recorded=False, **_TWO_LOOKS_AND_A_GAIN)[:2]
    )
    (aspect,) = built.aspects
    assert aspect.looks is not None and aspect.looks.recorded is False and aspect.looks.taken is None
    (looks,) = _looks_caveats(built)
    assert (looks.reach, looks.false_separation) == ("method", [])
    assert looks.looks == aspect.looks and cast("Looks", looks.looks).evidence_changes == 2
    dumped = looks.model_dump(by_alias=True)
    assert "false_separation" not in dumped and dumped["looks"]["taken"] is None


def test_a_campaign_whose_looks_were_not_recorded_and_whose_evidence_changed_once_raises_nothing() -> None:
    built = _built(*_bundle([("g1", 0, range(20))], recorded=False, **_TWO_LOOKS_AND_A_GAIN)[:2])
    assert built.aspects[0].looks is None, "one change of the evidence and no plan: nothing to state"
    assert not _looks_caveats(built)


def test_a_campaign_extended_after_the_record_raises_at_report_reach_with_the_looks_recorded_since() -> None:
    """Mixed: a campaign created before looks were counted, its first launch unrecorded, extended since. The looks
    recorded since are a lower count, shown alone with no rate, and the caveat reaches the report (owner ruling L5)."""
    built = _built(
        *_bundle(
            [("g1", 0, range(20)), ("g2", 120, range(20, 40))], unrecorded={0}, stamped=False, **_TWO_LOOKS_AND_A_GAIN
        )[:2]
    )
    (aspect,) = built.aspects
    assert aspect.looks is not None
    assert (aspect.looks.recorded, aspect.looks.taken, aspect.looks.lower_bound) == (False, 2, True)
    (looks,) = _looks_caveats(built)
    assert looks.reach == "report"
    assert (looks.looks, looks.false_separation) == (aspect.looks, [])
    assert "false_separation" not in looks.model_dump(by_alias=True)


def test_a_campaign_whose_looks_were_recorded_gets_a_count_and_a_rate() -> None:
    """The same two launches, recorded, on an aspect that holds the candidate to a floor it keeps: a count of looks,
    and the rate measured for that claim, which no look pays for."""
    launches = [("g1", 0, range(20)), ("g2", 120, range(20, 40))]
    built = _built(*_bundle(launches, pass_rates=(0.9, 0.95), floors=[RateDrop(max_points=60.0)])[:2])
    (looks,) = _looks_caveats(built)
    assert looks.looks is not None and looks.looks.taken == 2
    assert looks.false_separation and all(quote.rate is not None for quote in looks.false_separation)


def test_a_reference_outside_the_campaign_s_own_sizes_quotes_no_rate(kept: ReportInput) -> None:
    """A launch smaller than any simulated, or a step larger than the simulated cap: the reference does not cover the
    campaign, so it is named with its setting and no rate is quoted. Within the setting, the rate is quoted."""
    for sizes in ({"launched": 10}, {"launched": 60}, {"launched": 20, "largest_step": 150}):
        (looks,) = _looks_caveats(_restated(kept, planned=None, taken=3, tests=["t"], **sizes))
        (quote,) = looks.false_separation
        assert (quote.rate, quote.upper, quote.unquoted) == (None, None, "outside_setting"), sizes
        assert quote.setting is not None and quote.launched == [20, 40] and quote.largest_step == 100
    (looks,) = _looks_caveats(_restated(kept, planned=None, taken=3, tests=["t"], launched=30, largest_step=100))
    (quote,) = looks.false_separation
    assert quote.rate is not None and quote.unquoted is None


def test_the_quote_is_described_as_a_reference_and_never_as_the_campaign_s_level() -> None:
    """No description tells a writer the readings now hold the quoted rate, or that it limits the campaign's error."""
    texts = [field.description or "" for field in FalseSeparation.model_fields.values()]
    texts += [FalseSeparation.__doc__ or "", CaveatEntry.model_fields["false_separation"].description or ""]
    for text in texts:
        for wrong in ("now hold", "readings hold", "ceiling", "at most"):
            assert wrong not in text, (wrong, text)
    assert "reference" in (CaveatEntry.model_fields["false_separation"].description or "")
    assert "never this campaign" in (FalseSeparation.model_fields["rate"].description or "")


def test_an_aspect_s_looks_are_outside_the_input_s_digest() -> None:
    """Derived from stored facts about the campaign, never an input: a look taken re-keys no input or snapshot."""
    built = _built(*_bundle([("g1", 0, range(20)), ("g2", 120, range(20, 40))])[:2])
    assert built.aspects[0].looks is not None
    other = Looks(planned=None, taken=7, lower_bound=True)
    recounted = built.model_copy(
        update={"aspects": [aspect.model_copy(update={"looks": other}) for aspect in built.aspects]}
    )
    unset = built.model_copy(
        update={"aspects": [aspect.model_copy(update={"looks": None}) for aspect in built.aspects]}
    )
    assert report_input_digest(built) == report_input_digest(recounted) == report_input_digest(unset)


if __name__ == "__main__":
    for written, looks_planned in (("planned.md", 2), ("unplanned.md", None)):
        (_PAGES / written).write_text(_pinned_page(looks_planned), encoding="utf-8")
