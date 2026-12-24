"""A unit dimension's readings reported and ranked: a rate over each cell's units, with its n (#1552).

The rate's row ranks as a claim criterion's per-unit share does: one judged measure per arm, a mean of per-cell shares
on 0 to 1, higher is better, and the units it was read over as the arm's ``n_units``. The n is a diagnostic row of the
projection, never a ranked measure. A cell with no unit has no row at all, so it is in no mean and is never a 0. A cell
a unit's failed call lost is counted apart (``n_unit_lost``), and an arm losing cells at a share beyond chance withholds
the rate as a claim reading is withheld. Each arm stands on the tier of the judges that scored its units. A pivot and a
power pre-flight read the rate on 0 to 1, and a bar naming it is refused: it ranks arms. The report input reads it as a
unit rate, withheld where the bundle withholds it. The text is invented: a ferry timetable's answers.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    make_template,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.campaign_bundle_support import campaign_bundle
from threetears.evals.analysis import AnalysisContextBundle, assemble_context_bundle
from threetears.evals.analysis.floors import floor_readings
from threetears.evals.analysis.lenses.pivot import compute_pivot
from threetears.evals.kernel import CampaignArm
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.analysis.agreement import JudgeKey, judge_key_of, unit_judge_keys
from threetears.evals.analysis.judge_profiles import judged_criteria, judges_tiers
from threetears.evals.analysis.bundle.cell_reads import judged_measures
from threetears.evals.analysis.bundle.comparisons import planning_readings
from threetears.evals.analysis.reporting import project_score_records
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel.claims.readings import template_claim_readings
from threetears.evals.kernel.declaration import UnreadableBarName, resolve_bar_name
from threetears.evals.kernel.evidence_tiers import (
    CALIBRATION_MIN_AGREEMENT,
    CALIBRATION_MIN_RESULTS,
    SEPARATION_MIN_AGREEMENT,
    SEPARATION_MIN_RESULTS,
    JudgeEvidenceTier,
    TierCriterion,
)
from threetears.evals.kernel.judge_cases import judge_criterion_digest
from threetears.evals.kernel.result_reading import ResultView
from threetears.evals.kernel.unit_rubric import UNIT_LOST_OUTCOME
from threetears.evals.schema import UnitDimScores, UnitScore
from threetears.evals.schema.models import EvalResult, EvalRun, EvalTemplate, RubricDim, RubricScore

_DIM = "ferry.answers_the_question"
_COUNT = f"{_DIM}_units"
_CONFIG = "builtin:abc123"
_GOOD, _POOR = "test/good", "test/poor"
#: Before every run here was created, so a template stamped then is the one they were judged against.
_BEFORE = "2026-03-01T00:00:00+00:00"


def _units(*scores: int | None) -> UnitDimScores:
    return UnitDimScores(
        segmentation="answers-v1",
        judge_config_id=_CONFIG,
        units=tuple(
            UnitScore(
                unit=index,
                score=RubricScore(dim=_DIM, scale="pass_fail", axis="capability", score=score, served_model="judge-a"),
            )
            if score is not None
            else UnitScore(unit=index, error="deadline")
            for index, score in enumerate(scores)
        ),
    )


def _result(
    run: EvalRun, model: str, case: int, units: UnitDimScores, rubric: list[RubricScore] | None = None
) -> EvalResult:
    return make_eval_result(
        id=f"{model}-{case:02d}",
        eval_run_id=run.id,
        scope_id=run.scope_id,
        model=model,
        test_case_id=f"tc-{case:02d}",
        k_iteration=1,
        goal_state_outcomes=[],
        rubric_scores=rubric or [],
        cost_usd=None,
        unit_scores={_DIM: units},
    )


def _ran(cells: dict[str, list[UnitDimScores]]) -> tuple[list[EvalRun], list[EvalResult]]:
    """One run per model, and one result per cell of its cut, in order."""
    runs = {model: make_eval_run(status="completed", candidate_model=model, template_id="tpl") for model in cells}
    results = [
        _result(runs[model], model, case, units) for model, cut in cells.items() for case, units in enumerate(cut)
    ]
    return list(runs.values()), results


def _read(
    cells: dict[str, list[UnitDimScores]], tiers: Sequence[JudgeEvidenceTier] = ()
) -> tuple[list[Any], list[Any]]:
    runs, results = _ran(cells)
    records = project_score_records(runs, results, archived_run_ids=None, profile=toyhost_profile())
    by_cell: dict[tuple[str, str], list[ResultView]] = {
        (fixture_variant_key(model), "rig"): [result for result in results if result.model == model] for model in cells
    }
    return records.records, judged_measures(records.records, by_cell, None, tiers=list(tiers))


def test_the_rate_ranks_over_cells_with_the_units_it_was_read_over() -> None:
    records, measures = _read({_GOOD: [_units(1, 1, 1, 0), _units(1, 1)], _POOR: [_units(0, 0, 1), _units(0, 1)]})

    (rate,) = [measure for measure in measures if measure.name == _DIM]
    assert [measure.name for measure in measures] == [_DIM], "the n is carried on the rate, never ranked itself"
    assert (rate.unit_dim, rate.instrument, rate.higher_is_better, rate.value_range) == (_DIM, None, True, (0.0, 1.0))
    good, poor = sorted(rate.arms, key=lambda arm: arm.mean or 0.0, reverse=True)
    assert (good.n, good.n_units, good.mean) == (2, 6, (0.75 + 1.0) / 2)
    assert (poor.n, poor.n_units) == (2, 5)
    counts = sorted(record.value for record in records if record.rubric_dim == _COUNT)
    assert counts == [2.0, 2.0, 3.0, 4.0], "each cell's n is a row of the projection"
    assert all(record.rubric_scale is None and record.unit_dim == _DIM for record in records if record.unit_dim)


def test_a_cell_with_no_unit_is_in_no_mean_and_never_a_zero() -> None:
    records, measures = _read({_GOOD: [_units(1, 1), _units()]})

    assert [record.rubric_dim for record in records if record.unit_dim] == [_DIM, _COUNT], "the empty cell has no row"
    ((arm,),) = [measure.arms for measure in measures if measure.name == _DIM]
    assert (arm.n, arm.mean) == (1, 1.0)


def test_a_cell_a_units_failure_lost_is_counted_apart_and_a_differential_loss_withholds_the_rate() -> None:
    records, measures = _read({_GOOD: [_units(1, 1)] * 12, _POOR: [_units(1, None)] * 12})

    lost = {record.outcome for record in records if record.unit_dim and record.result_id.startswith(_POOR)}
    assert lost == {UNIT_LOST_OUTCOME}
    (rate,) = [measure for measure in measures if measure.name == _DIM]
    poor = next(arm for arm in rate.arms if arm.variant_key == fixture_variant_key(_POOR))
    assert (poor.n, poor.n_unit_lost, poor.n_infra_excluded) == (0, 12, 0)
    assert rate.withheld is not None and rate.withheld.reason == "trials_lost"


def test_an_arm_stands_on_the_judges_that_scored_its_units() -> None:
    run = make_eval_run(status="completed", candidate_model=_GOOD, template_id="tpl")
    result = _result(run, _GOOD, 0, _units(1, 0, None))

    assert unit_judge_keys(result, _DIM) == [JudgeKey(_DIM, "pass_fail", "judge-a", _CONFIG, None, None, per_unit=True)]


def test_the_unit_judge_s_criterion_and_tier_are_read_and_its_rate_stands_on_the_tier_measured_for_it() -> None:
    """The criterion a unit judge was asked is read off the template's unit dimensions, as a profile is keyed by; the
    judge is among those a campaign's tiers are decided for; and a tier measured for it is its rate's arms' tier."""
    dim = RubricDim(name=_DIM, description="answers it", scale="pass_fail", judge="builtin")
    template = make_template(id="tpl", unit_rubric=[dim], created_at=_BEFORE, updated_at=_BEFORE)
    run = make_eval_run(status="completed", candidate_model=_GOOD, template_id="tpl")
    results = [_result(run, _GOOD, case, _units(1, 0)) for case in range(3)]
    key = JudgeKey(_DIM, "pass_fail", "judge-a", _CONFIG, None, None, per_unit=True)

    criteria = judged_criteria([run], {run.id: results}, {"tpl": template})
    tiers = judges_tiers(
        ToyhostStorage([run], {run.id: results}, templates=[template]),
        run.scope_id,
        [run],
        results,
        ratings=[],
        templates={"tpl": template},
    )
    _, measures = _read({_GOOD: [_units(1, 0)] * 3}, tiers=[_calibrated(key)])

    assert criteria[key] == judge_criterion_digest(_DIM, "pass_fail", dim, per_unit=True)
    assert [judge_key_of(tier) for tier in tiers] == [key]
    ((arm,),) = [measure.arms for measure in measures if measure.name == _DIM]
    assert arm.evidence_tier == "calibrated"


def test_a_pivot_reads_the_rate_on_0_to_1_and_its_count_on_no_range() -> None:
    records, _ = _read({_GOOD: [_units(1, 1, 0)] * 2, _POOR: [_units(0, 1)] * 2})

    def pivot(reading: str) -> Any:
        return compute_pivot(
            records,
            row_factor="model",
            column_factor="run_id",
            metric="score",
            filters={"rubric_dim": reading},
            profile=toyhost_profile(),
        )

    assert pivot(_DIM).measure.value_range == (0.0, 1.0)
    assert pivot(_COUNT).measure.value_range is None, "a count of units has no range, and no rubric scale's"


def test_a_power_preflight_plans_the_rate_on_0_to_1_and_never_its_count() -> None:
    runs, results = _ran({_GOOD: [_units(1, 1, 0), _units(1, 1)], _POOR: [_units(0, 1)]})

    planned = {reading.name: reading for reading in planning_readings(runs, results, profile=toyhost_profile())}

    assert _COUNT not in planned, "the n is a diagnostic, which no family tests"
    rate = planned[_DIM]
    assert (rate.reading, rate.higher_is_better, rate.value_range) == ("judged", True, (0.0, 1.0))
    assert rate.repeats[runs[0].id] == {"tc-00": [2 / 3], "tc-01": [1.0]}


def _calibrated(key: JudgeKey) -> JudgeEvidenceTier:
    """A tier measured for the judge ``key`` names: calibrated, as a profile measured on its cases would decide."""
    return JudgeEvidenceTier(
        rubric_dim=key.rubric_dim,
        scale=key.scale,
        judge_model=key.judge_model,
        judge_config_id=key.judge_config_id,
        judge_temperature=key.judge_temperature,
        per_unit=key.per_unit,
        tier="calibrated",
        calibration=TierCriterion(
            state="met",
            n=CALIBRATION_MIN_RESULTS,
            results=CALIBRATION_MIN_RESULTS,
            agreement=1.0,
            lower=0.99,
            upper=1.0,
            threshold=CALIBRATION_MIN_AGREEMENT,
            min_results=CALIBRATION_MIN_RESULTS,
        ),
        separation=TierCriterion(
            state="insufficient",
            n=0,
            results=0,
            agreement=None,
            threshold=SEPARATION_MIN_AGREEMENT,
            min_results=SEPARATION_MIN_RESULTS,
        ),
    )


def test_the_rate_ranks_arms_and_a_bar_naming_it_is_refused_as_a_claim_readings_is() -> None:
    template = EvalTemplate(
        scope_id="u",
        name="ferry answers",
        intent="answer timetable questions",
        candidate_kind="k",
        unit_rubric=[RubricDim(name=_DIM, description="answers it", scale="pass_fail", judge="builtin")],
    )

    readings = template_claim_readings(template)
    resolved = resolve_bar_name(
        _DIM,
        rubric_dimensions={},
        goal_state_checks=[],
        measures=toyhost_profile().measures,
        claim_readings=readings,
    )

    assert readings[_DIM].higher_is_better is True and readings[_COUNT].diagnostic is True
    assert isinstance(resolved, UnreadableBarName) and resolved.refusal == "ranks_only"


def _assembled(cells: dict[str, list[UnitDimScores]], rubric: list[RubricDim] | None = None) -> AnalysisContextBundle:
    """A one-aspect campaign's bundle over ``cells``, the control the first model, each cell scored on ``rubric`` too
    (a pass on each dimension), under a template declaring the unit dimension."""
    rubric = rubric or []
    runs = {model: make_eval_run(status="completed", candidate_model=model, template_id="tpl-ferry") for model in cells}
    scores = [RubricScore(dim=dim.name, scale="pass_fail", axis="capability", score=1) for dim in rubric]
    results = {
        runs[model].id: [_result(runs[model], model, case, units, scores) for case, units in enumerate(cut)]
        for model, cut in cells.items()
    }
    asked = min(run.created_at for run in runs.values())
    campaign = make_aspect_campaign(
        label="ferry",
        template_id="tpl-ferry",
        run_ids=[run.id for run in runs.values()],
        design=minimal_aspect_design(merit_axes=["quality"]),
        question="does the timetable lookup answer more questions?",
        asked_at=asked,
        control=CampaignArm(
            label="good",
            role="control",
            variant_key=fixture_variant_key(_GOOD),
            identity_version=IDENTITY_VERSION,
            named_at=asked,
        ),
        scope_id=runs[_GOOD].scope_id,
        name="unit floors",
        subject_id=runs[_GOOD].subject_snapshot.subject_id,
        subject_kind="s",
    )
    template = make_template(
        id="tpl-ferry",
        rubric=rubric,
        unit_rubric=[RubricDim(name=_DIM, description="answers it", scale="pass_fail", judge="builtin")],
    )
    return assemble_context_bundle(
        campaign, storage=ToyhostStorage(list(runs.values()), results, templates=[template]), profile=toyhost_profile()
    )


def test_a_unit_rate_is_no_floors_pass_rate() -> None:
    """A floor reads pass rates; a unit dimension's rate is a mean of per-cell shares of units, so even where its mean
    times its cells is whole it is never read as one."""
    bundle = _assembled({_GOOD: [_units(1, 0)] * 8, _POOR: [_units(1, 0)] * 8})

    assert [measure.name for measure in bundle.judged_measures if measure.unit_dim] == [_DIM]
    rates = floor_readings(bundle, fixture_variant_key(_GOOD), fixture_variant_key(_POOR)).rates
    assert rates, "the trials' pass rate is still read"
    assert not [rate.measure for rate in rates if rate.measure in (_DIM, _COUNT)]


def test_the_report_reads_a_unit_rate_as_a_unit_rate_withheld_where_the_bundle_withholds_it() -> None:
    """The report input names the rate as its unit dimension's, carries each arm's units and the cells a unit's failure
    lost, and marks every arm's figure withheld where the bundle withheld the rate; its examples are failures on a
    rubric dimension, never on the rate, which no trial scores."""
    polite = RubricDim(name="ferry.polite", description="says please", scale="pass_fail", judge="builtin")
    bundle = _assembled({_GOOD: [_units(1, 1)] * 12, _POOR: [_units(1, None)] * 12}, rubric=[polite])

    campaign = campaign_bundle(bundle)
    built = report_input(campaign)

    rate = built.judged[_DIM]
    good, poor = campaign.label_of(fixture_variant_key(_GOOD)), campaign.label_of(fixture_variant_key(_POOR))
    assert (rate.unit_dim, rate.instrument, rate.label) == (_DIM, None, f"Units passing ({_DIM})")
    assert rate.units == {good: 24} and rate.lost == {poor: 12}
    assert rate.per_arm and all(
        stat.state is not None and (stat.state.state, stat.state.reason) == ("withheld", "trials_lost")
        for stat in rate.per_arm.values()
    )
    assert built.judged[polite.name].unit_dim is None and built.judged[polite.name].units == {}
    assert built.primary_judged == polite.name
