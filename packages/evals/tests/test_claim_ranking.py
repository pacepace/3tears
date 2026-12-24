"""Claim readings rank arms through the judged namespace, and a criterion's losses withhold only what they cost.

A claim criterion's readings are judged readings that are no rubric dimension: the score projection emits one row per
reading per cell, named on ``rubric_dim`` with no rubric scale and its criterion on ``instrument``; the bundle
summarises the three that rank (false claims per unit, the share of units with a false claim, the grounded share) as
judged measures, each a rate or a share and never a level on a scale, and the comparison family tests them as it tests
a dimension. The campaigns here are host-shaped and generic: a rules-answer rung (one unit per answer, grounded in the
arm's own documents, an arm with no research reading a grounded share of 0) and a fiction rung (entries as units,
grounded in nothing, the web off).

Losses are per criterion and per reading: a lost criterion leaves every reading of the cell, a lost ground step only
the grounded share, and a tally still waiting on its stored grade is counted apart and never as a loss. A reading
whose arms lost cells at shares that differ beyond chance, by one test across every arm, is withheld (``trials_lost``) and tested in no family;
any loss, pending cell or web check skipped past its budget raises a class-B caveat naming the arms.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``projected_claim_readings``: dropping the null rows of a lost criterion, so no arm counts a loss and nothing is
  withheld.
- ``judged_measures``: describing a claim reading by ``describe_rubric_dim``, which refuses it (no scale recorded).
- ``_claim_loss_homogeneity_p``: reading few losses by the chi-square law, so four lost cells on one arm withhold.
- ``_family_readings``: dropping the ``withheld`` filter, so a withheld reading is tested in the family.
- ``figure_unit``: reading a claim reading as a 1-5 score.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from functools import cache

import pytest
from typing import Any


from threetears.evals.analysis import AnalysisContextBundle, assemble_context_bundle
from threetears.evals.analysis.agreement import claim_judge_keys
from threetears.evals.analysis.bundle.cell_reads import (
    judged_measures,
    judged_values,
    projected_readings,
    unanswered_cases,
)
from threetears.evals.analysis.bundle.schema import ClaimCheckReading, ClaimQuestionCheck
from threetears.evals.analysis.bundle.trials import read_trial
from threetears.evals.analysis.caveats import caveat_step, uncalibrated_judges
from threetears.evals.analysis.bundle.bars import bar_adjudications
from threetears.evals.analysis.first_screen import RANKS
from threetears.evals.analysis.floors import floor_readings
from threetears.evals.analysis.report.build import build_code_only_report
from threetears.evals.analysis.report.campaign.provenance import calibration_sentences
from threetears.evals.analysis.report.serialize_md import report_markdown
from threetears.evals.analysis.lenses.pivot import PivotError, compute_pivot
from threetears.evals.analysis.report.keys.resolve import figure_unit
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.reporting import METRIC_SCORE, project_score_records
from threetears.evals.kernel import CampaignArm
from threetears.evals.kernel import claim_readings as public_claim_readings
from threetears.evals.kernel.claims.readings import (
    CLAIM_LOST_OUTCOME,
    CLAIM_PENDING_OUTCOME,
    claim_reading_names,
    ranked_claim_reading_names,
    template_claim_readings,
)
from threetears.evals.kernel.declaration import (
    BarOverride,
    DesignRefused,
    UnreadableBarName,
    refuse_an_undeclarable_design,
    resolve_bar_name,
)
from threetears.evals.kernel.host import HostProfile, MeasureRegistry
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.kernel.result_condition import resolve_result_condition
from threetears.evals.kernel.result_reading import ResultView
from threetears.evals.kernel.scoring import PassStandard, case_readings, result_composite
from threetears.evals.schema import ClaimCriterion, EvalResult, EvalRun, EvalTemplate, PageBudget, RepairBudget
from threetears.evals.schema.models import ClaimCut, ClaimJudgeCounts, ClaimTally, EvalCaseStratum, RubricDim
from packages.evals.tests.campaign_bundle_support import campaign_bundle
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    make_template,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile

#: The rules-answer rung's criterion (grounded in the arm's own documents) and the fiction rung's (grounded in none).
RULES = "rules.claims"
SCOUT = "scout.claims"
#: The arm that answers from memory, the control, and the arm that looks the rules up first.
MEMORY = "memory-model"
LOOKUP = "lookup-model"
CASES = 12
K = 2
#: What the page calls the unresolved share: the claims the grader's reply could not place.
_UNPLACED = "Share of specific claims the grader's reply could not place"
#: The cut every fresh cell's result records, as a graded cell's does.
_CUT = "answers"
_SHA = "c" * 64


def _counts(
    claims: int,
    *,
    false: int = 0,
    specific: int = 0,
    grounded: int = 0,
    skipped: int = 0,
    unstored: int = 0,
    criterion_skipped: int = 0,
    model: str = "judge-a",
) -> ClaimJudgeCounts:
    """One judge key's counts over asserted world claims: ``false`` contradicted, ``skipped`` unchecked on the web, of
    them ``unstored`` with no stored web check in a re-grade and the rest past the web budget, ``criterion_skipped`` of
    those nominated by the criterion's opt-in to uncited claims rather than the judge."""
    return ClaimJudgeCounts(
        served_model=model,
        judge_temperature=0.0,
        judge_sent_settings=None,
        claims=claims,
        asserted=claims,
        hedged=0,
        attributed=0,
        asserted_specific=specific,
        contradicted=false,
        asserted_contradicted=false,
        hedged_contradicted=0,
        attributed_contradicted=0,
        grounded_specific=grounded,
        unverifiable=skipped,
        true_ungrounded=0,
        web_decided=0,
        evidence_conflicts=0,
        web_checked=0,
        web_skipped=skipped,
        web_unstored=unstored,
        web_skipped_criterion=criterion_skipped,
    )


def _tally(
    *,
    false: int = 0,
    grounded: int | None = 0,
    session: int = 0,
    skipped: int = 0,
    unstored: int = 0,
    units: int = 1,
    ground_loss: str | None = None,
    web_loss: str | None = None,
    by_judge: tuple[ClaimJudgeCounts, ...] | None = None,
    read: bool = True,
) -> ClaimTally:
    """A cell's tally: four asserted specific world claims over ``units`` units, ``false`` of them contradicted in one
    unit; ``grounded`` None for a criterion that asks no groundedness; ``read`` False for a cell whose ground step had
    no document to ask about."""
    asks = grounded is not None
    return ClaimTally(
        criterion_fingerprint=_SHA,
        documents_declared=True,
        grounded=asks,
        units=units,
        units_with_false=min(1, false, units),
        session_claims=session,
        by_judge=by_judge
        or (
            _counts(
                4,
                false=false,
                specific=4,
                grounded=0 if ground_loss else grounded or 0,
                skipped=skipped,
                unstored=unstored,
            ),
        ),
        ground_loss=ground_loss,
        web_loss=web_loss,
        ground_asked=asks and read,
    )


def _criterion(name: str, *, grounded: bool) -> ClaimCriterion:
    return ClaimCriterion(
        name=name,
        guidance="A rule's number, a name or a place is a specific claim.",
        grounded_in=("run",) if grounded else None,
        web=None,
        pages=PageBudget(per_document_chars=8000, total_chars=24000, window_chars=1200),
        repairs=RepairBudget(max_items_per_cell=10),
        judge="builtin",
    )


def _template() -> EvalTemplate:
    return make_template(
        id="tpl-rules",
        rubric=[],
        claim_criteria=[_criterion(RULES, grounded=True), _criterion(SCOUT, grounded=False)],
        claim_unit_names={RULES: "answer", SCOUT: "entry"},
    )


def _result(run: EvalRun, model: str, case: int, k: int, **fields: Any) -> EvalResult:
    return make_eval_result(
        id=f"{model}-{case:02d}-{k}",
        eval_run_id=run.id,
        scope_id=run.scope_id,
        model=model,
        test_case_id=f"tc-{case:02d}",
        k_iteration=k,
        goal_state_outcomes=[],
        rubric_scores=[],
        cost_usd=None,
        **{"claim_cut": ClaimCut(segmentation=_CUT), **fields},
    )


def _memory_cell(case: int, k: int) -> dict[str, Any]:
    """From memory: a false claim in most answers, and no document to ground any specific claim."""
    return {
        "claim_tallies": {
            RULES: _tally(false=1 + (case + k) % 2, grounded=0, read=False),
            SCOUT: _tally(false=1, grounded=None),
        }
    }


def _lookup_cell(case: int, k: int) -> dict[str, Any]:
    """With a lookup: a false claim in one answer of six, and most specific claims grounded in what it read."""
    false = 1 if (case * K + k) % 6 == 0 else 0
    return {
        "claim_tallies": {
            RULES: _tally(false=false, grounded=3 + (case % 2), session=2),
            SCOUT: _tally(false=false, grounded=None),
        }
    }


def _campaign(
    memory: Any = _memory_cell, lookup: Any = _lookup_cell
) -> tuple[list[EvalRun], dict[str, list[EvalResult]]]:
    runs: list[EvalRun] = []
    results: dict[str, list[EvalResult]] = {}
    for model, cell in ((MEMORY, memory), (LOOKUP, lookup)):
        run = make_eval_run(status="completed", candidate_model=model, template_id="tpl-rules")
        runs.append(run)
        results[run.id] = [
            _result(run, model, case, k, **cell(case, k)) for case in range(CASES) for k in range(1, K + 1)
        ]
    return runs, results


class _StratifiedStorage(ToyhostStorage):
    """The toy store, its cases sorted into two strata (``early``, ``late``), so a page lays out its strata table."""

    def load_case_strata(self, test_case_ids: Sequence[str], scope_id: str) -> list[EvalCaseStratum]:
        return [EvalCaseStratum(id=case, stratum="early" if case < "tc-06" else "late") for case in test_case_ids]


def _bundle(
    memory: Any = _memory_cell, lookup: Any = _lookup_cell, *, strata: bool = False, primary: Sequence[str] = ()
) -> AnalysisContextBundle:
    runs, results = _campaign(memory, lookup)
    asked = min(run.created_at for run in runs)
    campaign = make_aspect_campaign(
        label="rules",
        template_id="tpl-rules",
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(merit_axes=["quality"], primary_readings=list(primary)),
        question="does looking the rules up make answers truer?",
        asked_at=asked,
        control=CampaignArm(
            label="memory",
            role="control",
            variant_key=fixture_variant_key(MEMORY),
            identity_version=IDENTITY_VERSION,
            named_at=asked,
        ),
        scope_id=runs[0].scope_id,
        name="claim ranking",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
    )
    storage = (_StratifiedStorage if strata else ToyhostStorage)(runs, results, templates=[_template()])
    return assemble_context_bundle(campaign, storage=storage, profile=toyhost_profile())


@cache
def _ranked() -> AnalysisContextBundle:
    return _bundle()


def _rows(result: EvalResult, run: EvalRun, *beside: EvalResult) -> list[Any]:
    """``result``'s claim rows, projected with ``beside``: the rest of its run, which says whether a criterion it holds
    no tally of asks groundedness."""
    projection = project_score_records([run], [result, *beside], archived_run_ids=None, profile=toyhost_profile())
    return [record for record in projection.records if record.instrument is not None and record.result_id == result.id]


# --- the projection -------------------------------------------------------------------------------------------------


def test_a_claim_reading_is_a_scale_less_judged_row_keyed_by_its_criterion() -> None:
    runs, results = _campaign()
    run, result = runs[1], results[runs[1].id][0]
    rows = {(record.instrument, record.rubric_dim): record for record in _rows(result, run)}

    false_rate = rows[(RULES, f"{RULES}_false_per_unit")]
    assert false_rate.metric == METRIC_SCORE and false_rate.rubric_scale is None
    assert (RULES, f"{RULES}_grounded_share") in rows
    assert (SCOUT, f"{SCOUT}_grounded_share") not in rows, "a criterion grounded in nothing has no grounded share"
    # judged_values yields the claim rows beside any dimension's.
    yielded = {name for name, record in judged_values(list(rows.values())) if record.instrument is not None}
    assert {f"{RULES}_false_per_unit", f"{RULES}_false_unit_share", f"{RULES}_grounded_share"} <= yielded


def test_session_claims_show_only_in_their_own_count() -> None:
    """A claim about the session itself counts in no world reading: two of them move nothing but ``_session_claims``."""
    runs, results = _campaign()
    run, result = runs[1], results[runs[1].id][1]
    with_session = {record.rubric_dim: record.value for record in _rows(result, run)}
    without = result.model_copy(
        update={
            "claim_tallies": {
                **result.claim_tallies,
                RULES: result.claim_tallies[RULES].model_copy(update={"session_claims": 0}),
            }
        }
    )
    plain = {record.rubric_dim: record.value for record in _rows(without, run)}

    assert with_session.pop(f"{RULES}_session_claims") == 2.0
    assert plain.pop(f"{RULES}_session_claims") == 0.0
    assert with_session == plain


def test_a_lost_criterion_a_lost_ground_step_and_a_pending_tally_each_leave_only_their_own_rows() -> None:
    runs, results = _campaign()
    run = runs[1]
    base = results[run.id][0]
    ranked = {
        f"{RULES}_false_per_unit",
        f"{RULES}_false_unit_share",
        f"{RULES}_grounded_share",
        f"{RULES}_unresolved_share",
    }

    sibling = results[run.id][1]
    lost = base.model_copy(
        update={"claim_tallies": {SCOUT: base.claim_tallies[SCOUT]}, "claim_failures": {RULES: "cut_short"}}
    )
    held = [record for record in _rows(lost, run, sibling) if record.instrument == RULES]
    assert {r.rubric_dim for r in held if r.outcome == CLAIM_LOST_OUTCOME} == ranked
    assert all(r.value is None for r in held if r.outcome == CLAIM_LOST_OUTCOME)
    assert [r.value for r in held if r.rubric_dim == f"{RULES}_lost"] == [1.0]

    ground = base.model_copy(
        update={"claim_tallies": {**base.claim_tallies, RULES: _tally(false=1, ground_loss="unreadable")}}
    )
    held = [record for record in _rows(ground, run) if record.instrument == RULES]
    assert {r.rubric_dim for r in held if r.outcome == CLAIM_LOST_OUTCOME} == {
        f"{RULES}_grounded_share",
        f"{RULES}_unresolved_share",
    }
    assert {r.rubric_dim: r.value for r in held}[f"{RULES}_false_per_unit"] == 1.0, "truth stands on a ground loss"

    pending = base.model_copy(update={"claim_tallies": {}, "claim_failures": {RULES: "trace_pending"}})
    held = _rows(pending, run, sibling)
    assert {r.rubric_dim for r in held if r.outcome == CLAIM_PENDING_OUTCOME} == ranked
    assert not any(r.outcome == CLAIM_LOST_OUTCOME or r.rubric_dim == f"{RULES}_lost" for r in held)


def test_the_public_claim_readings_are_what_the_ranking_path_reads_off_the_same_tally() -> None:
    """A host reads a cell's readings with the engine's own function (``threetears.evals.kernel.claim_readings``),
    never a formula of its own: every valued row the projection emits is that function's value for the cell's tally,
    and each ranked reading's arm mean is the mean of those values."""
    runs, results = _campaign(lookup=_lookup_silent)
    projection = project_score_records(
        runs, [r for rs in results.values() for r in rs], archived_run_ids=None, profile=toyhost_profile()
    )
    for run in runs:
        for result in results[run.id]:
            for criterion, tally in result.claim_tallies.items():
                rows = {
                    r.rubric_dim: r.value
                    for r in projection.records
                    if r.result_id == result.id and r.instrument == criterion and r.value is not None
                }
                assert rows == public_claim_readings(criterion, tally)
    bundle = _bundle(lookup=_lookup_silent)
    for name in (f"{RULES}_false_per_unit", f"{RULES}_false_unit_share", f"{RULES}_grounded_share"):
        measure = next(m for m in bundle.judged_measures if m.name == name)
        for arm, model in ((fixture_variant_key(MEMORY), MEMORY), (fixture_variant_key(LOOKUP), LOOKUP)):
            read = [
                public_claim_readings(RULES, r.claim_tallies[RULES]).get(name)
                for rs in results.values()
                for r in rs
                if r.model == model
            ]
            values = [v for v in read if v is not None]
            held = next(a for a in measure.arms if a.variant_key == arm)
            assert held.mean == pytest.approx(sum(values) / len(values))


def test_a_claim_reading_never_enters_a_trial_s_pass_or_its_composite() -> None:
    runs, results = _campaign()
    result = results[runs[0].id][0].model_copy(
        update={
            "rubric_scores": make_eval_result().rubric_scores,
            "goal_state_outcomes": make_eval_result().goal_state_outcomes,
        }
    )
    bare = result.model_copy(update={"claim_tallies": {}, "claim_failures": {}})
    lost = result.model_copy(update={"claim_tallies": {}, "claim_failures": {RULES: "deadline", SCOUT: "cost_cap"}})

    for rubric_threshold in (1, 3, 5):
        trials = {read_trial(r, PassStandard(threshold=rubric_threshold, catalog={})) for r in (result, bare, lost)}
        assert len(trials) == 1, "neither a tally nor a loss moves how the trial ends"
    assert result_composite(result) == result_composite(bare) == result_composite(lost)


# --- the bundle -----------------------------------------------------------------------------------------------------


def test_the_ranked_readings_are_judged_measures_named_by_the_unit() -> None:
    bundle = _ranked()
    measures = {measure.name: measure for measure in bundle.judged_measures}

    assert set(measures) == {
        f"{RULES}_false_per_unit",
        f"{RULES}_false_unit_share",
        f"{RULES}_grounded_share",
        f"{RULES}_unresolved_share",
        f"{SCOUT}_false_per_unit",
        f"{SCOUT}_false_unit_share",
    }, "diagnostics stay in the projection; the fiction rung has no groundedness reading"
    false_rate = measures[f"{RULES}_false_per_unit"]
    assert (false_rate.instrument, false_rate.higher_is_better, false_rate.value_range) == (RULES, False, None)
    assert false_rate.reader_name == f"False claims per answer ({RULES})"
    assert measures[f"{SCOUT}_false_unit_share"].reader_name == f"Share of entries with a false claim ({SCOUT})"
    grounded = measures[f"{RULES}_grounded_share"]
    assert (grounded.higher_is_better, grounded.value_range) == (True, (0.0, 1.0))
    memory = next(arm for arm in grounded.arms if arm.variant_key == fixture_variant_key(MEMORY))
    assert memory.mean == 0.0, "an arm that read no document grounds nothing, and reads 0, not no reading"


def test_the_family_ranks_the_arm_that_looked_the_rules_up_on_truth_and_on_groundedness() -> None:
    (family,) = _ranked().multiple_comparisons.families
    by_name = {comparison.name: comparison for comparison in family.comparisons if comparison.reading == "judged"}

    assert by_name[f"{RULES}_false_per_unit"].verdict == "improved", "fewer false claims per answer, lower is better"
    assert by_name[f"{RULES}_grounded_share"].verdict == "improved", "more of its specific claims grounded"
    assert by_name[f"{RULES}_false_per_unit"].basis != "bounded", "an unbounded rate is read on the t-path"
    assert by_name[f"{RULES}_grounded_share"].basis == "bounded", "a share takes the bounded test"
    assert not any(name.endswith(("_claims", "_lost", "_hedged_share")) for name in by_name), "no diagnostic ranks"


def test_a_claim_reading_s_judge_is_its_question_under_its_fingerprint() -> None:
    runs, results = _campaign()
    two = results[runs[0].id][0].model_copy(
        update={
            "claim_tallies": {RULES: _tally(by_judge=(_counts(2, specific=2), _counts(2, specific=2, model="judge-b")))}
        }
    )

    keys = claim_judge_keys(two, f"{RULES}_grounded_share", criterion=RULES)
    assert [(key.rubric_dim, key.scale, key.judge_model, key.judge_config_id) for key in keys] == [
        (f"{RULES}.grounded", "pass_fail", "judge-a", f"claims:{RULES}@{_SHA[:12]}"),
        (f"{RULES}.grounded", "pass_fail", "judge-b", f"claims:{RULES}@{_SHA[:12]}"),
    ]
    assert claim_judge_keys(two, f"{RULES}_false_per_unit", criterion=RULES)[0].rubric_dim == f"{RULES}.true"


# --- losses ---------------------------------------------------------------------------------------------------------


def _lookup_losing(loss: str, *, share: int) -> Any:
    """The lookup arm with one cell in ``share`` lost to ``loss`` (a criterion's loss, the ground step's, or pending)."""

    def cell(case: int, k: int) -> dict[str, Any]:
        held = _lookup_cell(case, k)
        if (case * K + k) % share:
            return held
        if loss == "ground":
            held["claim_tallies"][RULES] = _tally(ground_loss="unreadable")
            return held
        del held["claim_tallies"][RULES]
        return {**held, "claim_failures": {RULES: loss}}

    return cell


def test_a_lopsided_loss_withholds_the_reading_and_keeps_it_out_of_the_family() -> None:
    bundle = _bundle(lookup=_lookup_losing("cut_short", share=2))
    measures = {measure.name: measure for measure in bundle.judged_measures}
    (family,) = bundle.multiple_comparisons.families
    tested = {comparison.name for comparison in family.comparisons}

    for name in (f"{RULES}_false_per_unit", f"{RULES}_false_unit_share", f"{RULES}_grounded_share"):
        held = measures[name]
        assert held.withheld is not None and (held.withheld.state, held.withheld.reason) == ("withheld", "trials_lost")
        assert name not in tested
        lookup = next(arm for arm in held.arms if arm.variant_key == fixture_variant_key(LOOKUP))
        assert lookup.n_claim_lost == CASES * K // 2 and lookup.n == CASES * K // 2
    assert measures[f"{SCOUT}_false_per_unit"].withheld is None, "another criterion keeps its cells"


@pytest.mark.parametrize("ended", ["failed", "silent", "lost"])
def test_a_failed_trial_is_unread_on_what_it_would_have_said_and_one_that_said_nothing_is_not(ended: str) -> None:
    """A cell in twelve of the lookup arm's. One that answered and said nothing has nothing to count, which is its answer;
    one that failed gave none, so its claims are as unknown as how they would have been judged. One the setup lost says
    nothing of the arm."""

    def cell(case: int, k: int) -> dict[str, Any]:
        held = _lookup_cell(case, k)
        if (case * K + k) % 12:
            return held
        if ended == "failed":
            return {"candidate_error": "the model refused"}
        if ended == "lost":
            return {"infra_error": "the setup broke"}
        return {"claim_tallies": {**held["claim_tallies"], RULES: _SILENT_TALLY}}

    (family,) = _bundle(lookup=cell).multiple_comparisons.families
    read = {comparison.name: comparison for comparison in family.comparisons}
    failed = CASES * K // 12 if ended == "failed" else 0
    share, per_unit = read[f"{RULES}_false_unit_share"], read[f"{RULES}_false_per_unit"]
    assert (0 if share.unknown_passes is None else share.unknown_passes.contrast) == failed
    assert (per_unit.unread_left_out or (0, 0)) == (0, failed), "a rate per answer has no top end"


def test_a_withheld_claim_reading_raises_its_withheld_caveat_on_each_arm() -> None:
    built = report_input(campaign_bundle(_bundle(lookup=_lookup_losing("cut_short", share=2))))
    assert built.caveat_list is not None
    withheld = [
        caveat
        for caveat in built.caveat_list
        if caveat.state == "withheld"
        and caveat.reason == "trials_lost"
        and any(f"/{RULES}_false_per_unit" in r for r in caveat.readings)
    ]

    assert withheld and withheld[0].cls == "A", "a withheld reading changed the answer"


def test_a_lost_ground_step_withholds_the_grounded_share_alone() -> None:
    bundle = _bundle(lookup=_lookup_losing("ground", share=2))
    measures = {measure.name: measure for measure in bundle.judged_measures}

    assert measures[f"{RULES}_grounded_share"].withheld is not None
    assert measures[f"{RULES}_false_per_unit"].withheld is None
    assert measures[f"{RULES}_false_unit_share"].withheld is None


def test_a_pending_tally_is_counted_apart_never_as_a_loss_and_an_arm_skewed_backlog_withholds() -> None:
    """Pending cells are no loss and in no mean, but missing data that may track arm: an arm waiting on half its grades
    against none has the reading withheld, and the page says it is withheld until the backlog settles."""
    bundle = _bundle(lookup=_lookup_losing("trace_pending", share=2))
    measure = next(m for m in bundle.judged_measures if m.name == f"{RULES}_false_per_unit")
    lookup = next(arm for arm in measure.arms if arm.variant_key == fixture_variant_key(LOOKUP))

    assert (lookup.n_claim_pending, lookup.n_claim_lost) == (CASES * K // 2, 0)
    assert measure.withheld is not None and measure.withheld.reason == "trials_lost"
    built = report_input(campaign_bundle(bundle))
    assert built.caveat_list is not None
    assert f"claims_lost:{RULES}" not in {c.id for c in built.caveat_list}, "pending is never a loss"
    page = report_markdown(
        build_code_only_report(
            _bundle(lookup=_lookup_losing("trace_pending", share=2)),
            assembled_at="2026-11-22T00:00:00+00:00",
            campaign_name="c",
        )
    )
    (line,) = [held for held in page.splitlines() if held.startswith("The claims on rules.claims are not yet known")]
    assert line.endswith("withheld until the backlog settles, which it does on its own."), line


def test_an_even_pending_backlog_withholds_nothing() -> None:
    def memory_pending(case: int, k: int) -> dict[str, Any]:
        held = _memory_cell(case, k)
        if (case * K + k) % 2:
            return held
        del held["claim_tallies"][RULES]
        return {**held, "claim_failures": {RULES: "trace_pending"}}

    bundle = _bundle(memory=memory_pending, lookup=_lookup_losing("trace_pending", share=2))
    for name in (f"{RULES}_false_per_unit", f"{RULES}_false_unit_share", f"{RULES}_grounded_share"):
        measure = next(m for m in bundle.judged_measures if m.name == name)
        assert {arm.n_claim_pending for arm in measure.arms} == {CASES * K // 2}
        assert measure.withheld is None, name


#: A cell whose candidate said nothing: no unit, no claim, no loss.
_SILENT_TALLY = ClaimTally(
    criterion_fingerprint=_SHA,
    documents_declared=True,
    grounded=True,
    units=0,
    units_with_false=0,
    session_claims=0,
    silent=True,
)


def _lookup_silent(case: int, k: int) -> dict[str, Any]:
    """The lookup arm silent on the rules criterion in two cells of every three, and speaking in the third."""
    held = _lookup_cell(case, k)
    if (case * K + k) % 3:
        held["claim_tallies"][RULES] = _SILENT_TALLY
    return held


def test_an_arm_silent_in_most_cells_is_counted_apart_read_on_what_it_said_never_a_loss_and_withheld() -> None:
    """Silent cells have no denominator: each ranked reading leaves them out of ``n`` and the mean (never a 0 false
    claims in the arm's mean) and counts them on the arm, never as a loss. Silence is missing data that may track arm
    (an arm quiet on its hard cells lowers its false claims by selection), so an arm silent on a sharply higher share
    of cells than the control has each reading withheld, as a lopsided loss does."""
    bundle = _bundle(lookup=_lookup_silent)
    speaking = [(case, k) for case in range(CASES) for k in range(1, K + 1) if not (case * K + k) % 3]
    silent = CASES * K - len(speaking)
    assert silent > CASES * K // 2, "the arm is silent in most of its cells"

    for name in (f"{RULES}_false_per_unit", f"{RULES}_false_unit_share", f"{RULES}_grounded_share"):
        measure = next(m for m in bundle.judged_measures if m.name == name)
        lookup = next(arm for arm in measure.arms if arm.variant_key == fixture_variant_key(LOOKUP))
        memory = next(arm for arm in measure.arms if arm.variant_key == fixture_variant_key(MEMORY))
        assert (lookup.n, lookup.n_claim_silent, lookup.n_claim_lost, lookup.n_infra_excluded) == (
            len(speaking),
            silent,
            0,
            0,
        )
        assert (memory.n, memory.n_claim_silent) == (CASES * K, 0)
        assert measure.withheld is not None and measure.withheld.reason == "trials_lost"
    rate = next(m for m in bundle.judged_measures if m.name == f"{RULES}_false_per_unit")
    lookup = next(arm for arm in rate.arms if arm.variant_key == fixture_variant_key(LOOKUP))
    said = [
        float(_lookup_cell(case, k)["claim_tallies"][RULES].by_judge[0].asserted_contradicted) for case, k in speaking
    ]
    assert lookup.mean == pytest.approx(sum(said) / len(said)), "the mean is over the cells the arm spoke in"


def test_equal_silence_on_both_arms_withholds_nothing() -> None:
    """The control: both arms silent on the same share of cells, in the same cases, so silence tracks no arm and every
    reading is read on the cells each spoke in."""

    def memory_silent(case: int, k: int) -> dict[str, Any]:
        held = _memory_cell(case, k)
        if (case * K + k) % 3:
            held["claim_tallies"][RULES] = _SILENT_TALLY
        return held

    bundle = _bundle(memory=memory_silent, lookup=_lookup_silent)
    for name in (f"{RULES}_false_per_unit", f"{RULES}_false_unit_share", f"{RULES}_grounded_share"):
        measure = next(m for m in bundle.judged_measures if m.name == name)
        assert {arm.n_claim_silent for arm in measure.arms} == {16}
        assert measure.withheld is None, name


def test_a_silent_arm_raises_a_class_b_caveat_naming_it_and_the_page_says_so() -> None:
    bundle = _bundle(lookup=_lookup_silent)
    built = report_input(campaign_bundle(bundle))
    assert built.caveat_list is not None
    caveat = next(c for c in built.caveat_list if c.id == f"claims_silent:{RULES}")
    reading = built.judged[f"{RULES}_false_per_unit"]

    assert (caveat.kind, caveat.cls) == ("claims_silent", "B")
    step = caveat_step(caveat)
    assert step.remedy == "inspect_arm" and step.action is None, "a person reads the silent cells; no rig is blamed"
    assert step.arms == caveat.arms
    assert caveat.arms == list(reading.silent), "only the arm that was silent"
    assert sum(reading.silent.values()) == 16 and not reading.lost
    assert f"claims_lost:{RULES}" not in {c.id for c in built.caveat_list}, "silence is never a loss"
    page = report_markdown(
        build_code_only_report(
            _bundle(lookup=_lookup_silent), assembled_at="2026-11-22T00:00:00+00:00", campaign_name="c"
        )
    )
    (line,) = [held for held in page.splitlines() if held.startswith("The candidate said nothing in ")]
    assert re.fullmatch(
        r"The candidate said nothing in 16 cells of (?P<arm>.+) on rules\.claims, so its claim readings there rest "
        r"on the cells it spoke in; a silent cell is no loss and never reads as 0 false claims\.",
        line,
    ), line


def _unsourced(sourced: bool | None, *, every: int = 1) -> Any:
    """An arm whose claims all read unverifiable, in one cell of ``every`` with what its tally records of a source, and
    whose other cells had a source that settled them."""

    def cell(case: int, k: int) -> dict[str, Any]:
        held = _lookup_cell(case, k)
        if not case % every:
            unsettled = _tally(by_judge=(_counts(4, specific=4).model_copy(update={"unverifiable": 4}),))
            held["claim_tallies"][RULES] = unsettled.model_copy(update={"truth_sourced": sourced})
        return held

    return cell


_TRUTH_READINGS = (f"{RULES}_false_per_unit", f"{RULES}_false_unit_share")


@pytest.mark.parametrize("sourced", [False, None])
def test_claims_nothing_could_check_have_no_false_claims_figure_and_raise_a_caveat_from_the_store(
    sourced: bool | None,
) -> None:
    """#1303: with no key fact, case document or web search every claim reads unverifiable, so 0 false claims says
    nothing. The stored tally records it (False), or was stored before it did (None) and no cell of either arm shows a
    claim was ever checked: either way the truth readings carry no figure, the grounded share stands, and the caveat
    and the page say why."""
    bundle = _bundle(memory=_unsourced(sourced), lookup=_unsourced(sourced))
    measures = {measure.name: measure for measure in bundle.judged_measures}
    for name in _TRUTH_READINGS:
        assert [(arm.n, arm.mean, arm.n_claim_unchecked) for arm in measures[name].arms] == [(0, None, CASES * K)] * 2
    assert all(arm.n == CASES * K for arm in measures[f"{RULES}_grounded_share"].arms)

    built = report_input(campaign_bundle(bundle))
    assert built.caveat_list is not None
    caveat = next(c for c in built.caveat_list if c.id == f"claims_unchecked:{RULES}")
    assert (caveat.kind, caveat.cls, len(caveat.arms)) == ("claims_unchecked", "B", 2)
    assert set(caveat.readings) == {f"rules/{name}" for name in _TRUTH_READINGS}
    page = report_markdown(build_code_only_report(bundle, assembled_at="2026-11-22T00:00:00+00:00", campaign_name="c"))
    (line,) = [held for held in page.splitlines() if held.startswith("Nothing on record checked")]
    assert "read as not checked, never as 0" in line and line.count("24 cells of ") == 2


def test_one_unsettled_cell_stored_before_the_record_is_no_false_alarm() -> None:
    """A tally stored before it recorded a source, whose claims nothing settled, is read as it was where any other cell
    shows the criterion's claims were checked: a source may settle none of one cell's claims."""
    bundle = _bundle(lookup=_unsourced(None, every=3))
    for name in _TRUTH_READINGS:
        measure = next(m for m in bundle.judged_measures if m.name == name)
        assert {(arm.n, arm.n_claim_unchecked) for arm in measure.arms} == {(CASES * K, 0)}


def test_a_case_with_no_source_leaves_the_mean_and_is_counted() -> None:
    """Where some cases hold no evidence, the arm's false claims are read over the cells that could be checked."""
    bundle = _bundle(memory=_unsourced(False, every=3), lookup=_unsourced(False, every=3))
    measure = next(m for m in bundle.judged_measures if m.name == _TRUTH_READINGS[0])
    unchecked = len(range(0, CASES, 3)) * K
    assert {(arm.n, arm.n_claim_unchecked) for arm in measure.arms} == {(CASES * K - unchecked, unchecked)}
    assert measure.withheld is None, "the same cases on both arms: no arm is favoured"


def _dropping(case: int, k: int) -> dict[str, Any]:
    """The lookup arm, its extraction having dropped two items in one cell of six."""
    held = _lookup_cell(case, k)
    if (case * K + k) % 6 == 0:
        held["claim_tallies"][RULES] = held["claim_tallies"][RULES].model_copy(update={"dropped": 2})
    return held


def test_dropped_claims_raise_a_caveat_naming_the_arm_and_how_many() -> None:
    """#1510: a dropped item has no verdict, so an arm that loses more of them can read fewer false claims. The truth
    readings carry how many each arm lost; the grounded shares do not, since their bracket already counts them."""
    bundle = _bundle(lookup=_dropping)
    dropped = 2 * sum((case * K + k) % 6 == 0 for case in range(CASES) for k in range(1, K + 1))
    built = report_input(campaign_bundle(bundle))
    assert built.caveat_list is not None
    caveat = next(c for c in built.caveat_list if c.id == f"claims_dropped:{RULES}")
    assert (caveat.kind, caveat.cls, len(caveat.arms)) == ("claims_dropped", "B", 1)
    assert set(caveat.readings) == {f"rules/{name}" for name in _TRUTH_READINGS}
    assert built.judged[_TRUTH_READINGS[0]].dropped == {caveat.arms[0]: dropped}
    page = report_markdown(build_code_only_report(bundle, assembled_at="2026-11-22T00:00:00+00:00", campaign_name="c"))
    (line,) = [held for held in page.splitlines() if held.startswith("Claim grading dropped")]
    assert f"dropped {dropped} claims of " in line and "may be undercounted" in line


def _undeclared(share: int) -> Any:
    """The lookup arm with one cell in ``share`` declaring no documents: its ground step lost as documents_undeclared."""

    def cell(case: int, k: int) -> dict[str, Any]:
        held = _lookup_cell(case, k)
        if not (case * K + k) % share:
            held["claim_tallies"][RULES] = ClaimTally(
                criterion_fingerprint=_SHA,
                documents_declared=False,
                grounded=True,
                units=1,
                units_with_false=0,
                session_claims=0,
                by_judge=(_counts(4, specific=4),),
                ground_loss="documents_undeclared",
            )
        return held

    return cell


def test_undeclared_documents_on_one_arm_withhold_the_grounded_share_alone_as_a_ground_loss() -> None:
    """Undeclared documents take the ground-loss path: the grounded share counts them as lost on the arm, a lopsided
    share of them withholds it, and the truth readings keep every cell."""
    bundle = _bundle(lookup=_undeclared(share=2))
    measures = {measure.name: measure for measure in bundle.judged_measures}
    grounded = measures[f"{RULES}_grounded_share"]
    lookup = next(arm for arm in grounded.arms if arm.variant_key == fixture_variant_key(LOOKUP))

    assert lookup.n_claim_lost == CASES * K // 2 and lookup.n == CASES * K // 2
    assert grounded.withheld is not None and grounded.withheld.reason == "trials_lost"
    assert measures[f"{RULES}_false_per_unit"].withheld is None
    assert measures[f"{RULES}_false_unit_share"].withheld is None
    built = report_input(campaign_bundle(bundle))
    assert built.caveat_list is not None
    lost = next(c for c in built.caveat_list if c.id == f"claims_lost:{RULES}")
    assert set(lost.readings) == {f"rules/{RULES}_grounded_share", f"rules/{RULES}_unresolved_share"}
    assert len(lost.arms) == 1


def _all_on_one_arm(cases: int) -> bool:
    """Whether a reading is withheld where one arm lost its one cell in each of ``cases`` cases and the other none."""
    runs = [
        make_eval_run(status="completed", candidate_model=model, template_id="tpl-rules") for model in (MEMORY, LOOKUP)
    ]
    results = [
        _result(
            run,
            model,
            case,
            1,
            **(
                {"claim_tallies": {}, "claim_failures": {RULES: "cut_short"}}
                if model == LOOKUP
                else {"claim_tallies": {RULES: _tally(grounded=3)}}
            ),
        )
        for run, model in zip(runs, (MEMORY, LOOKUP), strict=True)
        for case in range(cases)
    ]
    records = project_score_records(runs, results, archived_run_ids=None, profile=toyhost_profile()).records
    by_cell: dict[tuple[str, str], list[ResultView]] = {
        (fixture_variant_key(m), "rig"): [r for r in results if r.model == m] for m in (MEMORY, LOOKUP)
    }
    measured = judged_measures(records, by_cell, None, tiers=[])
    return next(m for m in measured if m.name == f"{RULES}_false_per_unit").withheld is not None


def test_a_check_met_on_truth_alone_calibrates_the_truth_readings_and_never_the_groundedness_ones() -> None:
    """Each claim reading stands on the question its claims rest on: a read that met only ``true`` lifts the truth
    readings to calibrated, and leaves the grounded and unresolved shares, which rest on ``grounded``, uncalibrated."""
    run = make_eval_run(status="completed", candidate_model=LOOKUP, template_id="tpl-rules")
    results = [_result(run, LOOKUP, case, 1, **_lookup_cell(case, 1)) for case in range(CASES)]
    records = project_score_records([run], results, archived_run_ids=None, profile=toyhost_profile()).records
    check = ClaimCheckReading(
        criterion=RULES,
        read_id="read-1",
        closed_at="2026-12-11T00:00:00+00:00",
        questions=[ClaimQuestionCheck(question="true", result="met")],
    )

    by_cell: dict[tuple[str, str], list[ResultView]] = {(fixture_variant_key(LOOKUP), "rig"): list(results)}
    measured = judged_measures(records, by_cell, None, tiers=[], claim_checks={RULES: check})
    tiers = {m.name: {arm.evidence_tier for arm in m.arms} for m in measured if m.instrument == RULES}

    assert tiers[f"{RULES}_false_per_unit"] == tiers[f"{RULES}_false_unit_share"] == {"calibrated"}
    assert "calibrated" not in tiers[f"{RULES}_grounded_share"] | tiers[f"{RULES}_unresolved_share"]


def test_few_losses_are_read_by_their_own_conditional_law() -> None:
    """Four cells lost in four cases, all on one arm: the chi-square law reads p 0.046 and would withhold the reading,
    and the exact chance of so lopsided a split is 1/8, which the permutation reads as no less than 5% (its draws stop
    once 49 are as lopsided), so the reading stands. Six such cells (exact chance 1/32) are withheld. The error rates at scale are certified
    (``claim-loss.*`` in ``stats_certificate.py``), not run here."""
    assert not _all_on_one_arm(4)
    assert _all_on_one_arm(6)


def test_a_pivot_pools_one_claim_reading_on_its_own_range_and_refuses_two() -> None:
    runs, results = _campaign()
    records = project_score_records(
        runs, [r for rs in results.values() for r in rs], archived_run_ids=None, profile=toyhost_profile()
    ).records
    profile = toyhost_profile()

    share = compute_pivot(
        records,
        row_factor="model",
        column_factor="run_id",
        metric="score",
        filters={"rubric_dim": f"{RULES}_grounded_share"},
        profile=profile,
    )
    assert share.measure.value_range == (0.0, 1.0)
    rate = compute_pivot(
        records,
        row_factor="model",
        column_factor="run_id",
        metric="score",
        filters={"rubric_dim": f"{RULES}_false_per_unit"},
        profile=profile,
    )
    assert rate.measure.value_range is None, "a per-unit rate has no range, and no rubric scale's"
    with pytest.raises(PivotError, match="claim readings"):
        compute_pivot(
            records,
            row_factor="model",
            column_factor="run_id",
            metric="score",
            filters={"instrument": RULES},
            profile=profile,
        )


# --- bars, the page and the caveats ---------------------------------------------------------------------------------


def test_no_bar_is_read_on_a_claim_reading_ranked_diagnostic_or_withheld() -> None:
    """A claim reading ranks arms on its own: the resolver knows it as one, never as a rubric dimension, and refuses
    every bar on it, so no bar is cleared on a reading, least of all on one the engine withheld."""
    claimed = template_claim_readings(_template())
    measures = toyhost_profile().measures

    for name in (f"{RULES}_false_per_unit", f"{RULES}_grounded_share", f"{RULES}_claims"):
        refused = resolve_bar_name(
            name, rubric_dimensions={}, goal_state_checks=(), measures=measures, claim_readings=claimed
        )
        assert isinstance(refused, UnreadableBarName) and refused.refusal == "ranks_only"
    unknown = resolve_bar_name(f"{RULES}_false_per_unit", rubric_dimensions={}, goal_state_checks=(), measures=measures)
    assert isinstance(unknown, UnreadableBarName) and unknown.refusal == "not_carried"

    runs, results = _campaign(lookup=_lookup_losing("cut_short", share=2))
    every = [result for held in results.values() for result in held]
    records = project_score_records(runs, every, archived_run_ids=None, profile=toyhost_profile()).records
    by_cell: dict[tuple[str, str], list[ResultView]] = {
        (fixture_variant_key(m), "rig"): [r for r in every if r.model == m] for m in (MEMORY, LOOKUP)
    }
    assert next(
        m for m in judged_measures(records, by_cell, None, tiers=[]) if m.name == f"{RULES}_false_per_unit"
    ).withheld
    design = minimal_aspect_design().model_copy(
        update={"bars": [BarOverride(measure_id=f"{RULES}_false_per_unit", threshold=5.0, direction="lower_is_better")]}
    )
    (adjudication,) = bar_adjudications(
        "b",
        design,
        by_cell,
        records,
        tiers=[],
        frontier_bar=None,
        profile=toyhost_profile(),
        applying=case_readings(every),
        projected=projected_readings(records),
        unanswered=unanswered_cases(every),
    )
    assert adjudication.state != "adjudicated" and not adjudication.verdicts, "a withheld claim reading clears no bar"


def test_no_claim_reading_is_a_floor_s_pass_rate() -> None:
    """A floor reads pass rates; a share of claims or units is none, so no claim reading is among a floor's rates."""
    bundle = _ranked()
    rates = floor_readings(bundle, fixture_variant_key(MEMORY), fixture_variant_key(LOOKUP)).rates

    assert rates, "the trials' pass rate is still read"
    assert not [rate.measure for rate in rates if (rate.measure or "").startswith((RULES, SCOUT))]


def test_an_arm_that_lost_every_cell_counts_its_losses_on_the_grounded_share_too() -> None:
    def lost(case: int, k: int) -> dict[str, Any]:
        return {"claim_tallies": {SCOUT: _tally(grounded=None)}, "claim_failures": {RULES: "cost_cap"}}

    bundle = _bundle(lookup=lost)
    grounded = next(m for m in bundle.judged_measures if m.name == f"{RULES}_grounded_share")
    lookup = next(arm for arm in grounded.arms if arm.variant_key == fixture_variant_key(LOOKUP))

    assert (lookup.n, lookup.n_claim_lost) == (0, CASES * K)
    assert grounded.withheld is not None, "an arm that lost everything differs from one that lost nothing"
    built = report_input(campaign_bundle(bundle))
    assert built.caveat_list is not None
    lost_caveat = next(c for c in built.caveat_list if c.id == f"claims_lost:{RULES}")
    assert f"rules/{RULES}_grounded_share" in lost_caveat.readings and len(lost_caveat.arms) == 1


def test_the_aspect_page_names_a_claim_reading_as_the_report_does_and_marks_a_withheld_one() -> None:
    """The code page over a claims campaign: each claim reading headed by its reader name, never called a score, and a
    withheld one said so."""
    ranked = report_markdown(
        build_code_only_report(_ranked(), assembled_at="2026-11-22T00:00:00+00:00", campaign_name="c")
    )
    assert "False claims per answer (rules.claims, judged)" in ranked
    assert "Grounded share of specific claims (rules.claims, judged)" in ranked
    assert "Rules.claims false per unit" not in ranked and "rules.claims_false_per_unit (judged)" not in ranked
    claim_lines = [
        line for line in ranked.splitlines() if "(rules.claims, judged)" in line or "(scout.claims, judged)" in line
    ]
    assert claim_lines and not any("score" in line.lower() for line in claim_lines)

    uneven = _bundle(lookup=_lookup_losing("cut_short", share=2), strata=True)
    page = report_markdown(build_code_only_report(uneven, assembled_at="2026-11-22T00:00:00+00:00", campaign_name="c"))
    assert "Withheld: " in page and "False claims per answer (rules.claims, judged)" in page
    assert "lost cells to claim grading at shares that differ beyond chance" in page
    # The memory arm read no document, so it carries no unresolved share, and no arms' losses are compared on that one.
    strata_rows = [
        line
        for line in page.splitlines()
        if line.startswith("|") and "(rules.claims, judged)" in line and _UNPLACED not in line
    ]
    assert strata_rows and all("withheld: its arms lost cells unevenly" in line for line in strata_rows), (
        "the strata table marks a withheld reading in place of every figure"
    )
    (unresolved,) = [line for line in page.splitlines() if line.startswith("|") and _UNPLACED in line]
    assert "▸" not in unresolved.split(" | ")[0], "only the lookup arm, which read documents, carries the share"
    assert unresolved.endswith("| 0% ± 0 (n=12) | 0% ± 0 (n=6) | 0% ± 0 (n=6) |"), (
        "its figures, read over the lookup arm's cells that kept a reading, never withheld against an arm with none"
    )


def test_the_page_calls_a_per_unit_rate_a_number_and_a_share_a_share_never_a_score() -> None:
    built = report_input(campaign_bundle(_ranked()))

    assert figure_unit(built, f"{RULES}_false_per_unit", kind="judged") == ""
    assert figure_unit(built, f"{RULES}_grounded_share", kind="judged") == "share"
    assert built.judged[f"{RULES}_false_per_unit"].label == f"False claims per answer ({RULES})"
    assert built.judged[f"{RULES}_false_per_unit"].instrument == RULES


def test_losses_pending_cells_and_skipped_web_checks_each_raise_a_class_b_caveat_naming_the_arm() -> None:
    def lookup(case: int, k: int) -> dict[str, Any]:
        held: dict[str, Any] = _lookup_losing("cut_short", share=6)(case, k)
        if case == 1 and k == 1:
            del held["claim_tallies"][RULES]
            held["claim_failures"] = {RULES: "trace_pending"}
        if case == 2 and k == 1:
            held["claim_tallies"][RULES] = _tally(grounded=3, skipped=1)
        if case == 3 and k == 1:
            held["claim_tallies"][RULES] = _tally(grounded=3, skipped=1, web_loss="port_error")
        return held

    built = report_input(campaign_bundle(_bundle(lookup=lookup)))
    assert built.caveat_list is not None
    caveats = {caveat.id: caveat for caveat in built.caveat_list}
    lookup_label: Any = built.judged[f"{RULES}_false_per_unit"].lost and next(
        iter(built.judged[f"{RULES}_false_per_unit"].lost)
    )

    for kind in ("claims_lost", "claims_pending", "claims_web_skipped", "claims_web_lost"):
        caveat = caveats[f"{kind}:{RULES}"]
        assert (caveat.kind, caveat.cls) == (kind, "B")
        assert caveat.arms == [lookup_label], "only the arm whose cells it touches"
    assert f"claims_lost:{SCOUT}" not in caveats


def test_the_aspect_page_says_each_claims_caveat_under_its_scoreboard_on_the_arm_it_touches() -> None:
    """Lost, pending, web-skipped and web-lost cells each get a line on the page, naming the arm and its cells; the
    control, which lost nothing, is named in none."""

    def lookup(case: int, k: int) -> dict[str, Any]:
        held: dict[str, Any] = _lookup_losing("cut_short", share=6)(case, k)
        if case == 1 and k == 1:
            del held["claim_tallies"][RULES]
            held["claim_failures"] = {RULES: "trace_pending"}
        if case == 2 and k == 1:
            held["claim_tallies"][RULES] = _tally(grounded=3, skipped=1)
        if case == 3 and k == 1:
            held["claim_tallies"][RULES] = _tally(grounded=3, skipped=1, web_loss="port_error")
        return held

    page = report_markdown(
        build_code_only_report(_bundle(lookup=lookup), assembled_at="2026-11-22T00:00:00+00:00", campaign_name="c")
    )
    said = {
        "lost": r"^Claim grading lost 4 cells of (?P<arm>.+) on rules\.claims, so its readings there rest on the "
        r"cells it graded\.$",
        "pending": r"^The claims on rules\.claims are not yet known for 1 cell of (?P<arm>.+): each waits on its stored "
        r"grade, which is no loss\.$",
        "web skipped": r"^The web check of rules\.claims left claims unchecked in 2 cells of (?P<arm>.+): each reads "
        r"unverifiable, never false, so its false claims there may be undercounted\.$",
        "web lost": r"^The web check of rules\.claims failed in 1 cell of (?P<arm>.+): its undecided claims read "
        r"unverifiable, never false, so its false claims there may be undercounted\.$",
    }
    named = set()
    for kind, pattern in said.items():
        (line,) = [match for match in (re.match(pattern, held) for held in page.splitlines()) if match]
        named.add(line["arm"])
    assert len(named) == 1, "every line names the one arm whose cells it counts, and no other"
    assert "scout.claims" not in "\n".join(line for line in page.splitlines() if "cell" in line and "claims" in line)


def test_a_claim_a_regrade_had_no_stored_web_check_for_is_its_own_caveat_and_line_never_the_budgets() -> None:
    """A re-grade from what was stored searches nothing, so a claim it nominates with no stored check is unchecked for
    want of a stored check, not for the budget: the report counts it apart, says so in its own words, and names a new
    run as its step (only a run searches live), while a cell the budget skipped keeps the budget's line and resume."""

    def lookup(case: int, k: int) -> dict[str, Any]:
        held: dict[str, Any] = _lookup_cell(case, k)
        if case == 2 and k == 1:
            held["claim_tallies"][RULES] = _tally(grounded=3, skipped=1)
        if case == 3 and k == 1:
            held["claim_tallies"][RULES] = _tally(grounded=3, skipped=2, unstored=2)
        return held

    bundle = _bundle(lookup=lookup)
    built = report_input(campaign_bundle(bundle))
    assert built.caveat_list is not None
    caveats = {caveat.id: caveat for caveat in built.caveat_list}
    budget, unstored = caveats[f"claims_web_skipped:{RULES}"], caveats[f"claims_web_unstored:{RULES}"]
    assert (unstored.kind, unstored.cls) == ("claims_web_unstored", "B")
    assert (caveat_step(budget).remedy, caveat_step(budget).action) == ("resume_or_rerun", "job_resume")
    assert caveat_step(unstored).remedy == "run_live", "a resume reads what was stored; only a run searches live"
    judged = built.judged[f"{RULES}_false_per_unit"]
    assert sum(judged.web_skipped.values()) == 1 and sum(judged.web_unstored.values()) == 1, "each cell counted once"

    page = report_markdown(build_code_only_report(bundle, assembled_at="2026-11-22T00:00:00+00:00", campaign_name="c"))
    said = {
        "budget": r"^The web check of rules\.claims left claims unchecked in 1 cell of (?P<arm>.+): each reads unverifiable, "
        r"never false, so its false claims there may be undercounted\.$",
        "unstored": r"^A re-grade of rules\.claims found no stored web check for some claims in 1 cell of (?P<arm>.+), "
        r"and searched nothing: each reads unverifiable, never false, so its false claims there may be undercounted; "
        r"only a new run checks them\.$",
    }
    for pattern in said.values():
        (line,) = [match for match in (re.match(pattern, held) for held in page.splitlines()) if match]
        assert line["arm"]


def test_the_budget_skipping_only_the_criterions_own_nominations_raises_no_caveat_and_a_doubted_claim_still_does() -> (
    None
):
    """Under a web budget that nominates uncited claims, skipping the criterion's nominations past the budget is the
    opt-in's designed reach, which a rerun would skip again: no caveat says to rerun, and the undetermined_skipped
    reading counts them. A claim the judge doubted that the budget skipped is still the caveat's."""

    def built(criterion_skipped: int) -> set[str]:
        def lookup(case: int, k: int) -> dict[str, Any]:
            held: dict[str, Any] = _lookup_cell(case, k)
            if case == 2 and k == 1:
                counts = _counts(4, specific=4, grounded=3, skipped=2, criterion_skipped=criterion_skipped)
                held["claim_tallies"][RULES] = _tally(grounded=3, by_judge=(counts,))
            return held

        return {caveat.id for caveat in report_input(campaign_bundle(_bundle(lookup=lookup))).caveat_list or ()}

    assert f"claims_web_skipped:{RULES}" not in built(2), "every skipped claim was the criterion's own nomination"
    assert f"claims_web_skipped:{RULES}" in built(1), "one skipped claim was doubted by the judge"


def test_cells_stored_without_their_text_maps_are_a_method_caveat_and_no_reading_moves() -> None:
    """A cell whose hosts' text maps did not fit the trace is stored without them: the report names those cells in its
    method section, its step no action, and every reading of the cell is the reading of the same cell with its maps."""

    def lookup(case: int, k: int) -> dict[str, Any]:
        held: dict[str, Any] = _lookup_cell(case, k)
        if case == 2 and k == 1:
            held["claim_tallies"][RULES] = _tally(grounded=3).model_copy(update={"maps_dropped": True})
        return held

    marked_bundle = _bundle(lookup=lookup)
    assert '"n_maps_dropped":1' in marked_bundle.model_dump_json()
    assert "n_maps_dropped" not in _bundle().model_dump_json(), "left out of every bundle, and its digests, while 0"
    built = report_input(campaign_bundle(marked_bundle))
    assert built.caveat_list is not None
    caveats = {caveat.id: caveat for caveat in built.caveat_list}
    dropped = caveats[f"claims_maps_dropped:{RULES}"]
    assert (dropped.kind, dropped.cls, dropped.reach) == ("claims_maps_dropped", None, "method")
    assert caveat_step(dropped).remedy == "no_action", "nothing a run or a re-grade does brings the maps back"
    assert sum(built.judged[f"{RULES}_false_per_unit"].maps_dropped.values()) == 1

    runs, results = _campaign()
    run, result = runs[1], results[runs[1].id][0]
    marked = result.model_copy(
        update={"claim_tallies": {RULES: _tally(grounded=3).model_copy(update={"maps_dropped": True})}}
    )
    kept = result.model_copy(update={"claim_tallies": {RULES: _tally(grounded=3)}})
    assert [(row.rubric_dim, row.value) for row in _rows(marked, run)] == [
        (row.rubric_dim, row.value) for row in _rows(kept, run)
    ]


def test_a_claim_the_web_never_checked_is_never_a_false_claim() -> None:
    """A claim skipped past the web budget, or left undecided by a web step that failed, reads unverifiable: the truth
    readings of a cell with one are those of the same cell with it unflagged."""
    runs, results = _campaign()
    run, result = runs[1], results[runs[1].id][0]
    skipped = result.model_copy(update={"claim_tallies": {RULES: _tally(false=1, grounded=3, skipped=2)}})
    checked = result.model_copy(update={"claim_tallies": {RULES: _tally(false=1, grounded=3)}})
    truth = {f"{RULES}_false_per_unit", f"{RULES}_false_unit_share", f"{RULES}_false", f"{RULES}_false_share"}

    def read(cell: EvalResult) -> dict[str | None, float | None]:
        return {r.rubric_dim: r.value for r in _rows(cell, run) if r.rubric_dim in truth}

    assert read(skipped) == read(checked)
    lost = result.model_copy(
        update={"claim_tallies": {RULES: _tally(false=1, grounded=3, skipped=2, web_loss="port_error")}}
    )
    assert read(lost) == read(checked), "a claim a failed web step left undecided reads unverifiable, never false"
    assert {r.rubric_dim: r.value for r in _rows(skipped, run)}[f"{RULES}_web_skipped"] == 2.0


def test_a_claims_judge_with_no_check_ranks_among_the_unchecked_judges() -> None:
    built = report_input(campaign_bundle(_ranked()))
    assert built.caveat_list is not None
    uncalibrated = [caveat for caveat in built.caveat_list if caveat.cls == "C"]

    assert uncalibrated, "a claim criterion's judge is checked against nothing yet"
    for caveat in uncalibrated:
        rank = next(row.rank for row in RANKS if row.places(caveat))
        assert rank in (5, 6)


def test_a_cell_only_claims_judged_never_reads_as_unjudged() -> None:
    runs, results = _campaign()
    graded = results[runs[0].id][0]
    condition = resolve_result_condition(graded)
    assert condition.judging == "scored"
    assert "No judge produced output" not in (condition.disclosure or "")

    lost = resolve_result_condition(
        graded.model_copy(update={"claim_tallies": {}, "claim_failures": {RULES: "deadline", SCOUT: "cut_short"}})
    )
    assert lost.judging == "failed"
    assert "Claim grading lost this result on rules.claims (deadline), scout.claims (cut short)" in (
        lost.disclosure or ""
    )

    pending = resolve_result_condition(
        graded.model_copy(update={"claim_tallies": {}, "claim_failures": {RULES: "trace_pending"}})
    )
    assert pending.judging == "scored"
    assert "not yet known; that is no loss" in (pending.disclosure or "")


def test_no_host_name_reaches_a_claim_reading_s_words() -> None:
    measures = _ranked().judged_measures
    words = " ".join(str(measure.reader_name) for measure in measures).lower()
    assert "stop" not in words and "track" not in words


# --- the grounded share's bracket, the unresolved share and the cells lost to grounding ------------------------------


def _placing(*, grounded: int, unresolved: int, ground_loss: str | None = None) -> ClaimTally:
    """A cell's tally whose ground step was asked of the arm's own documents: four asserted specific world claims,
    ``grounded`` of them grounded and ``unresolved`` the grader's reply could not place; ``ground_loss`` for a cell
    that lost its ground step (no claim grounded, none counted unresolved)."""
    counts = _counts(4, specific=4, grounded=0 if ground_loss else grounded)
    return ClaimTally(
        criterion_fingerprint=_SHA,
        documents_declared=True,
        grounded=True,
        units=1,
        units_with_false=0,
        session_claims=0,
        by_judge=(counts.model_copy(update={"unresolved_specific": 0 if ground_loss else unresolved}),),
        ground_loss=ground_loss,
        ground_asked=True,
    )


def _control_placing(case: int, k: int) -> dict[str, Any]:
    """The control, which also read documents: one specific claim in four grounded, none left unplaced, and one cell
    whose ground step too many unplaced claims lost (``unresolved_over_ceiling``)."""
    lost = "unresolved_over_ceiling" if (case, k) == (5, 1) else None
    return {
        "claim_tallies": {RULES: _placing(grounded=1, unresolved=0, ground_loss=lost), SCOUT: _tally(grounded=None)}
    }


#: The candidate's cells whose ground step too many unplaced claims lost.
_ARM_LOST = ((0, 1), (6, 1))


def _arm_grounded(case: int) -> int:
    """How many of the candidate's four specific claims are grounded in a case."""
    return 2 + case % 2


def _arm_placing(case: int, k: int) -> dict[str, Any]:
    """The candidate: two or three specific claims in four grounded (:func:`_arm_grounded`), in each case's first
    repeat one more the grader's reply could not place, and two cells whose ground step too many unplaced claims
    lost."""
    lost = "unresolved_over_ceiling" if (case, k) in _ARM_LOST else None
    tally = _placing(grounded=_arm_grounded(case), unresolved=int(k == 1), ground_loss=lost)
    return {"claim_tallies": {RULES: tally, SCOUT: _tally(grounded=None)}}


@cache
def _placed() -> AnalysisContextBundle:
    return _bundle(memory=_control_placing, lookup=_arm_placing)


def _page(bundle: AnalysisContextBundle) -> str:
    return report_markdown(build_code_only_report(bundle, assembled_at="2026-11-22T00:00:00+00:00", campaign_name="c"))


def _row(page: str, reading: str) -> list[str]:
    """The contrasts table's row of one reading, cell by cell."""
    (line,) = [held for held in page.splitlines() if held.startswith(f"| {reading} |")]
    return [cell.strip() for cell in line.strip().strip("|").split(" | ")]


def test_an_arm_s_grounded_share_carries_its_bracket_where_a_claim_was_left_unplaced() -> None:
    """The bracket's upper end is the resolved share's mean over the cells the grounded share counted, on the arm whose
    grader left claims unplaced; the control, which left none, carries none."""
    grounded = next(m for m in _placed().judged_measures if m.name == f"{RULES}_grounded_share")
    arms = {arm.variant_key: arm for arm in grounded.arms}
    lookup, memory = arms[fixture_variant_key(LOOKUP)], arms[fixture_variant_key(MEMORY)]

    assert lookup.n_claim_lost == 2 and memory.n_claim_lost == 1, "a cell lost to the ceiling drops out of the share"
    kept = [(case, k) for case in range(CASES) for k in range(1, K + 1) if (case, k) not in _ARM_LOST]
    assert lookup.mean == pytest.approx(sum(_arm_grounded(case) / 4 for case, _ in kept) / len(kept))
    # A first repeat's unplaced claim leaves the share's denominator: its grounded claims over the three placed.
    upper = sum(_arm_grounded(case) / (3 if k == 1 else 4) for case, k in kept) / len(kept)
    assert lookup.resolved_mean == pytest.approx(upper)
    assert memory.resolved_mean is None, "no unplaced claim: no bracket"
    built = report_input(campaign_bundle(_placed()))
    judged = built.judged[f"{RULES}_grounded_share"]
    assert list(judged.resolved.values()) == [pytest.approx(lookup.resolved_mean)], "the analyst is handed the bracket"
    assert sorted(judged.lost.values()) == [1, 2], "and the cells each arm lost"


def test_the_page_leads_with_the_grounded_share_its_bracket_as_detail_its_unplaced_share_and_its_lost_cells() -> None:
    page = _page(_placed())
    grounded = _row(page, "Grounded share of specific claims (rules.claims, judged)")
    control, arm, cases = grounded[1], grounded[2], grounded[-1]

    bracket = re.fullmatch(r"(?P<lead>\d+)% \(\d+ to \d+\); (?P<upper>\d+)% of placed claims", arm)
    assert bracket is not None, arm
    assert int(bracket["lead"]) < int(bracket["upper"]), "the lower bound leads, the upper bound follows as detail"
    assert "of placed claims" not in control, "the control left no claim unplaced"
    assert cases.endswith("; 2 of the arm's cells and 1 of the control's cells lost to claim grading"), cases
    unplaced = _row(page, f"{_UNPLACED} (rules.claims, judged)")
    # The control left no claim unplaced on any cell: 0%, with the range its cases still allow, never ``0 to 0``.
    assert re.fullmatch(r"0% \(0 to \d+\)", unplaced[1]), unplaced[1]
    assert unplaced[2].startswith("11%"), "its own ranked reading, beside the grounded share"
    assert "of placed claims" not in " ".join(unplaced)
    truth = _row(page, "False claims per answer (rules.claims, judged)")
    assert "lost to claim grading" not in truth[-1], "a lost ground step costs no truth reading"
    (lost,) = [line for line in page.splitlines() if line.startswith("The ground step of rules.claims lost ")]
    assert re.fullmatch(
        r"The ground step of rules\.claims lost 1 cell of .+, 2 cells of .+, so its grounded share and its share of "
        r"claims the grader's reply could not place rest on the cells it kept there; its truth readings keep them\.",
        lost,
    ), lost
    assert not [line for line in page.splitlines() if line.startswith("Claim grading lost ")]
    assert page.count("the share of placed claims after it leaves them out, the upper bound") == 1


def test_a_campaign_with_no_claim_unplaced_and_none_lost_shows_no_bracket_and_no_lost_line() -> None:
    page = _page(_ranked())

    assert "Grounded share of specific claims (rules.claims, judged)" in page
    assert "of placed claims" not in page
    assert "lost to claim grading" not in page and "The ground step of" not in page
    assert not any(arm.resolved_mean for m in _ranked().judged_measures for arm in m.arms)


def test_the_grounded_share_reads_as_a_screen_until_a_claim_read_checks_the_grader_s_support() -> None:
    """The grounded share is the grader's judgement of support, which code does not check: the page says so while no
    claim read has closed, and while the one that closed asked truth alone; a read that asked groundedness speaks for
    itself."""
    screen = "Its grounded share is its own judgement that the text it cites supports each claim"
    unread = calibration_sentences(_placed())
    assert any(f"uncalibrated on {RULES}" in said and screen in said for said in unread)
    assert not any(f"on {SCOUT}" in said and screen in said for said in unread), "no grounded share, no screen"
    assert screen in _page(_placed())

    def read(question: str) -> list[str]:
        check = ClaimCheckReading(
            criterion=RULES,
            read_id="read-1",
            closed_at="2026-12-11T00:00:00+00:00",
            questions=[ClaimQuestionCheck(question=question, result="met")],
        )
        return calibration_sentences(_placed().model_copy(update={"claim_checks": [check]}))

    assert any(screen in said for said in read("true")), "a read of truth alone leaves support unchecked"
    assert not any(screen in said for said in read("grounded"))
    assert f"{RULES}_grounded_share" in uncalibrated_judges(report_input(campaign_bundle(_placed())))


# --- what a claims-only eval may declare ----------------------------------------------------------------------------

#: A unit dimension the claims-only template declares beside its criteria: its rate ranks, its number of units does not.
_UNIT_DIM = "rules.answers_the_question"
#: Readings a host derives from the rules criterion: one with a better end, and one with none.
_DERIVED_RANKED = f"{RULES}_rules_cited"
_DERIVED_UNDIRECTED = f"{RULES}_rules_mentioned"


def _claims_only_template() -> EvalTemplate:
    return make_template(
        id="tpl-claims-only",
        rubric=[],
        claim_criteria=[_criterion(RULES, grounded=True), _criterion(SCOUT, grounded=False)],
        unit_rubric=[
            RubricDim(name=_UNIT_DIM, description="the answer says the rule", scale="pass_fail", judge="builtin")
        ],
    )


def _derived(name: str, higher_is_better: bool | None) -> MetricDescriptor:
    return MetricDescriptor(
        name=name,
        reader_name=name.rsplit("_", 2)[-1].capitalize() + f" of the rules ({name[-5:]})",
        data_type="numeric",
        family="claims",
        transferability_class="judge_mediated",
        attribution_scope="end_to_end",
        description="A reading the host derives from the rules criterion's claims.",
        higher_is_better=higher_is_better,
        derived_from=RULES,
    )


def _deriving_profile() -> HostProfile:
    base = toyhost_profile()
    derived = [_derived(_DERIVED_RANKED, True), _derived(_DERIVED_UNDIRECTED, None)]
    return replace(
        base,
        measures=MeasureRegistry([*TOYHOST_MEASURES, *derived], families=base.measures.families),
        claim_readers={RULES: lambda _view: {}},
    )


#: Every reading of the claims-only template that can decide: its criteria's ranked readings, its unit dimension's rate
#: and the derived reading with a better end.
_DECIDING = [
    *ranked_claim_reading_names(RULES, grounded=True),
    *ranked_claim_reading_names(SCOUT, grounded=False),
    _UNIT_DIM,
    _DERIVED_RANKED,
]


def _gate(**design: Any) -> None:
    refuse_an_undeclarable_design(
        minimal_aspect_design(**design),
        behavior="b",
        template=_claims_only_template(),
        profile=_deriving_profile(),
    )


def test_a_claims_only_eval_may_lead_with_each_of_its_claim_readings() -> None:
    for name in _DECIDING:
        _gate(measure_order=[name])

    with pytest.raises(DesignRefused, match="measure_order names 'rules.claims_false_per_untt'") as refused:
        _gate(measure_order=["rules.claims_false_per_untt"])

    listed = [name for name in _DECIDING if name not in refused.value.remedy]
    assert not listed, f"the refusal lists every name the template's claims give, and leaves out {listed}"


def test_every_reading_that_can_decide_is_a_primary_reading() -> None:
    _gate(merit_axes=["quality"], primary_readings=_DECIDING)


@pytest.mark.parametrize(
    "reading",
    [
        *sorted(set(claim_reading_names(RULES, grounded=True)) - set(ranked_claim_reading_names(RULES, grounded=True))),
        f"{_UNIT_DIM}_units",
        _DERIVED_UNDIRECTED,
    ],
)
def test_a_reading_with_no_better_end_is_no_primary_reading_and_is_refused_saying_so(reading: str) -> None:
    """Named alone, it would leave the decision family empty once the runs were paid for."""
    with pytest.raises(DesignRefused, match=f"primary_readings names '{re.escape(reading)}'") as refused:
        _gate(merit_axes=["quality"], primary_readings=[reading])

    assert f"'{reading}' declares no better end" in refused.value.fault
    assert f"'{reading}'" not in refused.value.remedy and f"'{_DERIVED_RANKED}'" in refused.value.remedy


def test_a_campaign_stored_with_a_reading_that_cannot_decide_still_loads_and_reads() -> None:
    """The gate is on authoring writes alone, so a campaign accepted before this rule keeps reading."""
    bundle = _bundle(primary=[f"{RULES}_claims"])

    (family,) = bundle.multiple_comparisons.families
    assert family.primary_readings == [f"{RULES}_claims"] and family.comparisons == []
    report = build_code_only_report(bundle, assembled_at="2026-12-22T00:00:00+00:00", campaign_name="c")
    assert f"{RULES}_claims was declared primary and no contrast carried it" in report_markdown(report)
