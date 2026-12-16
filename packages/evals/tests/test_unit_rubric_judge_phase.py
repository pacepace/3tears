"""Unit dimensions judged in the judge phase: once per unit of the kind's cut, after the rubric, under its one hold.

Driven through the real runner over a scripted judge that answers each call by what it is shown, so nothing is spent
and each reply is chosen. Each unit's call shows the judge that unit's segments under their tags against the cell's
case material, and nothing of another unit; a cell with no unit makes no unit call; a unit whose call fails is that
unit's failure, never a judge error on the cell; and the phase's one hold prices every unit's call before the first is
sent. The text is invented: a ferry timetable's answers.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.unit_rubric_support import (
    CASE_EVIDENCE,
    CELL_DIM,
    FERRY_CUT,
    FERRY_KIND,
    RESEARCH,
    RESEARCHED_CUT,
    UNIT_CRITERION,
    UNIT_DIM,
    FakeFerryKind,
    FakeUnitJudge,
    ferry_output,
    ferry_template,
    stored_unit_run,
    unit_judge_service,
    unit_judged_run,
)
from threetears.evals.kernel.candidate_kind import CandidateKind, CandidateOutput
from threetears.evals.kernel.claims import grading as grading_module
from threetears.evals.kernel.claims.grading import claim_payload_bytes
from threetears.evals.kernel.identity import IDENTITY_VERSION, DerivedVariantIdentity, compute_variant_key
from threetears.evals.kernel.judge_cases import JudgeCase
from threetears.evals.kernel.unit_rubric import projected_unit_dim_readings, unit_judge_evidence
from threetears.evals.run import runner as runner_module
from threetears.evals.run.judge_kind import author_judge_case
from threetears.evals.run.judge_service import JudgeContext
from threetears.evals.run.lifecycle import rejudge_result
from threetears.evals.run.ratings import rate_result
from threetears.evals.run.runner import RunnerOptions, judge_requests, run_one_result
from threetears.evals.schema import Segment, TextMap, TextMapPiece, UnitDimScores
from threetears.evals.schema import models as models_module
from threetears.evals.schema.models import (
    ClaimCriterion,
    ClaimEvidence,
    EvalTemplate,
    EvalTestCase,
    EvidenceDocument,
    JudgedArtifact,
    JudgeEvidence,
    PageBudget,
    RepairBudget,
    fingerprint_judged_output,
)
from threetears.evals.schema.values import SweepableValue


def _readings(scores: UnitDimScores) -> dict[str, float]:
    """The readings a cell carries under the dimension: its projected rows that hold a value."""
    return {name: value for name, value, _ in projected_unit_dim_readings(UNIT_DIM, scores) if value is not None}


_MODEL_ONLY = {"model": SweepableValue.of("test/model", display="test/model")}


async def _cell(judge: Any, template: EvalTemplate, output: CandidateOutput) -> Any:
    kind = FakeFerryKind(output)
    return await run_one_result(
        toyhost_host(),
        template=template,
        test_case=EvalTestCase(template_id=template.id, scope_id="u"),
        subject_id="subj-1",
        model="test/model",
        k_iteration=1,
        eval_run_id="run-1",
        scope_id="u",
        judge_service=unit_judge_service(judge),
        options=RunnerOptions(candidate_kinds={FERRY_KIND: lambda _cell: cast(CandidateKind, kind)}),
        variant=DerivedVariantIdentity(
            variant_key=compute_variant_key(_MODEL_ONLY), identity_version=IDENTITY_VERSION, levers=_MODEL_ONLY
        ),
    )


async def test_each_unit_is_judged_once_on_its_own_segments_and_tags() -> None:
    judge = FakeUnitJudge()

    result, trace = await _cell(judge, ferry_template(rubric=True), ferry_output())

    scores = result.unit_scores[UNIT_DIM]
    assert [(unit.unit, unit.score.score if unit.score else None) for unit in scores.units] == [(0, 1), (1, 0)]
    assert (scores.segmentation, scores.judge_config_id) == (
        "answers-v1",
        unit_judge_service(judge).unit_judge_config_ids([UNIT_CRITERION])[UNIT_DIM],
    )
    assert UNIT_DIM not in result.judge_config_ids, "a unit dimension's judge is recorded with its units"
    _rubric_call, first, second = judge.prompts
    assert "[question=When is the first ferry?]" in first and "06:40" in first and "noon" not in first
    assert "[question=When is the last ferry?]" in second and "It runs on weekdays." in second
    assert "06:40." not in second.split("summer timetable")[-1], "a unit's call shows no other unit's text"
    assert "Here are your answers." not in first + second, "a segment of no unit is no unit's"
    assert _readings(scores) == {UNIT_DIM: 0.5, f"{UNIT_DIM}_units": 2.0}
    assert [score.dim for score in result.rubric_scores] == [CELL_DIM], "the rubric is scored as before"
    assert trace.claim_evidence == FERRY_CUT, "the cut the units were judged on is kept, as a re-judge would read it"
    (row,) = [row for row in result.usage if row.role == "judge"]
    assert row.call_count == 3, "every unit's call is billed in the cell's judge rows"


async def test_a_cell_with_no_unit_makes_no_unit_call_and_carries_no_reading() -> None:
    judge = FakeUnitJudge()
    preamble_only = ClaimEvidence(segmentation="answers-v1", segments=(Segment(text="No questions were asked."),))

    result, _ = await _cell(judge, ferry_template(), ferry_output(preamble_only))

    assert judge.prompts == []
    assert result.unit_scores[UNIT_DIM].units == ()
    assert _readings(result.unit_scores[UNIT_DIM]) == {}


async def test_a_units_failed_call_is_that_units_never_a_judge_error_on_the_cell() -> None:
    judge = FakeUnitJudge(raises_on="noon")

    result, _ = await _cell(judge, ferry_template(rubric=True), ferry_output())

    first, second = result.unit_scores[UNIT_DIM].units
    assert first.score is not None and second.error is not None
    assert result.judge_error is None, "a unit's failure never excludes the trial"
    assert _readings(result.unit_scores[UNIT_DIM]) == {}, "the cell's reading is lost, never partial"


async def test_a_kind_that_renders_no_cut_under_a_unit_dimension_is_refused() -> None:
    with pytest.raises(ValueError, match="rendered no claim_evidence, and template 'ferry answers' declares unit"):
        await _cell(FakeUnitJudge(), ferry_template(), ferry_output(cut=None))


def test_every_units_call_is_priced_into_the_phases_one_hold() -> None:
    template = ferry_template(rubric=True)
    context = JudgeContext(
        case_id="c",
        intent=template.intent,
        variation={},
        goal_outcomes=[],
        judged_artifact=JudgedArtifact.DOCUMENT,
        judge_evidence=CASE_EVIDENCE,
    )

    requests = judge_requests(
        template=template, judge_service=unit_judge_service(FakeUnitJudge()), context=context, units=FERRY_CUT
    )

    assert [(request.dim_id, request.unit) for request in requests] == [(CELL_DIM, None), (UNIT_DIM, 0), (UNIT_DIM, 1)]


@pytest.mark.parametrize(
    "cut", [FERRY_CUT, FERRY_CUT.model_copy(update={"unit_material": "Research: the 22:10 is last.\n"})]
)
@pytest.mark.parametrize("subject", [None, "The ferry desk's assistant.\n"])
def test_a_judge_case_authored_on_one_unit_asks_the_call_the_run_asks_of_that_unit(
    cut: ClaimEvidence, subject: str | None
) -> None:
    """Calibrated through judge cases like any dimension: a case whose output is one unit as its judge reads it, over the
    case material it is read against (the cell's, its unit material joined) and the cell's subject, is keyed to the same
    label and asked by the same config as the run's call on that unit."""
    template = ferry_template()
    service = unit_judge_service(FakeUnitJudge())
    evidence = CASE_EVIDENCE.model_copy(update={"subject": subject})
    run_call = service.unit_requests(
        template.unit_rubric,
        JudgeContext(
            case_id="c",
            intent=template.intent,
            variation={},
            goal_outcomes=[],
            judged_artifact=JudgedArtifact.DOCUMENT,
            judge_evidence=evidence,
        ),
        {unit: unit_judge_evidence(evidence, cut, unit) for unit in (0, 1)},
    )[1]
    read = unit_judge_evidence(evidence, cut, 1)
    authored = author_judge_case(
        template,
        UNIT_DIM,
        output=read.artifact,
        case_material=read.case_material,
        subject=read.subject,
        expected="fail",
        note="noon is not the last ferry",
        author="rater@example.org",
    )
    case = JudgeCase.from_authored(authored)
    case_call = service.dimension_request(
        authored.criterion,
        JudgeContext(
            case_id="case",
            intent=case.intent,
            variation={},
            goal_outcomes=[],
            judged_artifact=case.judged_artifact,
            judge_evidence=case.evidence,
        ),
    )

    assert (case_call.label_key, case_call.judge_config_id) == (run_call.label_key, run_call.judge_config_id)
    assert (case_call.system_prompt, case_call.user_prompt) == (run_call.system_prompt, run_call.user_prompt)


async def test_every_units_call_reads_the_cells_unit_material_after_its_case_material() -> None:
    judge = FakeUnitJudge()

    result, trace = await _cell(judge, ferry_template(rubric=True), ferry_output(RESEARCHED_CUT))

    rubric_call, first, second = judge.prompts
    joined = f"{CASE_EVIDENCE.case_material}\n\n{RESEARCH}".strip()
    assert "\n\n  Research:" in joined, "only the ends of the joined text are trimmed, never the material's start"
    assert joined in first and joined in second, "each unit's call reads the whole text, its ends trimmed"
    assert "night boat" not in rubric_call, "a per-cell judge never reads it"
    assert trace.claim_evidence == RESEARCHED_CUT and trace.judge_evidence == CASE_EVIDENCE
    for unit, scored in enumerate(result.unit_scores[UNIT_DIM].units):
        read = unit_judge_evidence(trace.judge_evidence, trace.claim_evidence, unit)
        assert read.case_material == joined
        assert scored.score is not None
        assert scored.score.output_fingerprint == fingerprint_judged_output(read), "rebuilt from the stored trace alone"


async def test_a_cell_with_no_unit_material_asks_the_call_it_always_asked() -> None:
    judge = FakeUnitJudge()

    await _cell(judge, ferry_template(), ferry_output())

    read = unit_judge_evidence(CASE_EVIDENCE, FERRY_CUT, 0)
    assert read == JudgeEvidence(
        case_material=CASE_EVIDENCE.case_material,
        artifact="[question=When is the first ferry?]\nThe first ferry leaves at 06:40.",
    )
    assert all("Research" not in prompt for prompt in judge.prompts)


async def test_a_deadline_during_the_unit_calls_keeps_the_units_judged_and_the_cut() -> None:
    result, trace, _ = await unit_judged_run(
        FakeUnitJudge(hangs_on="noon"), ferry_template(rubric=True), cell_timeout_s=0.5
    )

    assert result.termination == "cell_timeout"
    first, second = result.unit_scores[UNIT_DIM].units
    assert first.score is not None and second.error is not None, "the unit judged before the cut keeps its score"
    assert trace.claim_evidence == FERRY_CUT
    assert [score.dim for score in result.rubric_scores] == [CELL_DIM]


async def test_a_template_of_unit_dimensions_alone_the_cap_refuses_is_a_cell_set_aside() -> None:
    # Each call is priced at $0.30: the two units' calls, each with its retry, do not fit a $0.10 cap.
    result, _, stopped = await unit_judged_run(FakeUnitJudge(usd_per_call=0.3), ferry_template(), cap_usd=0.1)

    assert result.judging_set_aside, "nothing of the cell was judged"
    assert all(unit.error is not None for unit in result.unit_scores[UNIT_DIM].units)
    assert stopped is not None and stopped.stops[0].cells_not_judged == 1, "the record and the result agree"


async def test_the_cap_reached_partway_through_the_units_sets_aside_the_units_never_the_cell() -> None:
    # An unpriced judge is sent one call at a time while the run is within its cap; each reply costs $0.001, so the
    # rubric's call and the first unit's pass a $0.0015 cap and the second unit is never asked.
    result, _, stopped = await unit_judged_run(FakeUnitJudge(), ferry_template(rubric=True), cap_usd=0.0015)

    first, second = result.unit_scores[UNIT_DIM].units
    assert first.score is not None and second.error is not None
    assert [score.dim for score in result.rubric_scores] == [CELL_DIM] and not result.judging_set_aside
    assert stopped is not None and stopped.stops[0].cells_not_judged == 0, "the record and the result agree"


async def test_a_run_with_no_judge_is_refused_a_template_of_unit_dimensions() -> None:
    template = ferry_template()
    kind = FakeFerryKind(ferry_output())

    with pytest.raises(
        ValueError, match="declares unit dimensions 'ferry.answers_the_question', which the run's judge"
    ):
        await run_one_result(
            toyhost_host(),
            template=template,
            test_case=EvalTestCase(template_id=template.id, scope_id="u"),
            subject_id="subj-1",
            model="test/model",
            k_iteration=1,
            eval_run_id="run-1",
            scope_id="u",
            judge_service=None,
            options=RunnerOptions(candidate_kinds={FERRY_KIND: lambda _cell: cast(CandidateKind, kind)}),
            variant=DerivedVariantIdentity(
                variant_key=compute_variant_key(_MODEL_ONLY), identity_version=IDENTITY_VERSION, levers=_MODEL_ONLY
            ),
        )


async def test_a_launched_runs_failed_rubric_dimension_is_rejudged_and_its_units_are_left_as_judged() -> None:
    """A launch records the unit dimension's judge beside the rubric's, and that record is no stray: what rebuilds the
    cell's calls asks the rubric alone, and a person's rating of it carries what was rated."""
    judge = FakeUnitJudge(raises_on="# Output under review\nreply")
    host = toyhost_host(clients=cast(Any, lambda role, model, *, temperature=None: judge))
    run = await stored_unit_run(host, ferry_template(rubric=True), [[FERRY_CUT]], judge=judge)
    assert run.effective_judges is not None and set(run.effective_judges) == {CELL_DIM, UNIT_DIM}
    (failed,) = off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)
    assert failed.judge_error is not None and failed.rubric_scores == [], "the control: the rubric's call failed"
    judge.raises_on = None
    judge.prompts.clear()

    rejudged = await rejudge_result(host, failed.id, run.scope_id)

    assert [score.dim for score in rejudged.rubric_scores] == [CELL_DIM] and rejudged.judge_error is None
    assert len(judge.prompts) == 1 and rejudged.unit_scores == failed.unit_scores
    rated = off_loop(
        lambda: rate_result(
            host.storage,
            result_id=failed.id,
            scope_id=run.scope_id,
            rubric_dim=CELL_DIM,
            rater="ana",
            rater_kind="person",
            score=4,
            reason="calm",
        )
    )
    assert rated.rated is not None, rated.rated_withheld


# --- a cut the trace cannot hold -----------------------------------------------------------------------------------


def _capped(monkeypatch: pytest.MonkeyPatch, cap: int) -> None:
    """Hold every reader of the trace's cap to ``cap`` bytes."""
    for module in (models_module, grading_module, runner_module):
        monkeypatch.setattr(module, "CLAIM_TRACE_BYTES", cap)


_CLAIMS = ClaimCriterion(
    name="ferry.claims",
    pages=PageBudget(per_document_chars=2000, total_chars=4000, window_chars=1000),
    repairs=RepairBudget(rounds=1, max_items_per_cell=4),
    judge="builtin",
)


@pytest.mark.parametrize("criteria", [[], [_CLAIMS]], ids=["units alone", "beside a claim criterion"])
async def test_a_cut_past_the_traces_cap_loses_its_units_before_any_is_asked_and_the_cell_is_recorded(
    monkeypatch: pytest.MonkeyPatch, criteria: list[ClaimCriterion]
) -> None:
    """Decided before a unit's call is paid for, by the rule the claims phase keeps: each unit is lost saying what to
    shorten, the rubric's score and its spend stand, and the cell is stored rather than ending its run."""
    template = ferry_template(rubric=True).model_copy(update={"claim_criteria": criteria})
    _capped(monkeypatch, claim_payload_bytes(FERRY_CUT, {}))
    host, judge = toyhost_host(), FakeUnitJudge()

    run = await stored_unit_run(host, template, [[RESEARCHED_CUT]], judge=judge)

    (result,) = off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)
    units = result.unit_scores[UNIT_DIM].units
    assert [unit.unit for unit in units] == [0, 1] and all(unit.score is None for unit in units)
    assert all("CLAIM_TRACE_BYTES" in (unit.error or "") and "unit material" in (unit.error or "") for unit in units)
    assert [score.dim for score in result.rubric_scores] == [CELL_DIM] and result.judge_error is None
    assert len(judge.prompts) == 1, "the rubric's call alone was made"
    (row,) = [row for row in result.usage if row.role == "judge"]
    assert row.call_count == 1 and row.cost_usd == pytest.approx(0.001)
    trace = off_loop(host.storage.load_eval_trace, result.id, run.scope_id)
    assert trace is not None and trace.claim_evidence is None, "what the trace cannot hold is not stored"
    assert result.claim_failures == dict.fromkeys((c.name for c in criteria), "evidence_over_cap")


async def test_a_cut_whose_text_maps_alone_pass_the_cap_is_judged_and_stored_without_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "The last ferry leaves at 22:10."
    whole = (0, len(text))
    source = TextMap(document=f"doc_{'0' * 64}", pieces=(TextMapPiece(at=whole, from_=whole, decoder="identity@1"),))
    page = EvidenceDocument(id="timetable", provenance="case", title="Timetable", text=text, source=source)
    mapped = FERRY_CUT.model_copy(update={"documents": (page,)})
    assert claim_payload_bytes(mapped, {}, maps=True) > claim_payload_bytes(mapped, {}), "the control: a map is there"
    _capped(monkeypatch, claim_payload_bytes(mapped, {}))
    host, judge = toyhost_host(), FakeUnitJudge()

    run = await stored_unit_run(host, ferry_template(), [[mapped]], judge=judge)

    (result,) = off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)
    assert len(judge.prompts) == 2 and all(unit.score is not None for unit in result.unit_scores[UNIT_DIM].units)
    trace = off_loop(host.storage.load_eval_trace, result.id, run.scope_id)
    assert trace is not None and trace.claim_evidence == mapped.without_maps()
