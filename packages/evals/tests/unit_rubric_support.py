"""A run judged on a unit dimension, over the real runner: the ferry timetable's answers, cut into units.

A document kind that hands back one canned output with its cut, and a judge that answers each call by what it is shown,
so nothing is spent and each reply is chosen. Shared by the tests of the judge phase, of a person's label of a unit and
of a blind read over one. The text is invented.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from packages.evals.tests.factories import make_eval_run
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.off_loop import off_loop
from threetears.evals.kernel.candidate_kind import (
    CandidateKind,
    CandidateOutput,
    CellSink,
    CellSpanWindow,
    VariantConfig,
)
from threetears.evals.kernel.cassettes import CellCassettes
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.provider import withhold_failure_detail
from threetears.evals.run.budget import BudgetStoppedError, EvalRunCostCap
from threetears.evals.run.judge import JUDGE_REQUEST_SETTINGS
from threetears.evals.run.judge_service import JudgeService
from threetears.evals.run.launch import plan_judge
from threetears.evals.run.runner import RunnerOptions, execute_run
from threetears.evals.schema import Segment
from threetears.evals.schema.models import (
    ClaimEvidence,
    EvalRun,
    EvalTemplate,
    EvalTestCase,
    JudgedArtifact,
    JudgeEvidence,
    RubricDim,
)

FERRY_KIND = "ferry-answers"
UNIT_JUDGE = "scripted/unit-judge"
UNIT_DIM = "ferry.answers_the_question"
CELL_DIM = "ferry.tone"

FERRY_SEGMENTS = (
    Segment(text="Here are your answers."),
    Segment(text="The first ferry leaves at 06:40.", unit=0, tags={"question": "When is the first ferry?"}),
    Segment(text="The last ferry leaves at noon.", unit=1, tags={"question": "When is the last ferry?"}),
    Segment(text="It runs on weekdays.", unit=1),
)
FERRY_CUT = ClaimEvidence(segmentation="answers-v1", segments=FERRY_SEGMENTS)

UNIT_CRITERION = RubricDim(
    name=UNIT_DIM, description="the answer answers its question", scale="pass_fail", judge="builtin"
)


@dataclass(frozen=True)
class UnitReply:
    """One completion, shaped as the engine's completion port describes it."""

    content: str
    stop_reason: str = "end_turn"
    model: str = UNIT_JUDGE
    served_model: str | None = UNIT_JUDGE
    input_tokens: int | None = 300
    output_tokens: int | None = 40
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.001
    price_source: str | None = "scripted"
    temperature: float | None = None
    sent_settings: Any = None


# parity-with: threetears.evals.schema.completion.BoundCompletionClient
@dataclass
class FakeUnitJudge:
    """Fails a unit dimension's call on the last ferry's unit, passes every other, and scores the rubric 4.

    ``raises_on`` names text whose call raises instead. Records each call's user prompt.
    """

    raises_on: str | None = None
    hangs_on: str | None = None
    usd_per_call: float | None = None
    model_name: str = UNIT_JUDGE
    prompts: list[str] = field(default_factory=list)

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        del system, user, response_format
        return self.usd_per_call

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> UnitReply:
        del response_format
        self.prompts.append(user)
        if self.raises_on is not None and self.raises_on in user:
            raise ConnectionError("the provider is unavailable")
        if self.hangs_on is not None and self.hangs_on in user:
            await asyncio.Event().wait()
        if UNIT_DIM in system + user:
            score: Any = "fail" if "noon" in user else "pass"
            return UnitReply(content=json.dumps({"reasoning": "checked", "criteria_scores": {UNIT_DIM: score}}))
        return UnitReply(content=json.dumps({"reasoning": "calm", "criteria_scores": {CELL_DIM: 4}}))

    async def aclose(self) -> None:
        """Nothing to release."""


# parity-with: threetears.evals.kernel.candidate_kind.CandidateKind
class FakeFerryKind:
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


def ferry_template(*, rubric: bool = False) -> EvalTemplate:
    return EvalTemplate(
        scope_id="u",
        name="ferry answers",
        intent="answer timetable questions",
        candidate_kind=FERRY_KIND,
        rubric=[RubricDim(name=CELL_DIM, description="calm", scale="ordinal", judge="builtin")] if rubric else [],
        unit_rubric=[UNIT_CRITERION],
    )


CASE_EVIDENCE = JudgeEvidence(case_material="the summer timetable: first 06:40, last 22:10", artifact="reply")


def ferry_output(cut: ClaimEvidence | None = FERRY_CUT) -> CandidateOutput:
    return CandidateOutput(
        output=[{"answer": "the timetable"}],
        judge_evidence=CASE_EVIDENCE,
        claim_evidence=cut,
    )


def unit_judge_service(judge: Any) -> JudgeService:
    return JudgeService(
        client_factory=lambda model, temperature: judge, configs={}, failure_describer=withhold_failure_detail
    )


RESEARCH = "  Research:\n- the 22:10 is a night boat\n- the 06:40 is the first of three  "
RESEARCHED_CUT = FERRY_CUT.model_copy(update={"unit_material": RESEARCH})


async def unit_judged_run(
    judge: FakeUnitJudge,
    template: EvalTemplate,
    *,
    cap_usd: float | None = None,
    cell_timeout_s: float | None = None,
) -> tuple[Any, Any, BudgetStoppedError | None]:
    """One judged cell through the run loop: its stored result, its stored trace, and the run's stop, if one."""
    host = toyhost_host()
    case = EvalTestCase(template_id=template.id, scope_id="u")
    run = make_eval_run(
        scope_id="u",
        template_id=template.id,
        candidate_kind=FERRY_KIND,
        test_case_ids=[case.id],
        judge_model=UNIT_JUDGE,
    )
    off_loop(host.storage.save_eval_run, run)
    cap = EvalRunCostCap(run.id, cap_usd, enabled=True) if cap_usd is not None else None
    kind = FakeFerryKind(ferry_output())
    stopped: BudgetStoppedError | None = None
    try:
        await execute_run(
            host,
            run=run,
            template=template,
            test_cases=[case],
            judge_service=unit_judge_service(judge),
            options=RunnerOptions(
                candidate_kinds={FERRY_KIND: lambda _cell: cast(CandidateKind, kind)},
                **cast("dict[str, Any]", {"cell_timeout_s": cell_timeout_s} if cell_timeout_s is not None else {}),
            ),
            **cast("dict[str, Any]", {"budget_gate": cap.check, "on_cost": cap.record} if cap is not None else {}),
        )
    except BudgetStoppedError as error:
        stopped = error
    (result,) = off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)
    trace = off_loop(host.storage.load_eval_trace, result.id, result.scope_id)
    return result, trace, stopped


# parity-with: threetears.evals.kernel.candidate_kind.CandidateKind
class FakeFerryKindByCase(FakeFerryKind):
    """Hands back each case's next canned output: one per repeat, in the order the case's repeats run."""

    def __init__(self, outputs: dict[str, list[CandidateOutput]]) -> None:
        super().__init__(ferry_output())
        self.outputs = outputs

    async def invoke(self, instance: object, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        return self.outputs[test_case.id].pop(0)


def ferry_cut(*answers: str, material: str | None = None) -> ClaimEvidence:
    """One unit per answer, each under its question."""
    return ClaimEvidence(
        segmentation="answers-v1",
        segments=tuple(
            Segment(text=answer, unit=unit, tags={"question": f"question {unit}"})
            for unit, answer in enumerate(answers)
        ),
        unit_material=material,
    )


async def stored_unit_run(
    host: EvalHost,
    template: EvalTemplate,
    cases: Sequence[Sequence[ClaimEvidence]],
    *,
    judge: FakeUnitJudge | None = None,
    candidate_model: str = "test/model",
    over: EvalRun | None = None,
) -> EvalRun:
    """A completed run of ``template``, its template and cases stored with it: one case per entry of ``cases``, one
    repeat per cut the entry holds, every unit judged through the real runner. ``over`` runs the cases of another run,
    so the two are two arms over the same cases.

    :return: The run as stored.
    """
    storage = host.storage
    off_loop(storage.save_template, template)
    ids = [str(uuid.uuid7()) for _ in cases] if over is None else over.test_case_ids
    stored = [EvalTestCase(id=case_id, template_id=template.id, scope_id=template.scope_id) for case_id in ids]
    for case in stored:
        off_loop(storage.save_test_case, case)
    run = make_eval_run(
        id=str(uuid.uuid7()),
        scope_id=template.scope_id,
        template_id=template.id,
        candidate_kind=FERRY_KIND,
        candidate_model=candidate_model,
        test_case_ids=[case.id for case in stored],
        k_runs=max(len(cuts) for cuts in cases),
        judge_model=UNIT_JUDGE,
        judge_asked_settings=JUDGE_REQUEST_SETTINGS,
    )
    # Its judges recorded as a launch records them: the unit dimensions' beside the rubric's.
    planned = off_loop(lambda: plan_judge(host, template, UNIT_JUDGE, judged_artifact=JudgedArtifact.DOCUMENT))
    run = run.model_copy(
        update={"effective_judges": dict(planned.effective_judges), "judge_config_ids": dict(planned.config_ids)}
    )
    off_loop(storage.save_eval_run, run)
    kind = FakeFerryKindByCase(
        {case.id: [ferry_output(cut) for cut in cuts] for case, cuts in zip(stored, cases, strict=True)}
    )
    await execute_run(
        host,
        run=run,
        template=template,
        test_cases=stored,
        judge_service=unit_judge_service(judge or FakeUnitJudge()),
        options=RunnerOptions(candidate_kinds={FERRY_KIND: lambda _cell: cast(CandidateKind, kind)}),
    )
    ended = off_loop(storage.load_eval_run, run.id, run.scope_id)
    assert ended is not None
    return ended
