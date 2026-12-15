"""Unit dimensions judged in the judge phase: once per unit of the kind's cut, after the rubric, under its one hold.

Driven through the real runner over a scripted judge that answers each call by what it is shown, so nothing is spent
and each reply is chosen. Each unit's call shows the judge that unit's segments under their tags against the cell's
case material, and nothing of another unit; a cell with no unit makes no unit call; a unit whose call fails is that
unit's failure, never a judge error on the cell; and the phase's one hold prices every unit's call before the first is
sent. The text is invented: a ferry timetable's answers.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, cast

import pytest

from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from threetears.evals.kernel.candidate_kind import (
    CandidateKind,
    CandidateOutput,
    CellSink,
    CellSpanWindow,
    VariantConfig,
)
from threetears.evals.kernel.cassettes import CellCassettes
from threetears.evals.kernel.identity import IDENTITY_VERSION, DerivedVariantIdentity, compute_variant_key
from threetears.evals.kernel.provider import withhold_failure_detail
from threetears.evals.kernel.judge_cases import JudgeCase
from threetears.evals.kernel.unit_rubric import render_unit, unit_dim_readings, unit_judge_evidence
from threetears.evals.run.judge_kind import author_judge_case
from threetears.evals.run.judge_service import JudgeService
from threetears.evals.run.runner import RunnerOptions, judge_requests, run_one_result
from threetears.evals.run.judge_service import JudgeContext
from threetears.evals.schema import Segment
from threetears.evals.schema.models import (
    ClaimEvidence,
    EvalTemplate,
    EvalTestCase,
    JudgedArtifact,
    JudgeEvidence,
    RubricDim,
)
from threetears.evals.schema.values import SweepableValue

_KIND = "ferry-answers"
_JUDGE = "scripted/unit-judge"
_DIM = "ferry.answers_the_question"
_RUBRIC_DIM = "ferry.tone"

_SEGMENTS = (
    Segment(text="Here are your answers."),
    Segment(text="The first ferry leaves at 06:40.", unit=0, tags={"question": "When is the first ferry?"}),
    Segment(text="The last ferry leaves at noon.", unit=1, tags={"question": "When is the last ferry?"}),
    Segment(text="It runs on weekdays.", unit=1),
)
_CUT = ClaimEvidence(segmentation="answers-v1", segments=_SEGMENTS)

_UNIT = RubricDim(name=_DIM, description="the answer answers its question", scale="pass_fail", judge="builtin")


@dataclass(frozen=True)
class _Reply:
    """One completion, shaped as the engine's completion port describes it."""

    content: str
    stop_reason: str = "end_turn"
    model: str = _JUDGE
    served_model: str | None = _JUDGE
    input_tokens: int | None = 300
    output_tokens: int | None = 40
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.001
    price_source: str | None = "scripted"
    temperature: float | None = None
    sent_settings: Any = None


# parity-with: threetears.evals.schema.completion.BoundCompletionClient
@dataclass
class _FakeUnitJudge:
    """Fails a unit dimension's call on the last ferry's unit, passes every other, and scores the rubric 4.

    ``raises_on`` names text whose call raises instead. Records each call's user prompt.
    """

    raises_on: str | None = None
    usd_per_call: float | None = None
    prompts: list[str] = field(default_factory=list)

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        del system, user, response_format
        return self.usd_per_call

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        del response_format
        self.prompts.append(user)
        if self.raises_on is not None and self.raises_on in user:
            raise ConnectionError("the provider is unavailable")
        if _DIM in system + user:
            score: Any = "fail" if "noon" in user else "pass"
            return _Reply(content=json.dumps({"reasoning": "checked", "criteria_scores": {_DIM: score}}))
        return _Reply(content=json.dumps({"reasoning": "calm", "criteria_scores": {_RUBRIC_DIM: 4}}))

    async def aclose(self) -> None:
        """Nothing to release."""


# parity-with: threetears.evals.kernel.candidate_kind.CandidateKind
class _FakeFerryKind:
    """A single-shot document kind that hands back one canned output, its cut and judge evidence with it."""

    judged_artifact = JudgedArtifact.DOCUMENT

    def __init__(self, output: CandidateOutput) -> None:
        self.output = output

    async def prepare(
        self,
        *,
        subject_snapshot: Any,
        variant_config: VariantConfig,
        world_seed: Any,
        span_window: CellSpanWindow,
        cassettes: CellCassettes | None,
        world: Any,
    ) -> object:
        return object()

    async def invoke(self, instance: object, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        return self.output


def _template(*, rubric: bool = False) -> EvalTemplate:
    return EvalTemplate(
        scope_id="u",
        name="ferry answers",
        intent="answer timetable questions",
        candidate_kind=_KIND,
        rubric=[RubricDim(name=_RUBRIC_DIM, description="calm", scale="ordinal", judge="builtin")] if rubric else [],
        unit_rubric=[_UNIT],
    )


_CASE_EVIDENCE = JudgeEvidence(case_material="the summer timetable: first 06:40, last 22:10", artifact="reply")


def _output(cut: ClaimEvidence | None = _CUT) -> CandidateOutput:
    return CandidateOutput(
        output=[{"answer": "the timetable"}],
        judge_evidence=_CASE_EVIDENCE,
        claim_evidence=cut,
    )


_MODEL_ONLY = {"model": SweepableValue.of("test/model", display="test/model")}


def _service(judge: Any) -> JudgeService:
    return JudgeService(
        client_factory=lambda model, temperature: judge, configs={}, failure_describer=withhold_failure_detail
    )


async def _cell(judge: Any, template: EvalTemplate, output: CandidateOutput) -> Any:
    kind = _FakeFerryKind(output)
    return await run_one_result(
        toyhost_host(),
        template=template,
        test_case=EvalTestCase(template_id=template.id, scope_id="u"),
        subject_id="subj-1",
        model="test/model",
        k_iteration=1,
        eval_run_id="run-1",
        scope_id="u",
        judge_service=_service(judge),
        options=RunnerOptions(candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}),
        variant=DerivedVariantIdentity(
            variant_key=compute_variant_key(_MODEL_ONLY), identity_version=IDENTITY_VERSION, levers=_MODEL_ONLY
        ),
    )


async def test_each_unit_is_judged_once_on_its_own_segments_and_tags() -> None:
    judge = _FakeUnitJudge()

    result, trace = await _cell(judge, _template(rubric=True), _output())

    scores = result.unit_scores[_DIM]
    assert [(unit.unit, unit.score.score if unit.score else None) for unit in scores.units] == [(0, 1), (1, 0)]
    assert (scores.segmentation, scores.judge_config_id) == (
        "answers-v1",
        _service(judge).unit_judge_config_ids([_UNIT])[_DIM],
    )
    assert _DIM not in result.judge_config_ids, "a unit dimension's judge is recorded with its units"
    _rubric_call, first, second = judge.prompts
    assert "[question=When is the first ferry?]" in first and "06:40" in first and "noon" not in first
    assert "[question=When is the last ferry?]" in second and "It runs on weekdays." in second
    assert "06:40." not in second.split("summer timetable")[-1], "a unit's call shows no other unit's text"
    assert "Here are your answers." not in first + second, "a segment of no unit is no unit's"
    assert unit_dim_readings(_DIM, scores) == {_DIM: 0.5, f"{_DIM}_units": 2.0}
    assert [score.dim for score in result.rubric_scores] == [_RUBRIC_DIM], "the rubric is scored as before"
    assert trace.claim_evidence == _CUT, "the cut the units were judged on is kept, as a re-judge would read it"
    (row,) = [row for row in result.usage if row.role == "judge"]
    assert row.call_count == 3, "every unit's call is billed in the cell's judge rows"


async def test_a_cell_with_no_unit_makes_no_unit_call_and_carries_no_reading() -> None:
    judge = _FakeUnitJudge()
    preamble_only = ClaimEvidence(segmentation="answers-v1", segments=(Segment(text="No questions were asked."),))

    result, _ = await _cell(judge, _template(), _output(preamble_only))

    assert judge.prompts == []
    assert result.unit_scores[_DIM].units == ()
    assert unit_dim_readings(_DIM, result.unit_scores[_DIM]) == {}


async def test_a_units_failed_call_is_that_units_never_a_judge_error_on_the_cell() -> None:
    judge = _FakeUnitJudge(raises_on="noon")

    result, _ = await _cell(judge, _template(rubric=True), _output())

    first, second = result.unit_scores[_DIM].units
    assert first.score is not None and second.error is not None
    assert result.judge_error is None, "a unit's failure never excludes the trial"
    assert unit_dim_readings(_DIM, result.unit_scores[_DIM]) == {}, "the cell's reading is lost, never partial"


async def test_a_kind_that_renders_no_cut_under_a_unit_dimension_is_refused() -> None:
    with pytest.raises(ValueError, match="rendered no claim_evidence, and template 'ferry answers' declares unit"):
        await _cell(_FakeUnitJudge(), _template(), _output(cut=None))


def test_every_units_call_is_priced_into_the_phases_one_hold() -> None:
    template = _template(rubric=True)
    context = JudgeContext(
        case_id="c",
        intent=template.intent,
        variation={},
        goal_outcomes=[],
        judged_artifact=JudgedArtifact.DOCUMENT,
        judge_evidence=_CASE_EVIDENCE,
    )

    requests = judge_requests(template=template, judge_service=_service(_FakeUnitJudge()), context=context, units=_CUT)

    assert [(request.dim_id, request.unit) for request in requests] == [(_RUBRIC_DIM, None), (_DIM, 0), (_DIM, 1)]


def test_a_judge_case_authored_on_one_unit_asks_the_call_the_run_asks_of_that_unit() -> None:
    """Calibrated through judge cases like any dimension: a case whose output is one unit as its judge reads it, over the
    cell's case material, is keyed to the same label and asked by the same config as the run's call on that unit."""
    template = _template()
    service = _service(_FakeUnitJudge())
    evidence = _CASE_EVIDENCE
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
        {unit: unit_judge_evidence(evidence, _CUT, unit) for unit in (0, 1)},
    )[1]
    authored = author_judge_case(
        template,
        _DIM,
        output=render_unit([segment for segment in _SEGMENTS if segment.unit == 1]),
        case_material=evidence.case_material,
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
