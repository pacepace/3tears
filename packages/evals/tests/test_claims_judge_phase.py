"""Claim criteria graded in the judge phase: after the rubric dimensions, on the same judge, each under its own hold.

Every behaviour is driven through the real runner over a scripted judge that answers each call by the reply schema it
is sent, so nothing is spent and each reply is chosen. A cell carrying claim evidence is claim-graded whatever its kind
declares a judge reads. Every way a criterion fails is its own loss on the cell, never a judge error: the trial keeps
its pass and its rubric scores, and every other criterion stands. A ground call's failure, however it fails, costs
groundedness alone. A deadline inside a criterion loses the criteria not yet graded. Each criterion is priced before
any call, per step, and never spends past what the cap set aside for it. A trace that is not stored takes the claims
it would have backed with it. A claims call refused for the calling account stops the run, as a dimension's does.

A finished cell's lost criteria are re-judged from the claim evidence its trace stores: a lost one is graded again
whole, under the fingerprint the cell recorded for it or not at all, a completed grade is never asked again, and a
criterion whose tally waited on its trace is recomputed from the stored grade with no call. The grade records its
ground step's loss, so a recomputed tally loses groundedness alone, never truth. Claims calls replay by their prompt.

A stored cell graded under an earlier claim definition is graded again under today's only when asked
(``claims_definition="current"``): report first, naming both fingerprints and the price ceiling and spending nothing;
applied, the new grade, tally and fingerprint replace the old, which a ``ClaimRegrade`` keeps and no reader reads; a
second apply changes nothing; a cell that stored no documents is refused by name before anything is spent; and a
default re-grade leaves such a cell as it was. Through the app it applies as a spend: ``result_regrade_claims`` admits it
on its price under a required cap, refuses it with nothing spent over the cap, and runs it as a job that holds each
criterion to its ceiling and returns what it cost, touching the claim criteria alone: a failed judged dim stays as
stored. The grade it replaced stays on the trace, written with the new one,
so a result write lost after the trace's loses no grade and a retry never records the new grade as the one replaced;
and a run graded under an earlier definition pools with today's runs once graded again. One re-grade of a result
applies at a time, in any process, under the result's re-grade guard: a second applier is refused by name before any
call or write, a guard whose lease lapsed is taken over and its old holder writes nothing, a holder that renews keeps
it, and a re-grade releases it however it ends. A segment's text is held
trimmed of its outer whitespace, and its digest is of that trimmed text. The text is invented: a reading room's almanac
and its shelf notes.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import re
from datetime import timedelta
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from pydantic import ValidationError

from packages.evals.tests.factories import declared, make_eval_run, memory_storage
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.lease_support import LIVE_HOLDER_LEASE_S, ClockedStore, until
from packages.evals.tests.off_loop import off_loop
from threetears.evals.actions import Caller, eval_catalogue, standard_tools
from threetears.evals.analysis.agreement import claim_judge_keys
from threetears.evals.analysis.bundle.measures import RECORD_CARRIERS
from threetears.evals.analysis.lenses.program_budget import ResultSpend, compute_program_budget
from threetears.evals.kernel import EvalStorage
from threetears.evals.kernel.candidate_kind import (
    CandidateKind,
    CandidateOutput,
    CellSink,
    CellSpanWindow,
    VariantConfig,
)
from threetears.evals.kernel.cassettes import CellCassettes
from threetears.evals.kernel.claims.readings import claim_judge_config_id, claim_readings
from threetears.evals.kernel.claims import grading as grading_module
from threetears.evals.kernel.claims.grading import (
    CriterionLoss,
    claim_payload_bytes,
    criterion_ceiling,
    criterion_fingerprint,
    criterion_steps,
    grade_tally,
)
from threetears.evals.kernel.errors import ConflictError, ValidationFailedError
from threetears.evals.kernel.host.apparatus import ReplayMiss
from threetears.evals.kernel.host.eval_host import EvalHost
from threetears.evals.kernel.identity import IDENTITY_VERSION, DerivedVariantIdentity, compute_variant_key
from threetears.evals.kernel.provider import withhold_failure_detail
from threetears.evals.kernel.scoring import claim_cuts, claim_definitions, pass_hat_k_cell
from threetears.evals.ops import JobsStarted, OpsHost, await_job
from threetears.evals.run import Regrade
from threetears.evals.run import RegradedCriterion, regrade
from threetears.evals.run.budget import AccountExhaustedError, BudgetStoppedError, EvalRunCostCap
from threetears.evals.run.judge import JUDGE_REQUEST_SETTINGS
from threetears.evals.run.judge_service import JudgeService
from threetears.evals.run.launch import build_judge_service
from threetears.evals.run import guarded_regrade as guarded_regrade_module
from threetears.evals.run import rejudge as rejudge_module
from threetears.evals.run.rejudge import apply_claim_regrade, current_claim_inputs
from threetears.evals.run.lifecycle import rejudge_result
from threetears.evals.run import runner as runner_module
from threetears.evals.run.runner import (
    RunnerOptions,
    StoredCell,
    StoredCells,
    execute_run,
    judge_witnessed_output,
    run_one_result,
)
from threetears.evals.run.witnessed import WitnessedJudging, record_witnessed_cell, stamp_witnessed_judge
from threetears.evals.schema import Segment, TextMap, TextMapPiece
from threetears.evals.schema.call_inputs import current_call_inputs
from threetears.evals.schema.completion import (
    BoundCompletionClient,
    CompletionClient,
    CompletionProtocolDefect,
    ProviderFailure,
    ProviderFailureDescriber,
)
from threetears.evals.schema import models as models_module
from threetears.evals.schema.models import (
    CLAIM_LOSS_REASON_CHARS,
    BudgetStop,
    ClaimCriterion,
    ClaimEvidence,
    ClaimGrade,
    EvalTemplate,
    EvalTestCase,
    EvalTrace,
    EvidenceDocument,
    HoldRefusal,
    JudgedArtifact,
    JudgeEvidence,
    PageBudget,
    RepairBudget,
    RubricDim,
    WebBudget,
)
from threetears.evals.schema.job_lease import DEFAULT_JOB_LEASE_S, JobLease
from threetears.evals.schema.regrade_guard import EvalRegradeGuard, regrade_guard_doc_id
from threetears.evals.schema.reference import ReferenceEntity, ReferenceFact, ReferenceKey
from threetears.evals.schema.values import SweepableValue
from threetears.evals.storage import InMemoryDocumentStore
from threetears.evals.testing.recorded_completions import RecordedCompletions

_KIND = "claims-single-shot"
_JUDGE = "scripted/claims-judge"
_CRITERION = "almanac.claims"

_SENTENCE = "The Lantern Almanac was first printed in 1921."

_SEGMENTS = (Segment(text="Welcome back to the reading room."), Segment(text=_SENTENCE, unit=0))

#: The shelf notes the candidate itself was given: what grounds its claim.
_NOTES = EvidenceDocument(
    id="shelf-notes",
    provenance="run",
    title="Shelf notes",
    text="The Lantern Almanac was first printed in 1921, by a small press.",
)

_EVIDENCE = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(_NOTES,))

_KEY = ReferenceKey(
    core=(
        ReferenceEntity(
            name="The Lantern Almanac",
            facts=(ReferenceFact(claim=_SENTENCE, source_url="https://example.org/almanac"),),
        ),
    )
)

_LISTED = {
    "segment": 1,
    "claim": _SENTENCE,
    "excerpt": _SENTENCE.rstrip("."),
    "specific": True,
    "hedged": False,
    "attributed": False,
    "scope": "world",
    "restates": None,
}


def _criterion(name: str = _CRITERION, **overrides: Any) -> ClaimCriterion:
    fields: dict[str, Any] = {
        "name": name,
        "grounded_in": ("run",),
        "pages": PageBudget(per_document_chars=2000, total_chars=4000, window_chars=1000),
        "repairs": RepairBudget(rounds=2, max_items_per_cell=4),
        "judge": "builtin",
    }
    fields.update(overrides)
    return ClaimCriterion(**fields)


def _template(*criteria: ClaimCriterion, rubric: tuple[RubricDim, ...] = ()) -> EvalTemplate:
    return EvalTemplate(
        scope_id="u",
        name="almanac answers",
        intent="answer questions about the reading room's almanac",
        candidate_kind=_KIND,
        rubric=list(rubric),
        claim_criteria=list(criteria or (_criterion(),)),
    )


def _case(template: EvalTemplate) -> EvalTestCase:
    return EvalTestCase(template_id=template.id, scope_id="u", reference=_KEY)


@dataclass(frozen=True)
class _Reply:
    """One completion, shaped as the engine's completion port describes it."""

    content: str
    stop_reason: str = "end_turn"
    model: str = _JUDGE
    served_model: str | None = _JUDGE
    input_tokens: int | None = 400
    output_tokens: int | None = 80
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.002
    price_source: str | None = "scripted"
    temperature: float | None = None
    #: What the request was sent with, as the client reports it; a string is the wrong type, a defect.
    sent_settings: Any = None


#: A completion a real client returns with its ``sent_settings`` the wrong type: the host's defect, found on read.
_DEFECTIVE = "defective"


def _listing(*claims: dict[str, Any]) -> str:
    return json.dumps({"claims": list(claims)})


def _truth_supported() -> str:
    cited = {"ids": ["K1.1"], "stance": "supports", "subject": "The Lantern Almanac", "value": "1921"}
    return json.dumps({"claims": [{"claim": 0, "citations": [cited], "suspect": False}]})


def _ground_supported() -> str:
    cited = {"ids": ["S1.1"], "subject": "The Lantern Almanac", "value": "1921"}
    return json.dumps({"claims": [{"claim": 0, "citations": [cited]}]})


#: What each step answers by default: the claim listed, supported by the key, and grounded in the shelf notes.
_ANSWERS: dict[str, str] = {
    "claim_listing": _listing(_LISTED),
    "claim_truth": _truth_supported(),
    "claim_ground": _ground_supported(),
}


@dataclass
class _Park:
    """A claims call held mid-flight: ``reached`` is set when the call arrives, and it answers once ``go`` is set."""

    reached: asyncio.Event = field(default_factory=asyncio.Event)
    go: asyncio.Event = field(default_factory=asyncio.Event)


# parity-with: threetears.evals.schema.completion.BoundCompletionClient
@dataclass
class _FakeClaimsJudge:
    """Answers each call by the reply schema it is sent: a rubric dimension a 4, each claims step from its script.

    ``script`` maps a reply schema's name to what each call of it answers in turn (the last answers every later
    call), an exception it raises, ``hang`` for a call that never answers, or a :class:`_Park` for a call held until
    the test lets it answer as by default; a rubric dimension's (``judge_reply``) too, where scripted. Records every
    call's schema name, the inputs bound around it and the prompt it was sent.
    """

    script: dict[str, list[Any]] = field(default_factory=dict)
    usd_per_call: float | None = None
    model_name: str = _JUDGE
    asked: list[str] = field(default_factory=list)
    bound: list[tuple[str, Any]] = field(default_factory=list)
    sent: list[tuple[str, str]] = field(default_factory=list)

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        del system, user, response_format
        return self.usd_per_call

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        name = (response_format or {}).get("json_schema", {}).get("name", "")
        self.asked.append(name)
        self.sent.append((name, f"{system}\n{user}"))
        self.bound.append((name, current_call_inputs()))
        if name == "judge_reply" and name not in self.script:
            return _Reply(content=json.dumps({"reasoning": "reads well", "criteria_scores": {"doc.clarity": 4}}))
        answers = self.script.get(name) or [_ANSWERS[name]]
        answer = answers[min(self.asked.count(name), len(answers)) - 1]
        if answer == "hang":
            await asyncio.Event().wait()
        if isinstance(answer, _Park):
            answer.reached.set()
            await answer.go.wait()
            answer = _ANSWERS[name]
        if isinstance(answer, BaseException):
            raise answer
        if answer == _DEFECTIVE:
            return _Reply(content=_ANSWERS[name], sent_settings="fast")
        return _Reply(content=answer)

    async def aclose(self) -> None:
        """Nothing to release."""


# parity-with: threetears.evals.kernel.candidate_kind.CandidateKind
class _FakeClaimsKind:
    """A single-shot kind that hands back one canned output, claim evidence and all."""

    def __init__(self, output: CandidateOutput, *, judged_artifact: JudgedArtifact = JudgedArtifact.UNJUDGED) -> None:
        self.output = output
        self.judged_artifact = judged_artifact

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


def _output(*, judged: bool = False, evidence: ClaimEvidence | None = _EVIDENCE, inputs: Any = None) -> CandidateOutput:
    return CandidateOutput(
        output=[{"answer": _SENTENCE}],
        judge_evidence=(
            JudgeEvidence(case_material="the almanac's catalogue entry", artifact=_SENTENCE, inputs=inputs)
            if judged
            else None
        ),
        claim_evidence=evidence,
    )


def _service(judge: Any, describer: ProviderFailureDescriber = withhold_failure_detail) -> JudgeService:
    return JudgeService(client_factory=lambda model, temperature: judge, configs={}, failure_describer=describer)


_RUBRIC = (RubricDim(name="doc.clarity", description="reads clearly", scale="ordinal"),)

_MODEL_ONLY = {"model": SweepableValue.of("test/model", display="test/model")}


async def _cell(judge: Any, template: EvalTemplate, kind: _FakeClaimsKind) -> Any:
    return await run_one_result(
        toyhost_host(),
        template=template,
        test_case=_case(template),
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


async def test_a_cell_of_a_kind_graded_by_code_is_graded_by_its_templates_claim_criteria() -> None:
    judge = _FakeClaimsJudge()

    result, trace = await _cell(judge, _template(), _FakeClaimsKind(_output()))

    tally = result.claim_tallies[_CRITERION]
    (counts,) = tally.by_judge
    assert (tally.units, counts.asserted, counts.asserted_specific, counts.grounded_specific) == (1, 1, 1, 1)
    assert result.claim_failures == {} and result.judge_error is None and result.rubric_scores == []
    assert judge.asked == ["claim_listing", "claim_truth", "claim_ground"]
    grade = trace.claim_grades[_CRITERION]
    assert grade.criterion_fingerprint == tally.criterion_fingerprint
    assert [call.role for call in grade.calls] == ["extract", "truth", "ground"]
    assert trace.claim_evidence == _EVIDENCE
    assert grade.segment_sha256 == tuple(
        hashlib.sha256(segment.text.encode("utf-8")).hexdigest() for segment in _SEGMENTS
    ), "each segment once, by the SHA-256 of its text as stored"
    assert [(digest.document, digest.sha256) for digest in grade.documents] == [
        (_NOTES.id, hashlib.sha256(_NOTES.text.encode("utf-8")).hexdigest())
    ]
    (row,) = [row for row in result.usage if row.role == "judge"]
    assert row.call_count == 3, "every claims call is one of the cell's judge calls, billed in its judge rows"


async def test_a_lost_criterion_keeps_the_rubric_scores_and_never_reads_as_a_judge_error() -> None:
    judge = _FakeClaimsJudge(script={"claim_listing": ["not json"]})
    kind = _FakeClaimsKind(_output(judged=True), judged_artifact=JudgedArtifact.DOCUMENT)

    result, trace = await _cell(judge, _template(rubric=_RUBRIC), kind)

    assert result.claim_failures == {_CRITERION: "unreadable"} and result.claim_tallies == {}
    assert [score.dim for score in result.rubric_scores] == ["doc.clarity"]
    assert result.judge_error is None, "a criterion's loss is never a judge error, which would exclude the trial"
    assert judge.asked == ["judge_reply", "claim_listing", "claim_listing", "claim_listing"], "dims first"
    assert trace.claim_grades == {} and trace.claim_evidence == _EVIDENCE
    first, *again = trace.claim_losses[_CRITERION].calls
    assert first.reason is None and len(again) == 2, "each listing asked again keeps why the last could not be read"
    assert all(call.step == "extract" and call.reason for call in again)


async def test_a_provider_failing_a_call_loses_that_criterion_and_every_other_is_graded() -> None:
    judge = _FakeClaimsJudge(
        script={"claim_listing": [ConnectionError("the provider is unavailable"), _ANSWERS["claim_listing"]]}
    )
    template = _template(_criterion("almanac.first"), _criterion("almanac.second"))

    result, _ = await _cell(judge, template, _FakeClaimsKind(_output()))

    assert result.claim_failures == {"almanac.first": "provider_error"}
    assert set(result.claim_tallies) == {"almanac.second"}


@pytest.mark.parametrize(
    "failure",
    [
        ConnectionError("the provider is unavailable"),
        _DEFECTIVE,
        "not json",
    ],
    ids=["provider", "protocol_defect", "unreadable"],
)
async def test_a_ground_call_failing_costs_groundedness_alone_and_truth_stands(failure: Any) -> None:
    judge = _FakeClaimsJudge(script={"claim_ground": [failure]})

    result, trace = await _cell(judge, _template(), _FakeClaimsKind(_output()))

    tally = result.claim_tallies[_CRITERION]
    (counts,) = tally.by_judge
    expected = {"not json": "unreadable", _DEFECTIVE: "protocol_defect"}.get(failure, "provider_error")
    assert tally.ground_loss == expected, "a host's broken client is named as its defect, never a provider's failure"
    assert (counts.asserted, counts.grounded_specific) == (1, 0), "the truth counts stand; nothing is grounded"
    assert trace.claim_grades[_CRITERION].claims[0].verdict == "supported"
    if isinstance(failure, ConnectionError):
        # The provider's message is the provider's: the record keeps the calls, and no failure text.
        record = trace.claim_losses[_CRITERION]
        assert record.failure is None and "unavailable" not in record.model_dump_json()
    if failure == _DEFECTIVE:
        (row,) = [row for row in result.usage if row.role == "judge"]
        assert row.call_count == 3, "the defective completion is billed, once"


async def test_a_completion_breaking_the_protocol_in_a_truth_call_fails_the_run() -> None:
    judge = _FakeClaimsJudge(script={"claim_truth": [_DEFECTIVE]})

    with pytest.raises(CompletionProtocolDefect):
        await _cell(judge, _template(), _FakeClaimsKind(_output()))


async def test_a_run_a_claims_completion_breaks_records_its_cell_with_what_it_spent_and_fails() -> None:
    judge = _FakeClaimsJudge(script={"claim_listing": [_DEFECTIVE]})
    template = _template()
    host = toyhost_host()
    case = _case(template)
    run = make_eval_run(
        scope_id="u", template_id=template.id, candidate_kind=_KIND, test_case_ids=[case.id], judge_model=_JUDGE
    )
    off_loop(host.storage.save_eval_run, run)
    kind = _FakeClaimsKind(_output())

    with pytest.raises(CompletionProtocolDefect):
        await execute_run(
            host,
            run=run,
            template=template,
            test_cases=[case],
            judge_service=_service(judge),
            options=RunnerOptions(candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}),
        )

    (result,) = off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)
    (row,) = [row for row in result.usage if row.role == "judge"]
    assert (row.call_count, row.cost_usd) == (1, 0.002), "the defective call is billed once, and counted"
    assert result.cost_usd == 0.002
    assert result.claim_failures == {_CRITERION: "provider_error"}
    assert result.infra_error is not None and "CompletionProtocolDefect" in result.infra_error


async def test_the_extractions_repairs_count_against_the_criterions_repair_budget() -> None:
    misquoted = {**_LISTED, "excerpt": "The Lantern Almanac was first bound in 1921"}
    judge = _FakeClaimsJudge(script={"claim_listing": [_listing(_LISTED, misquoted)]})
    template = _template(_criterion(repairs=RepairBudget(rounds=2, max_items_per_cell=0)))

    result, trace = await _cell(judge, template, _FakeClaimsKind(_output()))

    assert judge.asked == ["claim_listing", "claim_truth", "claim_ground"], "a budget of no items asks none again"
    assert result.claim_failures == {} and result.claim_tallies[_CRITERION].dropped == 1
    (dropped,) = trace.claim_grades[_CRITERION].dropped
    assert dropped.failure.startswith("its excerpt is not in segment 1"), "the failure that dropped it is kept"
    assert dropped.failure.endswith("; never asked again: the step's 0 repairs were spent")


async def test_an_item_the_extraction_cannot_repair_is_dropped_stored_and_read_and_the_criterion_graded() -> None:
    misquoted = {**_LISTED, "excerpt": "The Lantern Almanac was first bound in 1921"}
    again = json.dumps({key: value for key, value in misquoted.items() if key != "segment"})
    judge = _FakeClaimsJudge(script={"claim_listing": [_listing(_LISTED, misquoted)], "claim_repair": [again]})
    host, result, _ = await _stored_cell(judge, _template(), _FakeClaimsJudge())

    stored = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored is not None
    (dropped,) = stored.claim_grades[_CRITERION].dropped
    assert (dropped.segment, dropped.excerpt) == (1, misquoted["excerpt"]), "kept as the model last gave it"
    assert dropped.failure.startswith("its excerpt is not in segment 1")
    assert judge.asked.count("claim_repair") == 2, "asked again for both rounds before it was dropped"
    tally = result.claim_tallies[_CRITERION]
    assert (tally.dropped, tally.dropped_specific) == (1, 1) and result.claim_failures == {}
    readings = claim_readings(_CRITERION, tally, grounded=True)
    assert readings[f"{_CRITERION}_dropped"] == 1.0
    assert readings[f"{_CRITERION}_grounded_share"] == 0.5, "the dropped item is in the denominator, the lower bound"
    assert readings[f"{_CRITERION}_grounded_share_resolved"] == 1.0, "and left out of the upper bound"


async def test_a_criterion_records_the_claim_step_that_lost_it_and_a_loss_no_step_made_records_none() -> None:
    template = _template(_criterion(repairs=RepairBudget(rounds=2, max_items_per_cell=1)))
    truth, _ = await _cell(_spends_its_truth_repairs(), template, _FakeClaimsKind(_output()))
    listing, _ = await _cell(
        _FakeClaimsJudge(script={"claim_listing": ["not json"]}), template, _FakeClaimsKind(_output())
    )
    provider, _ = await _cell(
        _FakeClaimsJudge(script={"claim_listing": [ConnectionError("unavailable")]}),
        template,
        _FakeClaimsKind(_output()),
    )

    assert (truth.claim_failures, truth.claim_failure_steps) == (
        {_CRITERION: "repair_budget_spent"},
        {_CRITERION: "truth"},
    )
    assert (listing.claim_failures, listing.claim_failure_steps) == (
        {_CRITERION: "unreadable"},
        {_CRITERION: "extract"},
    )
    assert (provider.claim_failures, provider.claim_failure_steps) == ({_CRITERION: "provider_error"}, {})


#: A truth answer citing a key fact the step never showed: a fault every repair is asked to fix.
_MISCITED = {"ids": ["K9.1"], "stance": "supports", "subject": "The Lantern Almanac", "value": "1921"}

#: What the truth step names to the model when an answer cites ``K9``.
_MISCITED_FAULT = (
    "it cites K9.1, which is no sentence, row or title shown for this claim; cite only ids of the evidence shown for it"
)


async def test_a_cell_its_truth_repairs_lose_keeps_every_call_it_made_with_the_failure_each_repair_named() -> None:
    truth = json.dumps({"claims": [{"claim": 0, "citations": [_MISCITED], "suspect": False}]})
    repaired = json.dumps({"citations": [_MISCITED], "suspect": False})
    judge = _FakeClaimsJudge(script={"claim_truth": [truth], "claim_truth_repair": [repaired]})
    template = _template(_criterion(repairs=RepairBudget(rounds=2, max_items_per_cell=1)))

    result, trace = await _cell(judge, template, _FakeClaimsKind(_output()))

    assert result.claim_failures == {_CRITERION: "repair_budget_spent"} and trace.claim_grades == {}
    calls = trace.claim_losses[_CRITERION].calls
    assert [(call.step, call.role, call.reason) for call in calls] == [
        ("extract", "extract", None),
        ("truth", "truth", None),
        ("truth", "repair", _MISCITED_FAULT),
    ], "the lost cell keeps each call its budget paid for, the repair naming the failure it was asked to fix"
    assert {call.served_model for call in calls} == {_JUDGE}
    assert trace.claim_losses[_CRITERION].failure == (
        f"the claim verifier would ask 1 truth claim(s) again with 1 of the step's 1 repairs spent: truth claim 0: "
        f"{_MISCITED_FAULT}"
    ), "the step stopped before its next round, and the failure that stopped it is kept"


async def test_a_cell_lost_after_its_last_round_keeps_the_failure_of_the_last_answer_not_the_one_repaired() -> None:
    other = {**_MISCITED, "ids": ["K8.1"]}
    truth = json.dumps({"claims": [{"claim": 0, "citations": [_MISCITED], "suspect": False}]})
    repaired = json.dumps({"citations": [other], "suspect": False})
    judge = _FakeClaimsJudge(script={"claim_truth": [truth], "claim_truth_repair": [repaired]})
    template = _template(_criterion(repairs=RepairBudget(rounds=1, max_items_per_cell=4)))

    result, trace = await _cell(judge, template, _FakeClaimsKind(_output()))

    assert result.claim_failures == {_CRITERION: "repair_budget_spent"}
    record = trace.claim_losses[_CRITERION]
    assert record.calls[-1].reason == _MISCITED_FAULT, "the repair was asked to fix the first fault"
    assert record.failure == (
        "the claim verifier could not repair 1 claim(s) in 1 round(s): truth claim 0: it cites K8.1, which is no "
        "sentence, row or title shown for this claim; cite only ids of the evidence shown for it"
    ), "the failure kept is the repaired answer's own, which no call named"


async def test_a_truth_reply_asked_again_after_it_could_not_be_read_keeps_why_it_could_not() -> None:
    truth = json.dumps({"claims": [{"claim": 0, "citations": [_MISCITED], "suspect": False}]})
    repaired = json.dumps({"citations": [_MISCITED], "suspect": False})
    judge = _FakeClaimsJudge(script={"claim_truth": ["not json", truth], "claim_truth_repair": [repaired]})
    template = _template(_criterion(repairs=RepairBudget(rounds=2, max_items_per_cell=1)))

    result, trace = await _cell(judge, template, _FakeClaimsKind(_output()))

    assert result.claim_failures == {_CRITERION: "repair_budget_spent"}
    first, again = trace.claim_losses[_CRITERION].calls[1:3]
    assert (first.step, first.role, first.reason) == ("truth", "truth", None)
    assert (again.step, again.role) == ("truth", "truth") and again.reason, "the reply asked again names why"


async def test_a_fault_past_the_records_cap_is_cut_and_the_criterion_keeps_its_own_loss() -> None:
    # Recording must never change a grade's outcome: a fault longer than the cap is cut, never refused by the record.
    long = {**_MISCITED, "ids": ["K" + "9" * (CLAIM_LOSS_REASON_CHARS + 100) + ".1"]}
    truth = json.dumps({"claims": [{"claim": 0, "citations": [long], "suspect": False}]})
    repaired = json.dumps({"citations": [long], "suspect": False})
    judge = _FakeClaimsJudge(script={"claim_truth": [truth], "claim_truth_repair": [repaired]})
    template = _template(_criterion(repairs=RepairBudget(rounds=2, max_items_per_cell=1)))

    result, trace = await _cell(judge, template, _FakeClaimsKind(_output()))

    assert result.claim_failures == {_CRITERION: "repair_budget_spent"}, "its own loss, never provider_error"
    record = trace.claim_losses[_CRITERION]
    reason = record.calls[-1].reason
    assert reason is not None and len(reason) == CLAIM_LOSS_REASON_CHARS and reason.startswith("it cites K999")
    assert record.failure is not None and len(record.failure) == CLAIM_LOSS_REASON_CHARS


async def test_a_cell_its_re_ask_loses_names_the_re_ask_as_the_step_that_spent_the_budget() -> None:
    # A suspect answer citing nothing about a key entity is asked again alone; that re-ask's repairs spend the budget.
    doubted = json.dumps({"claims": [{"claim": 0, "citations": [], "suspect": True}]})
    reask = json.dumps({"claims": [{"claim": 0, "citations": [_MISCITED]}]})
    repaired = json.dumps({"citations": [_MISCITED], "suspect": False})
    judge = _FakeClaimsJudge(
        script={"claim_truth": [doubted], "claim_reask": [reask], "claim_truth_repair": [repaired]}
    )
    template = _template(_criterion(repairs=RepairBudget(rounds=2, max_items_per_cell=1)))

    result, trace = await _cell(judge, template, _FakeClaimsKind(_output()))

    assert result.claim_failures == {_CRITERION: "repair_budget_spent"}
    assert [(call.step, call.role, call.reason) for call in trace.claim_losses[_CRITERION].calls] == [
        ("extract", "extract", None),
        ("truth", "truth", None),
        ("reask", "truth", None),
        ("reask", "repair", _MISCITED_FAULT),
    ]


async def test_a_ground_claim_its_repairs_leave_failing_is_stored_unresolved_and_the_step_stands() -> None:
    """The claim's ground citation fails its one repair: the cell keeps its ground step, the claim reads not grounded,
    and the trace stores the failure the repair named and the grader's last reply, with no loss to record."""
    miscited = {"ids": ["S9.1"], "subject": "The Lantern Almanac", "value": "1921"}
    ground = json.dumps({"claims": [{"claim": 0, "citations": [miscited]}]})
    repaired = json.dumps({"citations": [miscited]})
    judge = _FakeClaimsJudge(script={"claim_ground": [ground], "claim_ground_repair": [repaired]})
    template = _template(_criterion(repairs=RepairBudget(rounds=2, max_items_per_cell=1)))

    result, trace = await _cell(judge, template, _FakeClaimsKind(_output()))

    tally = result.claim_tallies[_CRITERION]
    (claim, *_) = trace.claim_grades[_CRITERION].claims
    assert result.claim_failures == {} and tally.ground_loss is None and trace.claim_losses == {}
    assert [call.role for call in trace.claim_grades[_CRITERION].calls] == ["extract", "truth", "ground", "repair"]
    assert (claim.grounded, claim.unresolved, claim.unresolved_reply) == (False, True, repaired)
    assert (
        claim.unresolved_failure
        == "it cites S9.1, which is no sentence, row or title shown for this claim; cite only ids of the evidence "
        "shown for it"
    )
    assert sum(entry.unresolved_specific for entry in tally.by_judge) == sum(
        entry.asserted_specific for entry in tally.by_judge
    )


async def test_a_cell_that_loses_nothing_stores_no_loss_record() -> None:
    judge = _FakeClaimsJudge()

    _, trace = await _cell(judge, _template(), _FakeClaimsKind(_output()))

    assert trace.claim_grades and trace.claim_losses == {}
    assert "claim_losses" not in trace.model_dump(mode="json"), "a trace with no loss is stored as before"


async def test_no_input_a_rubric_call_binds_reaches_a_claims_call() -> None:
    judge = _FakeClaimsJudge()
    kind = _FakeClaimsKind(
        _output(judged=True, inputs={"entry": "almanac-1921"}), judged_artifact=JudgedArtifact.DOCUMENT
    )

    await _cell(judge, _template(rubric=_RUBRIC), kind)

    rubric = [inputs for name, inputs in judge.bound if name == "judge_reply"]
    assert rubric and None not in rubric, "the control: the dim's call is bound to the inputs its evidence names"
    assert {inputs for name, inputs in judge.bound if name.startswith("claim_")} == {None}


async def test_a_cells_unit_material_reaches_the_unit_call_and_no_other_judge_or_claims_call() -> None:
    material = "The research found: the almanac moved to Lisbon in 1950."
    unit = RubricDim(name="doc.on_topic", description="the entry is about its work", scale="pass_fail")
    judge = _FakeClaimsJudge(
        script={
            "judge_reply": [
                json.dumps({"reasoning": "reads well", "criteria_scores": {"doc.clarity": 4}}),
                json.dumps({"reasoning": "on topic", "criteria_scores": {unit.name: "pass"}}),
            ]
        }
    )
    evidence = _EVIDENCE.model_copy(update={"unit_material": material})
    kind = _FakeClaimsKind(_output(judged=True, evidence=evidence), judged_artifact=JudgedArtifact.DOCUMENT)

    result, trace = await _cell(judge, _template(rubric=_RUBRIC).model_copy(update={"unit_rubric": [unit]}), kind)

    (scored,) = result.unit_scores[unit.name].units
    assert scored.score is not None and [score.dim for score in result.rubric_scores] == ["doc.clarity"]
    read_it = [(name, unit.name in prompt) for name, prompt in judge.sent if material in prompt]
    assert read_it == [("judge_reply", True)], "the unit dimension's call alone reads the unit material"
    assert {name for name, _ in judge.sent} == {"judge_reply", "claim_listing", "claim_truth", "claim_ground"}
    assert trace.claim_evidence == evidence, "stored on the trace, so the very call can be sent again"
    plain, _ = await _cell(_FakeClaimsJudge(), _template(), _FakeClaimsKind(_output()))
    assert result.claim_fingerprints == plain.claim_fingerprints, "no claim criterion's definition moves with it"


async def test_a_template_with_claim_criteria_needs_a_judge_and_a_web_budget_needs_a_web_search() -> None:
    template = _template()
    run = make_eval_run(scope_id="u", template_id=template.id, candidate_kind=_KIND, test_case_ids=["tc-1"])
    kind = _FakeClaimsKind(_output())

    with pytest.raises(ValueError, match="this run has no judge"):
        await execute_run(
            toyhost_host(),
            run=run,
            template=template,
            test_cases=[_case(template)],
            judge_service=None,
            options=RunnerOptions(candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}),
        )
    webbed = _template(
        _criterion(
            web=WebBudget(
                max_queries_per_claim=1, max_checked_per_cell=1, results_per_query=1, page_chars=100, window_chars=100
            )
        )
    )
    with pytest.raises(ValueError, match="this run has no web search"):
        await _cell(_FakeClaimsJudge(), webbed, kind)


async def _judged_run(
    judge: _FakeClaimsJudge,
    template: EvalTemplate,
    kind: _FakeClaimsKind,
    *,
    cap_usd: float | None = None,
    cell_timeout_s: float | None = None,
    host: EvalHost | None = None,
) -> tuple[Any, Any, BudgetStoppedError | None]:
    """One judged cell through the run loop, on ``host`` (a fresh toy host when None): its stored result, its stored
    trace, and the run's stop, if one."""
    host = host if host is not None else toyhost_host()
    case = _case(template)
    run = make_eval_run(
        scope_id="u", template_id=template.id, candidate_kind=_KIND, test_case_ids=[case.id], judge_model=_JUDGE
    )
    off_loop(host.storage.save_eval_run, run)
    cap = EvalRunCostCap(run.id, cap_usd, enabled=True) if cap_usd is not None else None
    stopped: BudgetStoppedError | None = None
    try:
        await execute_run(
            host,
            run=run,
            template=template,
            test_cases=[case],
            judge_service=_service(judge),
            options=RunnerOptions(
                candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)},
                **cast("dict[str, Any]", {"cell_timeout_s": cell_timeout_s} if cell_timeout_s is not None else {}),
            ),
            **cast("dict[str, Any]", {"budget_gate": cap.check, "on_cost": cap.record} if cap is not None else {}),
        )
    except BudgetStoppedError as error:
        stopped = error
    (result,) = off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)
    trace = off_loop(host.storage.load_eval_trace, result.id, result.scope_id)
    return result, trace, stopped


async def test_a_deadline_inside_a_criterion_loses_the_unfinished_criteria_and_the_rest_stands() -> None:
    judge = _FakeClaimsJudge(script={"claim_listing": [_ANSWERS["claim_listing"], "hang"]})
    kind = _FakeClaimsKind(_output(judged=True), judged_artifact=JudgedArtifact.DOCUMENT)
    template = _template(_criterion("almanac.first"), _criterion("almanac.second"), rubric=_RUBRIC)

    result, trace, _ = await _judged_run(judge, template, kind, cell_timeout_s=0.5)

    assert result.termination == "cell_timeout"
    assert result.claim_failures == {"almanac.second": "deadline"}
    assert set(result.claim_tallies) == {"almanac.first"} and set(trace.claim_grades) == {"almanac.first"}
    assert [score.dim for score in result.rubric_scores] == ["doc.clarity"], "the dims already settled stand"
    assert result.judge_error is None and result.infra_error is None, "the cell keeps its trial"


async def test_a_deadline_inside_the_claims_of_a_kind_graded_by_code_is_the_criterions_alone() -> None:
    judge = _FakeClaimsJudge(script={"claim_truth": ["hang"]})

    result, trace, _ = await _judged_run(judge, _template(), _FakeClaimsKind(_output()), cell_timeout_s=0.5)

    assert result.claim_failures == {_CRITERION: "deadline"}
    assert result.infra_error is None, "a deadline in the claims phase is the criterion's, never the rig's"
    assert trace.claim_evidence == _EVIDENCE
    assert [(call.step, call.role) for call in trace.claim_losses[_CRITERION].calls] == [("extract", "extract")], (
        "a criterion the deadline cut keeps the calls that returned before it"
    )


async def test_a_deadline_in_the_ground_step_costs_groundedness_alone_and_truth_stands() -> None:
    judge = _FakeClaimsJudge(script={"claim_ground": ["hang"]})

    result, trace, _ = await _judged_run(judge, _template(), _FakeClaimsKind(_output()), cell_timeout_s=0.5)

    assert result.termination == "cell_timeout" and result.claim_failures == {}
    tally = result.claim_tallies[_CRITERION]
    (counts,) = tally.by_judge
    assert tally.ground_loss == "deadline"
    assert (counts.asserted, counts.grounded_specific) == (1, 0), "truth stands; nothing is grounded"
    assert trace.claim_grades[_CRITERION].claims[0].verdict == "supported"


async def test_a_criterion_the_cap_has_no_room_for_is_lost_to_it_and_the_rubric_dims_are_judged() -> None:
    # Each call is priced at $0.30: the dim's two attempts fit a $1 cap, and the criterion's 21 calls do not.
    judge = _FakeClaimsJudge(usd_per_call=0.3)
    kind = _FakeClaimsKind(_output(judged=True), judged_artifact=JudgedArtifact.DOCUMENT)

    result, _, stopped = await _judged_run(judge, _template(rubric=_RUBRIC), kind, cap_usd=1.0)

    assert result.claim_failures == {_CRITERION: "cost_cap"}
    assert result.claim_failure_steps == {}, "the cap refused the criterion before any claim step"
    assert [score.dim for score in result.rubric_scores] == ["doc.clarity"] and not result.judging_set_aside
    assert not any(name.startswith("claim_") for name in judge.asked), "nothing of the criterion was asked"
    assert stopped is not None, "the cap had too little left, so the run starts no further cell"
    assert stopped.stops[0].cells_not_judged == 0, "the cell's dims were judged: it is no cell the cap left unjudged"


async def _stop_as_read(host: EvalHost, result: Any, stopped: BudgetStoppedError | None) -> tuple[BudgetStop, str]:
    """The run's cost-cap record, and run_get's text once the run is stored as its job manager stores a stopped run."""
    assert stopped is not None
    (stop,) = stopped.stops
    # The run loop alone leaves the run running with no lease, which a read settles lost: the stop is written over that
    # as the job manager writes it.
    run = off_loop(host.storage.load_eval_run, result.eval_run_id, "u")
    assert run is not None
    stop_written = {"status": "budget_stopped", "budget_stops": list(stopped.stops), "lost": None}
    off_loop(host.storage.save_eval_run, run.model_copy(update={**stop_written, "cancellation_reason": None}))
    (tool, *_) = eval_catalogue().mount_all(standard_tools())
    read = await tool.call(
        {"action": "run_get", "run_id": run.id},
        host=OpsHost.reading(host),
        caller=Caller(scope_id="u", identity="agent:reader"),
    )
    assert not read.is_error, read.text
    return stop, read.text


def _stopping_line(caplog: pytest.LogCaptureFixture) -> str:
    (stopping,) = [record.getMessage() for record in caplog.records if "stopping" in record.getMessage()]
    return stopping


async def test_a_criterion_the_cap_refuses_states_the_hold_it_asked_for_and_what_was_left_in_the_log_and_run_get(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An operator sizes the cap from the hold the refused criterion asked for: the stop record stores it, with what the
    cap had left and the criterion's name, the stop's log line states both, and run_get reads them back."""
    judge = _FakeClaimsJudge(usd_per_call=0.3)
    kind = _FakeClaimsKind(_output(judged=True), judged_artifact=JudgedArtifact.DOCUMENT)
    host = toyhost_host()

    with caplog.at_level(logging.WARNING, logger=runner_module.__name__):
        result, _, stopped = await _judged_run(judge, _template(rubric=_RUBRIC), kind, cap_usd=1.0, host=host)
    stop, read = await _stop_as_read(host, result, stopped)

    hold = criterion_ceiling(_criterion(), _EVIDENCE, key=_KEY, client=cast(CompletionClient, judge))
    assert hold is not None and hold > 1.0
    assert stop.refusal is not None
    assert (stop.refusal.phase, stop.refusal.criterion, stop.refusal.cause) == ("claim_criterion", _CRITERION, "short")
    assert stop.refusal.hold == pytest.approx(hold)
    # Nothing had landed and the dims' hold was released: what was left is the cap less the dims' one billed call.
    assert stop.refusal.left == pytest.approx(1.0 - 0.002)
    assert (
        f"claim criterion {_CRITERION!r} asked the cap to hold ${hold:.4f}, the most it can cost, and the cap had "
        "$0.9980 left for it"
    ) in _stopping_line(caplog)
    assert (
        f"the cap first refused claim criterion {_CRITERION}, which asked it to hold ${hold:.2f}, the most it could "
        "cost, with $1.00 of the cap left for it"
    ) in read, read


async def test_a_cap_refusing_an_unpriced_criterions_call_asks_no_later_criterion_and_counts_no_cell(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Unpriced, so each criterion's calls are sent one at a time while the run is within its $0.003 cap. Each call
    # costs $0.002: the extraction and the truth call go out, the ground call is refused, and the second criterion
    # is never asked.
    judge = _FakeClaimsJudge()
    template = _template(_criterion("almanac.first"), _criterion("almanac.second"))
    host = toyhost_host()

    with caplog.at_level(logging.WARNING, logger=runner_module.__name__):
        result, _, stopped = await _judged_run(judge, template, _FakeClaimsKind(_output()), cap_usd=0.003, host=host)
    stop, read = await _stop_as_read(host, result, stopped)

    assert judge.asked == ["claim_listing", "claim_truth"]
    assert result.claim_tallies["almanac.first"].ground_loss == "cost_cap", "truth stands; the cap cost groundedness"
    assert result.claim_failures == {"almanac.second": "cost_cap"}
    assert stop.cells_not_judged == 0
    # Unpriced and its spend reached the cap: no hold and no figure left, only why.
    assert stop.refusal == HoldRefusal(phase="claim_criterion", criterion="almanac.first", cause="unpriced_phase")
    assert (
        "claim criterion 'almanac.first' could not be priced, it was sent one call at a time, and the run's spend "
        "reached the cap"
    ) in _stopping_line(caplog)
    assert (
        "the cap first refused claim criterion almanac.first, which could not be priced; sent one call at a time, it "
        "was refused once the run's spend reached the cap"
    ) in read, read


# parity-with: threetears.evals.schema.completion.BoundCompletionClient
@dataclass
class _FakeUnpricedBillJudge(_FakeClaimsJudge):
    """Bills every claims call at no price: the provider reported none, so the cell's spend cannot be counted."""

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        reply = await super().generate(system=system, user=user, response_format=response_format)
        return dataclasses.replace(reply, cost_usd=None) if self.asked[-1].startswith("claim_") else reply


@pytest.mark.parametrize(
    ("usd_per_call", "asked"),
    [
        pytest.param(0.01, "asked the cap to hold $0.3000", id="a-priced-hold"),
        pytest.param(None, "could not be priced", id="an-unpriced-phase"),
    ],
)
async def test_a_criterion_refused_once_its_bill_cannot_be_priced_says_the_running_spend_could_not_be(
    caplog: pytest.LogCaptureFixture, usd_per_call: float | None, asked: str
) -> None:
    """The extraction's bill comes back unpriced, so the cell's running spend cannot be counted and the cap refuses the
    next call. A criterion admitted at a priced hold keeps that hold on its refusal, never stored as unpriced; one the
    judge could not price has none. Neither states a figure left, since nothing could be counted beside it."""
    judge = _FakeUnpricedBillJudge(usd_per_call=usd_per_call)
    host = toyhost_host()

    with caplog.at_level(logging.WARNING, logger=runner_module.__name__):
        result, _, stopped = await _judged_run(judge, _template(), _FakeClaimsKind(_output()), cap_usd=1.0, host=host)
    stop, read = await _stop_as_read(host, result, stopped)

    assert judge.asked == ["claim_listing"], "the call after the unpriced bill was refused"
    assert stop.refusal is not None
    assert (stop.refusal.cause, stop.refusal.criterion, stop.refusal.left) == ("unpriced_running", _CRITERION, None)
    assert stop.refusal.hold == (None if usd_per_call is None else pytest.approx(30 * usd_per_call))
    line = _stopping_line(caplog)
    assert f"claim criterion {_CRITERION!r} {asked}, and the running cells' spend could not be priced" in line, line
    assert "while the running cells' spend could not be priced, so the cap could count nothing beside it" in read, read
    assert ("asked it to hold $0.30" in read) is (usd_per_call is not None), read


@dataclass
class _BytePricedJudge(_FakeClaimsJudge):
    """Prices a call by the bytes it sends, so a call whose prompt outgrows what it was admitted at costs more."""

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        del response_format
        return (len(system.encode()) + len(user.encode())) * 1e-6


async def test_a_criterion_never_spends_past_the_ceiling_it_was_admitted_at() -> None:
    # The extractor states its claim at a length no text of this size gives: the truth call that would echo it is
    # priced past what the criterion's hold set aside for it, so it is not sent.
    padded = {**_LISTED, "claim": _SENTENCE + " " + "And so on. " * 100_000}
    judge = _BytePricedJudge(script={"claim_listing": [_listing(padded)]})

    result, _, stopped = await _judged_run(judge, _template(), _FakeClaimsKind(_output()), cap_usd=50.0)

    assert result.claim_failures == {_CRITERION: "hold_exceeded"}, "the price's miss, never the cap's"
    assert judge.asked == ["claim_listing"], "the call past the hold was refused before it was sent"
    assert stopped is None, "the run's cap had room: no cell after it is kept from running"


def test_a_criterion_is_priced_per_step_each_with_its_own_repair_budget() -> None:
    judge = _FakeClaimsJudge(usd_per_call=1.0)
    # Two batches (one unit, and the segment outside any unit), three attempts each, and four repairs per step:
    # the extraction 3 + 4, the truth step 2 x 3 + 4 and, since the key states a fact, its one re-ask of three
    # attempts, the ground step 2 x 3 + 4.
    assert criterion_ceiling(_criterion(), _EVIDENCE, key=_KEY, client=cast(CompletionClient, judge)) == 7 + 13 + 10
    assert (
        criterion_ceiling(_criterion(grounded_in=None), _EVIDENCE, key=_KEY, client=cast(CompletionClient, judge))
        == 7 + 13
    )
    assert (
        criterion_ceiling(_criterion(grounded_in=None), _EVIDENCE, key=None, client=cast(CompletionClient, judge))
        == 7 + 10
    )
    assert (
        criterion_ceiling(_criterion(), _EVIDENCE, key=_KEY, client=cast(CompletionClient, _FakeClaimsJudge())) is None
    )


def test_a_criterions_fingerprint_moves_with_its_definition_and_never_with_its_model() -> None:
    def fingerprint(criterion: ClaimCriterion, model: str) -> str:
        return criterion_fingerprint(
            criterion, *criterion_steps(criterion, cast(CompletionClient, _FakeClaimsJudge(model_name=model)))
        )

    base = fingerprint(_criterion(), _JUDGE)
    assert fingerprint(_criterion(), "scripted/another-judge") == base
    assert fingerprint(_criterion(guidance="An almanac's edition is a claim."), _JUDGE) != base
    assert fingerprint(_criterion(repairs=RepairBudget(rounds=1, max_items_per_cell=4)), _JUDGE) != base


async def test_a_witnessed_cell_is_claim_graded_after_its_dims() -> None:
    judge = _FakeClaimsJudge()
    template = _template(rubric=_RUBRIC)

    judged, judge_ms = await judge_witnessed_output(
        template=template,
        test_case=_case(template),
        output=_output(judged=True),
        goal_outcomes=[],
        judged_artifact=JudgedArtifact.DOCUMENT,
        judge_service=_service(judge),
        concurrency=1,
        eval_run_id="run-1",
    )

    assert judged is not None and judge_ms is not None
    assert judged.claims is not None and set(judged.claims.tallies) == {_CRITERION}
    assert judge.asked == ["judge_reply", "claim_listing", "claim_truth", "claim_ground"]


class _TraceRefusingStore(InMemoryDocumentStore):
    """An in-memory store that refuses every trace write, as a store over its row limit would."""

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        if document.get("doc_type") == "eval_trace":
            raise RuntimeError("the row is over the store's size limit")
        super().upsert(document, if_match=if_match, create_only=create_only)


class _ReadFailsAfterTraceStore(InMemoryDocumentStore):
    """An in-memory store whose reads fail once a trace has landed, as a store whose reads went down would."""

    def __init__(self) -> None:
        super().__init__()
        self.traced = False

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        super().upsert(document, if_match=if_match, create_only=create_only)
        self.traced = self.traced or document.get("doc_type") == "eval_trace"

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        if self.traced:
            raise RuntimeError("the store's reads are down")
        return super().get_with_etag(doc_id, scope_id)


async def test_a_read_failing_after_the_row_and_trace_landed_leaves_its_claims_pending_never_lost() -> None:
    result, trace = await _graded_cell()
    store = _ReadFailsAfterTraceStore()

    off_loop(EvalStorage(store).save_run_cell, result, trace)

    store.traced = False
    stored = off_loop(EvalStorage(store).load_eval_result, result.id, result.scope_id)
    assert stored is not None, "the write did not fail: the row and its trace landed"
    assert stored.claim_failures == {_CRITERION: "trace_pending"} and stored.claim_tallies == {}
    loaded = off_loop(EvalStorage(store).load_eval_trace, result.id, result.scope_id)
    assert loaded is not None and set(loaded.claim_grades) == {_CRITERION}, "its grade is stored: recoverable"
    assert claim_readings(_CRITERION, "trace_pending", grounded=True) == {}, "not yet known reads no reading"
    assert claim_readings(_CRITERION, "trace_lost", grounded=True) == {f"{_CRITERION}_lost": 1.0}


class _TraceRefusingThenReadlessStore(_TraceRefusingStore):
    """Refuses every trace write, and every read after one: a store that went down as the trace was written."""

    def __init__(self) -> None:
        super().__init__()
        self.refused = False

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        self.refused = self.refused or document.get("doc_type") == "eval_trace"
        super().upsert(document, if_match=if_match, create_only=create_only)

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        if self.refused:
            raise RuntimeError("the store's reads are down")
        return super().get_with_etag(doc_id, scope_id)


async def test_a_failed_trace_whose_loss_could_not_be_written_leaves_its_claims_pending() -> None:
    result, trace = await _graded_cell()
    store = _TraceRefusingThenReadlessStore()

    off_loop(EvalStorage(store).save_run_cell, result, trace)

    store.refused = False
    stored = off_loop(EvalStorage(store).load_eval_result, result.id, result.scope_id)
    assert stored is not None and stored.claim_failures == {_CRITERION: "trace_pending"}


async def _graded_cell() -> tuple[Any, Any]:
    return cast("tuple[Any, Any]", await _cell(_FakeClaimsJudge(), _template(), _FakeClaimsKind(_output())))


@pytest.mark.parametrize("write", ["save_run_cell", "save_eval_result"])
async def test_a_trace_that_is_not_stored_takes_the_claims_it_backs_with_it(write: str) -> None:
    result, trace = await _graded_cell()
    refusing = EvalStorage(_TraceRefusingStore())

    off_loop(getattr(refusing, write), result, trace)

    stored = off_loop(refusing.load_eval_result, result.id, result.scope_id)
    assert stored is not None
    assert stored.claim_tallies == {} and stored.claim_failures == {_CRITERION: "trace_lost"}
    assert stored.has_trace, "the cell produced a trace, which reads missing"


@pytest.mark.parametrize("write", ["save_run_cell", "save_eval_result"])
async def test_a_stored_trace_keeps_the_claims_it_backs(write: str) -> None:
    result, trace = await _graded_cell()
    storage, _ = memory_storage()

    off_loop(getattr(storage, write), result, trace)

    stored = off_loop(storage.load_eval_result, result.id, result.scope_id)
    assert stored is not None and stored.claim_tallies == result.claim_tallies and stored.claim_failures == {}
    loaded = off_loop(storage.load_eval_trace, result.id, result.scope_id)
    assert loaded is not None and loaded.claim_grades == trace.claim_grades


# =============================================================================
# The grade records its ground step's loss; the cell records every due criterion's fingerprint
# =============================================================================


async def test_a_grade_records_its_lost_ground_step_so_its_tally_is_recomputed_from_the_grade_alone() -> None:
    template = _template()
    lost, lost_trace = await _cell(
        _FakeClaimsJudge(script={"claim_ground": ["not json"]}), template, _FakeClaimsKind(_output())
    )
    whole, whole_trace = await _cell(_FakeClaimsJudge(), template, _FakeClaimsKind(_output()))
    (criterion,) = template.claim_criteria

    grade = lost_trace.claim_grades[_CRITERION]
    assert grade.ground_loss == "unreadable"
    assert (
        grade_tally(grade, lost_trace.claim_evidence, criterion, derivation=None, cut=None)
        == lost.claim_tallies[_CRITERION]
    )
    assert whole_trace.claim_grades[_CRITERION].ground_loss is None
    assert (
        grade_tally(
            whole_trace.claim_grades[_CRITERION], whole_trace.claim_evidence, criterion, derivation=None, cut=None
        )
        == (whole.claim_tallies[_CRITERION])
    )
    with pytest.raises(ValueError, match="grounded"):
        # The control: a grade that forgot its ground step's loss could not be read back at all.
        grade_tally(
            grade.model_copy(update={"ground_loss": None}),
            lost_trace.claim_evidence,
            criterion,
            derivation=None,
            cut=None,
        )


#: A candidate that said nothing in an output holding other parties' lines: claim evidence with no segment.
_SILENT = ClaimEvidence(segmentation="sentences-v1", segments=(), documents=None)


async def test_a_cell_whose_candidate_said_nothing_asks_nothing_and_is_tallied_silent_never_lost() -> None:
    """No segment: no claims call is made for any criterion, nothing is billed, the grade lists no claim, and the
    tally is silent with no unit and no claim, so the cell carries no claim reading and no loss. Undeclared documents
    under grounded_in cost a silent cell nothing either: there is no claim to ground."""
    judge = _FakeClaimsJudge()
    template = _template(_criterion("almanac.first"), _criterion("almanac.second", grounded_in=None))

    result, trace = await _cell(judge, template, _FakeClaimsKind(_output(evidence=_SILENT)))

    assert judge.asked == [], "a cell with nothing said makes no judge call"
    assert result.claim_failures == {} and result.judge_error is None
    for name, criterion in zip(("almanac.first", "almanac.second"), template.claim_criteria, strict=True):
        tally = result.claim_tallies[name]
        assert (tally.silent, tally.units, tally.by_judge, tally.ground_loss) == (True, 0, (), None)
        assert claim_readings(name, tally) == {}, "no reading, never a count of 0 false claims"
        grade = trace.claim_grades[name]
        assert (grade.calls, grade.claims) == ((), ())
        assert grade_tally(grade, trace.claim_evidence, criterion, derivation=None, cut=None) == tally
    assert not [row for row in result.usage if row.role == "judge" and row.call_count]


async def test_a_silent_cell_is_neither_admitted_against_the_cap_nor_lost_to_it() -> None:
    # Each call is priced at $0.30, so a criterion that asked anything would not fit what the dims leave of $1.
    judge = _FakeClaimsJudge(usd_per_call=0.3)
    kind = _FakeClaimsKind(_output(judged=True, evidence=_SILENT), judged_artifact=JudgedArtifact.DOCUMENT)

    result, _, _ = await _judged_run(judge, _template(rubric=_RUBRIC), kind, cap_usd=1.0)

    assert result.claim_failures == {} and result.claim_tallies[_CRITERION].silent
    assert judge.asked == ["judge_reply"]


async def test_output_with_no_claim_evidence_is_refused_and_evidence_with_no_segment_is_not() -> None:
    """None is a kind that forgot, and no reader could tell it from silence: it is refused before the judge is paid.
    No segment is the candidate's silence, which is graded."""
    with pytest.raises(ValueError, match="rendered no claim_evidence"):
        await _cell(_FakeClaimsJudge(), _template(), _FakeClaimsKind(_output(evidence=None)))
    result, _ = await _cell(_FakeClaimsJudge(), _template(), _FakeClaimsKind(_output(evidence=_SILENT)))
    assert result.claim_tallies[_CRITERION].silent


async def test_undeclared_documents_under_grounded_in_lose_the_ground_step_alone_and_truth_stands() -> None:
    """Evidence with documents None under grounded_in is graded: no ground call is made, the grade and its tally
    record the ground step lost as documents_undeclared, and the truth counts are those of the declared cell."""
    judge = _FakeClaimsJudge()
    undeclared = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=None)

    result, trace = await _cell(judge, _template(), _FakeClaimsKind(_output(evidence=undeclared)))
    declared, _ = await _cell(_FakeClaimsJudge(), _template(), _FakeClaimsKind(_output()))

    assert judge.asked == ["claim_listing", "claim_truth"], "no ground call"
    tally = result.claim_tallies[_CRITERION]
    assert (tally.ground_loss, tally.documents_declared, tally.silent) == ("documents_undeclared", False, False)
    assert result.claim_failures == {}, "a ground loss is the tally's, never the criterion's"
    (counts,), (whole,) = tally.by_judge, declared.claim_tallies[_CRITERION].by_judge
    assert (counts.asserted, counts.asserted_contradicted) == (whole.asserted, whole.asserted_contradicted)
    assert counts.grounded_specific == 0
    readings = claim_readings(_CRITERION, tally)
    assert f"{_CRITERION}_grounded_share" not in readings and readings[f"{_CRITERION}_ground_lost"] == 1.0
    grade = trace.claim_grades[_CRITERION]
    assert grade.ground_loss == "documents_undeclared" and grade.claims[0].verdict == "supported"
    (criterion,) = _template().claim_criteria
    assert grade_tally(grade, trace.claim_evidence, criterion, derivation=None, cut=None) == tally
    assert trace.claim_losses == {}, "a ground step never asked failed at nothing, so no call is kept for it"


async def test_a_cell_records_each_due_criterions_fingerprint_whether_it_was_graded_or_lost() -> None:
    judge = _FakeClaimsJudge(
        script={"claim_listing": [ConnectionError("the provider is unavailable"), _ANSWERS["claim_listing"]]}
    )
    template = _template(_criterion("almanac.first"), _criterion("almanac.second", guidance="Editions are claims."))

    result, _ = await _cell(judge, template, _FakeClaimsKind(_output()))

    expected = {
        c.name: criterion_fingerprint(c, *criterion_steps(c, cast(CompletionClient, judge)))
        for c in template.claim_criteria
    }
    assert result.claim_failures == {"almanac.first": "provider_error"}
    assert result.claim_fingerprints == expected and len(set(expected.values())) == 2
    assert result.claim_tallies["almanac.second"].criterion_fingerprint == expected["almanac.second"]


async def test_a_cell_cut_before_its_criteria_finished_still_records_their_fingerprints() -> None:
    judge = _FakeClaimsJudge(script={"claim_listing": ["hang"]})
    template = _template(_criterion("almanac.first"), _criterion("almanac.second"))

    result, _, _ = await _judged_run(judge, template, _FakeClaimsKind(_output()), cell_timeout_s=0.5)

    assert result.claim_failures == {"almanac.first": "deadline", "almanac.second": "deadline"}
    assert set(result.claim_fingerprints) == {"almanac.first", "almanac.second"}


# =============================================================================
# A claims call refused for the calling account stops the run
# =============================================================================


class _AccountRefused(Exception):
    """What a provider raises when it refuses the calling account: out of credit."""


def _account_describer(exc: BaseException) -> ProviderFailure:
    return ProviderFailure(
        "HTTP 402: no credit left",
        payload_withheld=False,
        owner="account" if isinstance(exc, _AccountRefused) else "provider",
    )


async def _run_refused(judge: _FakeClaimsJudge, template: EvalTemplate) -> tuple[Any, BaseException | None]:
    """One cell through the run loop under a describer that reads :class:`_AccountRefused` as the account's."""
    host = toyhost_host()
    case = _case(template)
    run = make_eval_run(
        scope_id="u", template_id=template.id, candidate_kind=_KIND, test_case_ids=[case.id], judge_model=_JUDGE
    )
    off_loop(host.storage.save_eval_run, run)
    kind = _FakeClaimsKind(_output())
    stopped: BaseException | None = None
    try:
        await execute_run(
            host,
            run=run,
            template=template,
            test_cases=[case],
            judge_service=_service(judge, _account_describer),
            options=RunnerOptions(candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}),
        )
    except AccountExhaustedError as error:
        stopped = error
    (result,) = off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)
    return result, stopped


async def test_a_claims_call_refused_for_the_account_loses_its_criterion_and_stops_the_run() -> None:
    judge = _FakeClaimsJudge(script={"claim_listing": [_AccountRefused("out of credit")]})

    result, stopped = await _run_refused(judge, _template())

    assert isinstance(stopped, AccountExhaustedError), "every later call would meet the same key"
    assert result.claim_failures == {_CRITERION: "provider_error"} and result.account_refused
    assert result.judge_error is None, "the cell keeps its trial: the loss is the criterion's"


async def test_a_ground_call_refused_for_the_account_stops_the_run_and_truth_stands() -> None:
    judge = _FakeClaimsJudge(script={"claim_ground": [_AccountRefused("out of credit")]})

    result, stopped = await _run_refused(judge, _template())

    assert isinstance(stopped, AccountExhaustedError)
    assert result.claim_tallies[_CRITERION].ground_loss == "provider_error"
    assert result.claim_tallies[_CRITERION].by_judge[0].asserted == 1, "truth stands"


async def test_a_claims_call_the_provider_declined_for_the_moment_stops_no_run() -> None:
    # The control: the same failure the describer charges to the provider, not the account.
    judge = _FakeClaimsJudge(script={"claim_listing": [ConnectionError("overloaded")]})

    result, stopped = await _run_refused(judge, _template())

    assert stopped is None and not result.account_refused
    assert result.claim_failures == {_CRITERION: "provider_error"}


# =============================================================================
# A witnessed cell of a kind graded by code is claim-graded; a defect's spend is counted
# =============================================================================


def _witnessed(judge: _FakeClaimsJudge) -> tuple[EvalHost, EvalTemplate, Any, EvalTestCase]:
    host = toyhost_host(clients=lambda role, model, *, temperature=None: cast(BoundCompletionClient, judge))
    template = _template()
    off_loop(host.storage.save_template, template)
    case = EvalTestCase(id="visit-3", scope_id="u", template_id=None, reference=_KEY)
    off_loop(host.storage.save_test_case, case)
    run = make_eval_run(
        id="run-witnessed",
        scope_id="u",
        template_id=None,
        candidate_kind=_KIND,
        test_case_ids=[case.id],
        apparatus_provenance="witnessed",
    )
    stamped = stamp_witnessed_judge(
        host,
        run,
        template,
        judge_model=_JUDGE,
        judged_artifact=JudgedArtifact.UNJUDGED,
        configured_max_cost_usd=5.0,
        enforcement_enabled=True,
    )
    return host, template, stamped, case


async def test_a_witnessed_cell_of_a_kind_graded_by_code_is_graded_by_its_templates_claim_criteria() -> None:
    judge = _FakeClaimsJudge()
    host, _, run, case = _witnessed(judge)

    result, trace = await record_witnessed_cell(
        host,
        run,
        case,
        _output(),
        k_iteration=1,
        result_id="witnessed-1",
        scored_at="2026-11-21T12:00:00+00:00",
        judged_artifact=JudgedArtifact.UNJUDGED,
        judging=WitnessedJudging(run.id),
    )

    assert set(result.claim_tallies) == {_CRITERION} and result.judge_error is None
    assert judge.asked == ["claim_listing", "claim_truth", "claim_ground"]
    assert trace.claim_grades[_CRITERION].criterion_fingerprint == result.claim_fingerprints[_CRITERION]


async def test_a_witnessed_claims_defect_counts_what_its_calls_cost_against_the_runs_ceiling() -> None:
    judge = _FakeClaimsJudge(script={"claim_truth": [_DEFECTIVE]})
    host, _, run, case = _witnessed(judge)
    judging = WitnessedJudging(run.id)

    with pytest.raises(CompletionProtocolDefect):
        await record_witnessed_cell(
            host,
            run,
            case,
            _output(),
            k_iteration=1,
            result_id="witnessed-1",
            scored_at="2026-11-21T12:00:00+00:00",
            judged_artifact=JudgedArtifact.UNJUDGED,
            judging=judging,
        )

    assert judging.spent([]) == [pytest.approx(0.004)], "the extraction and the defective truth call were paid for"


# =============================================================================
# Re-judging a finished cell's lost criteria
# =============================================================================


class _NoCallJudge(_FakeClaimsJudge):
    """A judge that answers no call: a re-judge that recovers a tally from its stored grade sends none."""

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        raise AssertionError("no claims call is made")


async def _stored_cell(
    first: _FakeClaimsJudge,
    template: EvalTemplate,
    again: _FakeClaimsJudge,
    *,
    trace_stored: bool = True,
    storage: EvalStorage | None = None,
    kind: _FakeClaimsKind | None = None,
    **run_fields: Any,
) -> tuple[EvalHost, Any, Any]:
    """One cell graded by ``first`` and stored under a finished run, on a host whose judge is ``again``; its trace
    stored too unless ``trace_stored`` is False, as a cell whose trace write never landed. Claims-only unless ``kind``
    hands its judge evidence too."""
    host = toyhost_host(
        clients=lambda role, model, *, temperature=None: cast(BoundCompletionClient, again), storage=storage
    )
    case = _case(template)
    off_loop(host.storage.save_template, template)
    off_loop(host.storage.save_test_case, case)
    run = make_eval_run(
        scope_id="u",
        template_id=template.id,
        candidate_kind=_KIND,
        test_case_ids=[case.id],
        status="completed",
        judge_model=_JUDGE,
        **{"judge_asked_settings": JUDGE_REQUEST_SETTINGS, "effective_judges": {}, **run_fields},
    )
    off_loop(host.storage.save_eval_run, run)
    outcome = await run_one_result(
        host,
        template=template,
        test_case=case,
        subject_id="subj-1",
        model="test/model",
        k_iteration=1,
        eval_run_id=run.id,
        scope_id="u",
        judge_service=_service(first),
        options=RunnerOptions(
            candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind or _FakeClaimsKind(_output()))}
        ),
        variant=DerivedVariantIdentity(
            variant_key=compute_variant_key(_MODEL_ONLY), identity_version=IDENTITY_VERSION, levers=_MODEL_ONLY
        ),
    )
    off_loop(host.storage.save_eval_result, outcome.result, outcome.trace if trace_stored else None)
    return host, outcome.result, outcome.trace


def _pending(result: Any) -> Any:
    """``result`` as a row written before its trace and never rewritten: each tallied criterion pending its trace."""
    return result.model_copy(
        update={"claim_tallies": {}, "claim_failures": dict.fromkeys(result.claim_tallies, "trace_pending")}
    )


@pytest.mark.parametrize("ground", ["kept", "lost"])
async def test_a_pending_criterion_is_settled_from_its_stored_grade_with_no_call(ground: str) -> None:
    first = _FakeClaimsJudge(script={"claim_ground": ["not json"]} if ground == "lost" else {})
    again = _NoCallJudge()
    host, result, trace = await _stored_cell(first, _template(), again)
    off_loop(host.storage.save_eval_result, _pending(result), trace)

    rejudged = await rejudge_result(host, result.id, "u")

    assert rejudged.claim_tallies == result.claim_tallies and rejudged.claim_failures == {}
    expected_loss = "unreadable" if ground == "lost" else None
    assert rejudged.claim_tallies[_CRITERION].ground_loss == expected_loss, "a lost groundedness stays exactly that"
    assert rejudged.claim_tallies[_CRITERION].by_judge[0].asserted == 1, "and truth stands"
    assert rejudged.claim_rescores == [], "settling completes the cell's own write; nothing was re-judged"
    assert again.asked == []
    assert off_loop(host.storage.load_eval_result, result.id, "u") == rejudged


@pytest.mark.parametrize("moved", ["template_edited", "request_settings"])
async def test_settling_a_pending_criterion_passes_no_apparatus_check_since_it_asks_nothing(moved: str) -> None:
    template = _template()
    host, result, trace = await _stored_cell(
        _FakeClaimsJudge(),
        template,
        _NoCallJudge(),
        **cast("dict[str, Any]", {"judge_asked_settings": None} if moved == "request_settings" else {}),
    )
    if moved == "template_edited":
        off_loop(host.storage.save_template, template.model_copy(update={"updated_at": "2099-01-01T00:00:00+00:00"}))
    off_loop(host.storage.save_eval_result, _pending(result), trace)

    rejudged = await rejudge_result(host, result.id, "u")

    assert rejudged.claim_tallies == result.claim_tallies and rejudged.claim_failures == {}


async def test_a_pending_criterion_whose_trace_was_never_stored_is_lost_once_its_run_has_ended() -> None:
    host, result, _ = await _stored_cell(_FakeClaimsJudge(), _template(), _NoCallJudge(), trace_stored=False)
    off_loop(host.storage.save_eval_result, _pending(result), None)
    assert off_loop(host.storage.load_eval_trace, result.id, "u") is None

    rejudged = await rejudge_result(host, result.id, "u")

    assert rejudged.claim_failures == {_CRITERION: "trace_lost"} and rejudged.claim_tallies == {}
    assert rejudged.claim_rescores == []


def _spends_its_truth_repairs(**script: list[Any]) -> _FakeClaimsJudge:
    """A judge whose truth answers cite a fact never shown, under a budget of one repair: the criterion is lost."""
    truth = json.dumps({"claims": [{"claim": 0, "citations": [_MISCITED], "suspect": False}]})
    repaired = json.dumps({"citations": [_MISCITED], "suspect": False})
    return _FakeClaimsJudge(script={"claim_truth": [truth], "claim_truth_repair": [repaired], **script})


_ONE_REPAIR = _criterion(repairs=RepairBudget(rounds=2, max_items_per_cell=1))


async def test_a_rejudge_that_grades_a_lost_criterion_drops_its_stale_loss_record() -> None:
    template = _template(_ONE_REPAIR)
    host, result, trace = await _stored_cell(_spends_its_truth_repairs(), template, _FakeClaimsJudge())
    assert result.claim_failures == {_CRITERION: "repair_budget_spent"} and _CRITERION in trace.claim_losses
    assert result.claim_failure_steps == {_CRITERION: "truth"}

    rejudged = await rejudge_result(host, result.id, "u")

    assert rejudged.claim_failures == {} and _CRITERION in rejudged.claim_tallies
    assert rejudged.claim_failure_steps == {}, "the step goes with the loss it named"
    stored = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored is not None
    assert _CRITERION in stored.claim_grades
    assert stored.claim_losses == {}, "the record described the loss the new grade replaces, so it goes with it"


async def test_a_rejudge_that_loses_a_criterion_again_records_what_spent_its_own_budget() -> None:
    template = _template(_ONE_REPAIR)
    first = _FakeClaimsJudge(script={"claim_listing": ["not json"]})
    host, result, trace = await _stored_cell(first, template, _spends_its_truth_repairs())
    assert result.claim_failures == {_CRITERION: "unreadable"}
    assert {call.step for call in trace.claim_losses[_CRITERION].calls} == {"extract"}

    rejudged = await rejudge_result(host, result.id, "u")

    assert rejudged.claim_failures == {_CRITERION: "repair_budget_spent"}
    assert rejudged.claim_failure_steps == {_CRITERION: "truth"}, "the new loss's step replaces the old"
    stored_trace = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored_trace is not None
    record = stored_trace.claim_losses[_CRITERION]
    assert [(call.step, call.role, call.reason) for call in record.calls] == [
        ("extract", "extract", None),
        ("truth", "truth", None),
        ("truth", "repair", _MISCITED_FAULT),
    ], "the re-judge's own calls replace the first grade's"
    assert record.failure is not None and record.failure.startswith("the claim verifier would ask 1 truth claim(s)")


async def test_a_lost_criterion_is_graded_again_whole_and_a_completed_grade_is_never_asked_again() -> None:
    first = _FakeClaimsJudge(
        script={"claim_listing": [ConnectionError("the provider is unavailable"), _ANSWERS["claim_listing"]]}
    )
    again = _FakeClaimsJudge()
    template = _template(_criterion("almanac.first"), _criterion("almanac.second"))
    host, result, trace = await _stored_cell(first, template, again)
    assert result.claim_failures == {"almanac.first": "provider_error"}

    rejudged = await rejudge_result(host, result.id, "u")

    assert again.asked == ["claim_listing", "claim_truth", "claim_ground"], "one criterion, whole"
    assert set(rejudged.claim_tallies) == {"almanac.first", "almanac.second"} and rejudged.claim_failures == {}
    assert rejudged.claim_tallies["almanac.second"] == result.claim_tallies["almanac.second"]
    stored = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored is not None and set(stored.claim_grades) == {"almanac.first", "almanac.second"}
    assert stored.claim_grades["almanac.second"] == trace.claim_grades["almanac.second"], "never asked again"
    assert stored.claim_grades["almanac.first"].criterion_fingerprint == result.claim_fingerprints["almanac.first"]
    (rescore,) = rejudged.claim_rescores
    assert (rescore.criteria, rescore.prior, rescore.lost) == (
        ["almanac.first"],
        {"almanac.first": "provider_error"},
        {},
    )
    (row,) = rescore.usage
    assert (row.call_count, rescore.cost_usd) == (3, cast(Any, pytest.approx(0.006)))
    assert rejudged.cost_usd == result.cost_usd, "a re-judge's spend is its own, never the cell's"


async def test_a_criterion_lost_again_keeps_its_new_loss() -> None:
    again = _FakeClaimsJudge(script={"claim_listing": ["not json"]})
    host, result, _ = await _stored_cell(
        _FakeClaimsJudge(script={"claim_listing": [ConnectionError("unavailable")]}), _template(), again
    )

    rejudged = await rejudge_result(host, result.id, "u")

    assert rejudged.claim_failures == {_CRITERION: "unreadable"}
    assert rejudged.claim_rescores[0].lost == {_CRITERION: "unreadable"}


@pytest.mark.parametrize("recorded", ["another", "none"])
async def test_a_criterion_whose_definition_moved_since_its_cell_is_refused_by_name_before_any_call(
    recorded: str,
) -> None:
    again = _FakeClaimsJudge()
    host, result, trace = await _stored_cell(
        _FakeClaimsJudge(script={"claim_listing": [ConnectionError("unavailable")]}), _template(), again
    )
    fingerprints = {_CRITERION: "0" * 64} if recorded == "another" else {}
    off_loop(host.storage.save_eval_result, result.model_copy(update={"claim_fingerprints": fingerprints}), trace)

    with pytest.raises(ValidationFailedError, match=repr(_CRITERION)) as refused:
        await rejudge_result(host, result.id, "u")

    assert "fingerprint" in refused.value.message
    assert again.asked == []


async def test_a_completed_grade_whose_ground_step_was_lost_is_never_re_judged() -> None:
    again = _FakeClaimsJudge()
    host, result, _ = await _stored_cell(_FakeClaimsJudge(script={"claim_ground": ["not json"]}), _template(), again)
    assert result.claim_tallies[_CRITERION].ground_loss == "unreadable"

    with pytest.raises(ValidationFailedError, match="lost no claim criterion"):
        await rejudge_result(host, result.id, "u")

    assert again.asked == []


# =============================================================================
# Claims calls replay by their prompt
# =============================================================================


async def test_a_replayed_claims_call_is_keyed_by_its_prompt_so_a_changed_document_is_another_call(
    tmp_path: Any,
) -> None:
    path = tmp_path / "claims.jsonl"
    template = _template()
    recorded, _ = await _cell(
        RecordedCompletions.record(cast(CompletionClient, _FakeClaimsJudge()), path, settings=None),
        template,
        _FakeClaimsKind(_output()),
    )

    replayed, _ = await _cell(RecordedCompletions.replay(path, settings=None), template, _FakeClaimsKind(_output()))

    assert replayed.claim_tallies == recorded.claim_tallies
    reprinted = _NOTES.model_copy(update={"text": _NOTES.text + " It was reprinted in 1950."})
    moved = _output(evidence=_EVIDENCE.model_copy(update={"documents": (reprinted,)}))
    with pytest.raises(ReplayMiss):
        await _cell(RecordedCompletions.replay(path, settings=None), template, _FakeClaimsKind(moved))


# =============================================================================
# A run settles its own pending rows: when a holding ends, and when one takes it up
# =============================================================================


class _RewriteReadFailsOnceStore(InMemoryDocumentStore):
    """Fails the first read made once a trace has landed (or been refused), as a store whose reads blinked: the
    cell's row is left pending its trace, and every later read succeeds."""

    def __init__(self, *, refuse_traces: bool = False) -> None:
        super().__init__()
        self.refuse_traces = refuse_traces
        self.armed = False
        self.blinked = 0

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        if document.get("doc_type") == "eval_trace":
            self.armed = not self.blinked
            if self.refuse_traces:
                raise RuntimeError("the row is over the store's size limit")
        super().upsert(document, if_match=if_match, create_only=create_only)

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        if self.armed:
            self.armed, self.blinked = False, self.blinked + 1
            raise RuntimeError("the store's reads blinked")
        return super().get_with_etag(doc_id, scope_id)


@pytest.mark.parametrize("trace", ["landed", "refused"])
async def test_a_row_left_pending_is_settled_when_its_holding_ends(trace: str) -> None:
    store = _RewriteReadFailsOnceStore(refuse_traces=trace == "refused")
    host = dataclasses.replace(toyhost_host(), storage=EvalStorage(store))
    template = _template()
    case = _case(template)
    run = make_eval_run(
        scope_id="u", template_id=template.id, candidate_kind=_KIND, test_case_ids=[case.id], judge_model=_JUDGE
    )
    off_loop(host.storage.save_eval_run, run)
    kind = _FakeClaimsKind(_output())

    await execute_run(
        host,
        run=run,
        template=template,
        test_cases=[case],
        judge_service=_service(_FakeClaimsJudge()),
        options=RunnerOptions(candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}),
    )

    assert store.blinked == 1, "the control: the cell's own rewrite met the blink and left its row pending"
    (result,) = off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)
    if trace == "landed":
        assert result.claim_failures == {} and set(result.claim_tallies) == {_CRITERION}
    else:
        assert result.claim_failures == {_CRITERION: "trace_lost"} and result.claim_tallies == {}


class _ReadsAtInvokeKind(_FakeClaimsKind):
    """Reads one stored row as the cell it runs starts: what a holding has settled before it runs a cell. Given a
    trace, it then writes it, as an earlier holder's trace write that lands late, after the take-up has started."""

    def __init__(self, output: CandidateOutput, storage: EvalStorage, row_id: str, *, landing: Any = None) -> None:
        super().__init__(output)
        self.storage = storage
        self.row_id = row_id
        self.landing = landing
        self.seen: list[dict[str, str]] = []

    async def invoke(self, instance: object, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        row = await asyncio.to_thread(self.storage.load_eval_result, self.row_id, "u")
        assert row is not None
        self.seen.append(dict(row.claim_failures))
        if self.landing is not None:
            await asyncio.to_thread(self.storage.replace_eval_trace, self.landing, if_match=None)
        return self.output


@pytest.mark.parametrize("trace", ["stored", "lands_late"])
async def test_a_take_up_recovers_an_earlier_holdings_pending_rows_and_never_loses_one_whose_trace_may_land(
    trace: str,
) -> None:
    template = _template()
    host, earlier, earlier_trace = await _stored_cell(
        _FakeClaimsJudge(), template, _FakeClaimsJudge(), trace_stored=trace == "stored"
    )
    off_loop(
        host.storage.save_eval_result,
        _pending(earlier),
        off_loop(host.storage.load_eval_trace, earlier.id, "u") if trace == "stored" else None,
    )
    second = EvalTestCase(template_id=template.id, scope_id="u", reference=_KEY)
    off_loop(host.storage.save_test_case, second)
    stored_run = off_loop(host.storage.load_eval_run, earlier.eval_run_id, "u")
    assert stored_run is not None
    taken_up = stored_run.model_copy(
        update={
            "status": "running",
            "test_case_ids": [earlier.test_case_id, second.id],
            "lease": JobLease(holder="this-process", expires_at="2099-01-01T00:00:00+00:00", epoch=1),
        }
    )
    off_loop(host.storage.save_eval_run, taken_up)
    kind = _ReadsAtInvokeKind(
        _output(), host.storage, earlier.id, landing=earlier_trace if trace == "lands_late" else None
    )
    (first_case,) = [c for c in off_loop(host.storage.query_test_cases, "u") if c.id == earlier.test_case_id]
    row = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert row is not None

    await execute_run(
        host,
        run=taken_up,
        template=template,
        test_cases=[first_case, second],
        judge_service=_service(_FakeClaimsJudge()),
        options=RunnerOptions(candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}),
        stored=StoredCells(done=(StoredCell.from_result(row),)),
    )

    expected_at_start = {} if trace == "stored" else {_CRITERION: "trace_pending"}
    assert kind.seen == [expected_at_start], "recovered before the first cell, and never lost while its trace may land"
    settled = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert settled is not None and settled.claim_failures == {}, "scored once its trace landed, at the holding's end"
    assert settled.claim_tallies == earlier.claim_tallies


# =============================================================================
# A claims re-judge's writes are conditional, and say what they stored
# =============================================================================


class _TraceRacedStorage(EvalStorage):
    """The real store, except another re-judge rewrites the trace between this re-judge's read and its write."""

    def replace_eval_trace(self, trace: Any, *, if_match: str | None) -> None:
        super().replace_eval_trace(trace.model_copy(update={"claim_grades": {}}), if_match=None)
        super().replace_eval_trace(trace, if_match=if_match)


class _ResultRacedStorage(EvalStorage):
    """The real store, except another writer changes the result after this re-judge's trace has landed."""

    def replace_eval_result(self, result: Any, *, if_match: str | None) -> None:
        raise ConflictError(f"eval_result {result.id} was written since it was read", remedy="try again")


async def _lost_on_a_raced_store(raced: type[EvalStorage]) -> tuple[EvalHost, Any]:
    """A stored cell whose one criterion was lost, on a store that races the re-judge's write."""
    host, result, _ = await _stored_cell(
        _FakeClaimsJudge(script={"claim_listing": [ConnectionError("unavailable")]}),
        _template(),
        _FakeClaimsJudge(),
        storage=raced(InMemoryDocumentStore()),
    )
    return host, result


async def test_a_rejudge_whose_trace_another_rewrote_meanwhile_is_refused_and_stores_nothing() -> None:
    host, result = await _lost_on_a_raced_store(_TraceRacedStorage)
    before = off_loop(host.storage.load_eval_result, result.id, "u")

    with pytest.raises(ConflictError, match="trace changed while it was being re-judged; nothing was stored"):
        await rejudge_result(host, result.id, "u")

    stored_trace = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored_trace is not None and stored_trace.claim_grades == {}, "the other writer's trace stands"
    assert off_loop(host.storage.load_eval_result, result.id, "u") == before


async def test_a_rejudge_whose_result_write_loses_after_its_trace_landed_says_so() -> None:
    host, result = await _lost_on_a_raced_store(_ResultRacedStorage)
    before = off_loop(host.storage.load_eval_result, result.id, "u")

    with pytest.raises(ConflictError, match="its trace holds the new grades and its result was not rewritten"):
        await rejudge_result(host, result.id, "u")

    stored_trace = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored_trace is not None and _CRITERION in stored_trace.claim_grades
    assert off_loop(host.storage.load_eval_result, result.id, "u") == before


# =============================================================================
# A stored cell graded again under today's claim definition
# =============================================================================

#: The fingerprint an earlier build graded the cells below under: invented, and never today's.
_EARLIER = "e" * 64


def _graded_earlier(host: EvalHost, result: Any, trace: Any) -> tuple[Any, Any]:
    """Store ``result`` and ``trace`` as an earlier build left them: every criterion under an earlier definition."""
    tallies = {
        name: tally.model_copy(update={"criterion_fingerprint": _EARLIER})
        for name, tally in result.claim_tallies.items()
    }
    earlier = result.model_copy(
        update={"claim_tallies": tallies, "claim_fingerprints": dict.fromkeys(result.claim_fingerprints, _EARLIER)}
    )
    grades = {
        name: grade.model_copy(update={"criterion_fingerprint": _EARLIER}) for name, grade in trace.claim_grades.items()
    }
    off_loop(host.storage.save_eval_result, earlier, trace.model_copy(update={"claim_grades": grades}))
    stored = off_loop(host.storage.load_eval_result, result.id, "u")
    stored_trace = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored is not None and stored_trace is not None
    return stored, stored_trace


async def _ground_lost_earlier(again: _FakeClaimsJudge, **cell: Any) -> tuple[EvalHost, Any, Any, str]:
    """A completed cell whose ground step was lost, stored under an earlier definition; and today's fingerprint."""
    host, result, trace = await _stored_cell(
        _FakeClaimsJudge(script={"claim_ground": ["not json"]}), _template(), again, **cell
    )
    today = result.claim_fingerprints[_CRITERION]
    earlier, earlier_trace = _graded_earlier(host, result, trace)
    assert earlier.claim_tallies[_CRITERION].ground_loss == "unreadable"
    assert f"{_CRITERION}_grounded_share" not in claim_readings(_CRITERION, earlier.claim_tallies[_CRITERION])
    return host, earlier, earlier_trace, today


def _criterion_of(host: EvalHost, result: Any) -> ClaimCriterion:
    """The one claim criterion of the template a stored result's run was launched from."""
    run = off_loop(host.storage.load_eval_run, result.eval_run_id, "u")
    assert run is not None and run.template_id is not None
    template = off_loop(host.storage.load_template, run.template_id, "u")
    assert template is not None
    (criterion,) = template.claim_criteria
    return criterion


async def test_a_completed_cell_its_ground_step_lost_under_an_earlier_definition_reads_grounded_under_todays() -> None:
    again = _FakeClaimsJudge()
    host, earlier, _, today = await _ground_lost_earlier(again)

    report = await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert stored is not None and stored_trace is not None
    assert again.asked == ["claim_listing", "claim_truth", "claim_ground"], "graded again whole"
    tally = stored.claim_tallies[_CRITERION]
    assert (tally.criterion_fingerprint, tally.ground_loss) == (today, None)
    assert claim_readings(_CRITERION, tally)[f"{_CRITERION}_grounded_share"] == 1.0
    assert stored.claim_fingerprints == {_CRITERION: today}
    assert stored_trace.claim_grades[_CRITERION].criterion_fingerprint == today
    assert (report.applied, report.claims_definition, report.claim_criteria) == (True, "current", [_CRITERION])
    assert report.claim_cost_usd == pytest.approx(0.006), "three calls at what each reported"
    assert stored.cost_usd == earlier.cost_usd, "a re-grade's spend is its own, never the cell's"
    assert stored.claim_rescores == [], "a move to another definition is no re-judge under the recorded one"


async def test_the_old_grade_and_tally_survive_on_the_regrade_record_and_are_read_as_current_nowhere() -> None:
    host, earlier, earlier_trace, today = await _ground_lost_earlier(_FakeClaimsJudge())

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored is not None
    (record,) = stored.claim_regrades
    prior = record.prior[_CRITERION]
    assert (prior.fingerprint, prior.tally, prior.loss) == (_EARLIER, earlier.claim_tallies[_CRITERION], None)
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert stored_trace is not None
    assert stored_trace.claim_grades_replaced == {_CRITERION: [earlier_trace.claim_grades[_CRITERION]]}, (
        "the old grade is kept on the trace, under the fingerprint the prior names"
    )
    assert "grade" not in record.prior[_CRITERION].model_dump(), "no read of the result carries a grade"
    assert (record.criteria, record.fingerprints, record.lost) == ([_CRITERION], {_CRITERION: today}, {})
    assert (record.judge_model, record.cost_usd) == (_JUDGE, cast(Any, pytest.approx(0.006)))
    assert stored.claim_tallies[_CRITERION] != prior.tally, "the old tally is on the record alone"


async def test_a_regraded_result_is_read_under_todays_fingerprint_alone_and_its_spend_is_counted() -> None:
    host, earlier, _, today = await _ground_lost_earlier(_FakeClaimsJudge())

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored is not None
    # A claim reading's judge key names its tally's definition, so tiers and agreement read today's grade alone.
    keys = claim_judge_keys(stored, f"{_CRITERION}_grounded_share", criterion=_CRITERION)
    assert keys and {key.judge_config_id for key in keys} == {claim_judge_config_id(_CRITERION, today)}
    # The record keeps the replaced tally where no measure walk reads it.
    assert "claim_regrades" in RECORD_CARRIERS
    # Its spend is billed beside the re-judges' wherever the store's spend figures are read.
    spend = ResultSpend.of_stored(
        stored.eval_run_id,
        stored.cost_usd,
        [],
        list(stored.cost_roles),
        claim_regrades=[record.model_dump(mode="json") for record in stored.claim_regrades],
    )
    assert [regrade.cost_usd for regrade in spend.claim_regrades] == [stored.claim_regrades[0].cost_usd]
    assert spend.claim_rescores == (), "a re-grade is read as a re-grade, as the stored result holds it"
    run = off_loop(host.storage.load_eval_run, stored.eval_run_id, "u")
    assert run is not None
    assert compute_program_budget([run], [spend]).rejudge_cost_usd == pytest.approx(0.006)


async def test_a_report_under_todays_definition_names_both_fingerprints_and_the_ceiling_and_spends_nothing() -> None:
    again = _FakeClaimsJudge(usd_per_call=0.01)
    host, earlier, _, today = await _ground_lost_earlier(again)
    before = off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u")

    report = await regrade(host, earlier.id, "u", checks=False, claims_definition="current")

    ceiling = criterion_ceiling(_criterion_of(host, earlier), _EVIDENCE, key=_KEY, client=cast(CompletionClient, again))
    assert ceiling is not None and ceiling > 0, "priced as the judge phase prices the criterion before admitting it"
    assert report.claims_redefined == [
        RegradedCriterion(
            criterion=_CRITERION, recorded_fingerprint=_EARLIER, today_fingerprint=today, ceiling_usd=ceiling
        )
    ]
    assert (report.claim_criteria, report.claim_ceiling_usd) == ([_CRITERION], ceiling)
    assert (report.applied, report.claim_cost_usd) == (False, None)
    assert again.asked == [], "nothing was asked"
    assert off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u") == before, "nothing was written"


async def test_an_applied_regrade_under_todays_definition_applied_again_changes_nothing() -> None:
    again = _FakeClaimsJudge()
    host, earlier, _, _ = await _ground_lost_earlier(again)
    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")
    once = off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u")
    once_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    asked = list(again.asked)

    report = await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    assert (report.claim_criteria, report.claims_redefined, report.claim_cost_usd) == ([], [], None)
    assert off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u") == once, "not even rewritten"
    assert off_loop(host.storage.load_eval_trace, earlier.id, "u") == once_trace
    assert again.asked == asked


@pytest.mark.parametrize("apply", [False, True])
async def test_a_cell_that_stored_no_documents_is_refused_by_name_before_anything_is_written_or_spent(
    apply: bool,
) -> None:
    again = _FakeClaimsJudge()
    host, earlier, earlier_trace, _ = await _ground_lost_earlier(again)
    undocumented = earlier_trace.model_copy(update={"claim_evidence": _EVIDENCE.model_copy(update={"documents": None})})
    off_loop(host.storage.save_eval_result, earlier, undocumented)
    before = off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u")

    with pytest.raises(ValidationFailedError, match=repr(_CRITERION)) as refused:
        await regrade(host, earlier.id, "u", apply=apply, claims_definition="current")

    assert "documents" in refused.value.message
    assert again.asked == []
    assert off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u") == before
    assert off_loop(host.storage.load_eval_trace, earlier.id, "u") == undocumented


async def test_a_criterion_lost_whole_under_an_earlier_definition_is_graded_under_todays_and_its_loss_kept() -> None:
    again = _FakeClaimsJudge()
    host, result, trace = await _stored_cell(
        _FakeClaimsJudge(script={"claim_listing": [ConnectionError("unavailable")]}), _template(), again
    )
    today = result.claim_fingerprints[_CRITERION]
    earlier, earlier_trace = _graded_earlier(host, result, trace)
    assert earlier.claim_failures == {_CRITERION: "provider_error"}

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored is not None
    assert stored.claim_failures == {} and stored.claim_tallies[_CRITERION].criterion_fingerprint == today
    prior = stored.claim_regrades[0].prior[_CRITERION]
    assert (prior.fingerprint, prior.tally, prior.loss) == (_EARLIER, None, "provider_error")
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert stored_trace is not None
    held = earlier_trace.claim_grades.get(_CRITERION)
    assert stored_trace.claim_grades_replaced == ({} if held is None else {_CRITERION: [held]})


async def test_a_completed_criterion_lost_under_todays_definition_leaves_every_reading_and_keeps_its_old_tally() -> (
    None
):
    again = _FakeClaimsJudge(script={"claim_listing": ["not json"]})
    host, result, trace = await _stored_cell(_FakeClaimsJudge(), _template(), again)
    today = result.claim_fingerprints[_CRITERION]
    earlier, earlier_trace = _graded_earlier(host, result, trace)

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert stored is not None and stored_trace is not None
    assert (stored.claim_failures, stored.claim_tallies) == ({_CRITERION: "unreadable"}, {})
    assert stored.claim_fingerprints == {_CRITERION: today}
    assert _CRITERION not in stored_trace.claim_grades, "the old grade is no current grade"
    (record,) = stored.claim_regrades
    assert record.lost == {_CRITERION: "unreadable"}
    assert record.prior[_CRITERION].tally == earlier.claim_tallies[_CRITERION]
    assert stored_trace.claim_grades_replaced == {_CRITERION: [earlier_trace.claim_grades[_CRITERION]]}


async def test_a_regrade_under_todays_definition_records_the_step_it_lost_at_and_clears_it_once_it_grades() -> None:
    unreadable = ["not json"] * 3
    again = _FakeClaimsJudge(script={"claim_listing": [*unreadable, _ANSWERS["claim_listing"]]})
    host, result, trace = await _stored_cell(_FakeClaimsJudge(), _template(), again)
    earlier, _ = _graded_earlier(host, result, trace)
    assert earlier.claim_failure_steps == {}

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")
    lost = off_loop(host.storage.load_eval_result, earlier.id, "u")
    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")
    graded = off_loop(host.storage.load_eval_result, earlier.id, "u")

    assert lost is not None and graded is not None
    assert (lost.claim_failures, lost.claim_failure_steps) == ({_CRITERION: "unreadable"}, {_CRITERION: "extract"})
    assert (graded.claim_failures, graded.claim_failure_steps) == ({}, {}), "the step goes with the loss it named"
    assert _CRITERION in graded.claim_tallies


async def test_a_criterion_lost_under_todays_definition_is_reported_lost_with_its_loss_never_as_redefined() -> None:
    """The next re-grade takes a criterion a re-grade lost again under the same definition: the report lists it apart,
    naming what was lost and the loss, and keeps ``claims_redefined`` for criteria graded under another definition
    (#1479)."""
    again = _FakeClaimsJudge(script={"claim_listing": ["not json"]})
    host, result, trace = await _stored_cell(_FakeClaimsJudge(), _template(), again)
    today = result.claim_fingerprints[_CRITERION]
    earlier, _ = _graded_earlier(host, result, trace)
    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    report = await regrade(host, earlier.id, "u", checks=False, claims_definition="current")

    assert report.claims_redefined == []
    (line,) = report.claims_lost
    assert (line.criterion, line.fingerprint, line.lost, line.loss) == (_CRITERION, today, "criterion", "unreadable")
    assert report.claim_criteria == [_CRITERION], "graded again when applied, by the same route"
    assert report.claim_ceiling_usd == line.ceiling_usd, "its ceiling is the re-grade's, priced as a redefined one's"


async def test_a_default_regrade_leaves_a_cell_graded_under_an_earlier_definition_exactly_as_it_was() -> None:
    again = _FakeClaimsJudge()
    host, earlier, earlier_trace, _ = await _ground_lost_earlier(again)
    before = off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u")

    reported = await regrade(host, earlier.id, "u")
    applied = await regrade(host, earlier.id, "u", apply=True)

    for report in (reported, applied):
        assert report.claims_definition == "recorded"
        assert (report.claim_criteria, report.claims_redefined, report.claim_ceiling_usd) == ([], [], None)
        assert report.claim_cost_usd is None
    assert again.asked == []
    assert off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u") == before
    assert off_loop(host.storage.load_eval_trace, earlier.id, "u") == earlier_trace


async def test_a_regrade_under_todays_definition_whose_trace_another_rewrote_meanwhile_stores_nothing() -> None:
    host, earlier, _, _ = await _ground_lost_earlier(
        _FakeClaimsJudge(), storage=_TraceRacedStorage(InMemoryDocumentStore())
    )

    with pytest.raises(ConflictError, match="trace changed while it was being re-judged; nothing was stored"):
        await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    assert off_loop(host.storage.load_eval_result, earlier.id, "u") == earlier


async def test_the_regrade_action_reports_a_regrade_under_todays_definition_and_refuses_to_apply_it() -> None:
    again = _FakeClaimsJudge()
    host, earlier, _, today = await _ground_lost_earlier(again)
    (tool, *_) = eval_catalogue().mount_all(standard_tools())
    caller = Caller(scope_id="u", identity="agent:regrade")

    async def call(**params: Any) -> Any:
        return await tool.call(
            {"action": "result_regrade", "result_id": earlier.id, "claims_definition": "current", **params},
            host=OpsHost.reading(host),
            caller=caller,
        )

    reported, refused = await call(), await call(apply=True)

    assert not reported.is_error and reported.structured is not None
    (line,) = reported.structured["claims_redefined"]
    assert (line["criterion"], line["recorded_fingerprint"], line["today_fingerprint"]) == (_CRITERION, _EARLIER, today)
    assert refused.is_error and _CRITERION in refused.text and "asking its judge again spends" in refused.text
    assert again.asked == []
    assert off_loop(host.storage.load_eval_result, earlier.id, "u") == earlier


async def test_the_regrade_record_and_the_trace_keep_the_old_grade_on_the_trace_never_on_the_result() -> None:
    host, earlier, earlier_trace, _ = await _ground_lost_earlier(_FakeClaimsJudge())

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert stored is not None and stored_trace is not None
    (record,) = stored.claim_regrades
    assert set(record.prior[_CRITERION].model_dump(mode="json")) == {"fingerprint", "tally", "loss"}
    (kept,) = stored_trace.claim_grades_replaced[_CRITERION]
    assert kept == earlier_trace.claim_grades[_CRITERION]
    assert kept.criterion_fingerprint == record.prior[_CRITERION].fingerprint, "the prior names the grade it pairs with"


class _ResultRacedOnceStorage(EvalStorage):
    """The real store, except the first result write loses, as one another writer beat would: after the trace's."""

    def replace_eval_result(self, result: Any, *, if_match: str | None) -> None:
        if not getattr(self, "lost_once", False):
            self.lost_once = True
            raise ConflictError(f"eval_result {result.id} was written since it was read", remedy="try again")
        super().replace_eval_result(result, if_match=if_match)


async def test_a_regrade_whose_result_write_lost_keeps_the_old_grade_and_a_retry_names_the_true_prior() -> None:
    host, earlier, earlier_trace, today = await _ground_lost_earlier(
        _FakeClaimsJudge(), storage=_ResultRacedOnceStorage(InMemoryDocumentStore())
    )
    old = earlier_trace.claim_grades[_CRITERION]

    with pytest.raises(ConflictError, match="its trace holds the new grades and its result was not rewritten"):
        await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    raced = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert raced is not None and raced.claim_grades[_CRITERION].criterion_fingerprint == today
    assert raced.claim_grades_replaced == {_CRITERION: [old]}, "the old grade outlives the lost result write"
    assert off_loop(host.storage.load_eval_result, earlier.id, "u") == earlier

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert stored is not None and stored_trace is not None
    (record,) = stored.claim_regrades
    prior = record.prior[_CRITERION]
    assert (prior.fingerprint, prior.tally) == (_EARLIER, earlier.claim_tallies[_CRITERION])
    assert stored_trace.claim_grades_replaced == {_CRITERION: [old]}, "the lost write's grade replaced nothing read"
    assert stored_trace.claim_grades[_CRITERION].criterion_fingerprint == today
    assert stored.claim_fingerprints == {_CRITERION: today}


async def test_a_retried_regrade_counts_the_lost_writes_grade_once_against_the_traces_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a lost result write the trace holds that write's grade, which the retry replaces without keeping: a trace
    with room for it once (as the live grade the new one is sized by) is graded again, not refused for counting it
    twice."""
    host, earlier, earlier_trace, today = await _ground_lost_earlier(
        _FakeClaimsJudge(), storage=_ResultRacedOnceStorage(InMemoryDocumentStore())
    )
    old = earlier_trace.claim_grades[_CRITERION]
    with pytest.raises(ConflictError, match="its trace holds the new grades and its result was not rewritten"):
        await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")
    raced = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert raced is not None and raced.claim_evidence is not None
    assert raced.claim_grades_replaced == {_CRITERION: [old]}
    # The lost write's grade once, live, and the old grade it replaced, kept: exactly what the retry stores.
    once = claim_payload_bytes(raced.claim_evidence, raced.claim_grades, raced.claim_grades_replaced)
    monkeypatch.setattr(rejudge_module, "CLAIM_TRACE_BYTES", once)

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored is not None and stored.claim_fingerprints == {_CRITERION: today}


async def test_a_regrade_is_not_applied_to_a_result_that_moved_to_another_definition_since_its_inputs_were_read() -> (
    None
):
    """What the trace keeps and the prior the record names are both read off the fingerprints the inputs recorded, so
    a result that records another definition than those inputs read is refused before anything lands on it."""
    host, earlier, _, today = await _ground_lost_earlier(_FakeClaimsJudge())
    run = off_loop(host.storage.load_eval_run, earlier.eval_run_id, "u")
    assert run is not None
    # criterion_fingerprints reads only the model the client names.
    client = cast(CompletionClient, _FakeClaimsJudge())
    inputs = off_loop(current_claim_inputs, host.storage, earlier, run, "u", client=client)
    assert inputs is not None and inputs.regrade == (_CRITERION,)
    moved = earlier.model_copy(update={"claim_fingerprints": {_CRITERION: today}})

    with pytest.raises(ValueError, match="under another definition than its re-grade read"):
        apply_claim_regrade(moved, inputs, {_CRITERION: CriterionLoss("provider_error")}, usage=[], cost_usd=None)


async def test_a_capped_regrade_holds_its_criterion_to_its_ceiling_and_loses_it_rather_than_spend_past() -> None:
    # Each reply bills 0.002, twenty times what its call was priced at (30 calls' ceiling, 0.003, under every repair
    # budget): the hold runs out before the grade ends.
    again = _FakeClaimsJudge(usd_per_call=0.0001)
    host, earlier, _, today = await _ground_lost_earlier(again)

    report = await regrade(
        host, earlier.id, "u", checks=False, apply=True, claims_definition="current", max_cost_usd=1.0
    )

    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored is not None
    tally = stored.claim_tallies.get(_CRITERION)
    held_loss = stored.claim_failures.get(_CRITERION) or (tally.ground_loss if tally is not None else None)
    assert held_loss == "hold_exceeded"
    assert len(again.asked) < 3, "uncapped, the grade asks listing, truth and ground"
    assert report.claim_cost_usd == pytest.approx(0.002 * len(again.asked)), "what it billed, never more"
    assert stored.claim_fingerprints == {_CRITERION: today}


@dataclass
class _FakePricedOnceRefreshedJudge(_FakeClaimsJudge):
    """A judge that prices a call only in a task that brought its prices up to date, as the shipped model's catalogue
    read belongs to the task that made it."""

    refreshed_in: set[asyncio.Task[Any] | None] = field(default_factory=set)

    async def refresh_prices(self) -> None:
        self.refreshed_in.add(asyncio.current_task())

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        if asyncio.current_task() not in self.refreshed_in:
            return None
        return super().price_ceiling(system=system, user=user, response_format=response_format)


async def test_a_held_regrade_brings_its_judges_prices_up_to_date_before_its_first_call() -> None:
    """Under a hold each call is priced against its criterion's ceiling; a client nobody refreshed in the task making
    the calls prices nothing, which would lose every criterion as hold_exceeded with nothing wrong."""
    again = _FakePricedOnceRefreshedJudge(usd_per_call=0.01)
    host, earlier, _, today = await _ground_lost_earlier(again)

    stored = await rejudge_result(host, earlier.id, "u", claims_definition="current", claim_holds={_CRITERION: 1.0})

    assert stored.claim_failures == {}
    assert again.asked == ["claim_listing", "claim_truth", "claim_ground"]
    assert stored.claim_tallies[_CRITERION].ground_loss is None
    assert stored.claim_fingerprints == {_CRITERION: today}


@pytest.mark.parametrize(
    ("usd_per_call", "cap", "refusal"),
    [
        (0.01, "half the ceiling", "more than its cap of"),
        (None, 1.0, "cannot be priced"),
        (0.01, 2.0, "above the host's ceiling"),
    ],
)
async def test_the_claims_regrade_action_refuses_with_nothing_spent_or_written(
    usd_per_call: float | None, cap: Any, refusal: str
) -> None:
    again = _FakeClaimsJudge(usd_per_call=usd_per_call)
    host, earlier, earlier_trace, _ = await _ground_lost_earlier(again)
    if cap == "half the ceiling":
        reported = await regrade(host, earlier.id, "u", checks=False, claims_definition="current")
        assert reported.claim_ceiling_usd is not None
        cap = reported.claim_ceiling_usd / 2
    (tool, *_) = eval_catalogue().mount_all(standard_tools())

    refused = await tool.call(
        {"action": "result_regrade_claims", "result_id": earlier.id, "max_regrade_cost_usd": cap},
        host=OpsHost.reading(host),
        caller=Caller(scope_id="u", identity="agent:regrade"),
    )

    assert refused.is_error and refusal in refused.text
    assert again.asked == [], "nothing was asked"
    assert off_loop(host.storage.load_eval_result, earlier.id, "u") == earlier
    assert off_loop(host.storage.load_eval_trace, earlier.id, "u") == earlier_trace


async def test_the_claims_regrade_action_applies_under_its_cap_as_a_job_and_returns_what_it_cost() -> None:
    again = _FakeClaimsJudge(usd_per_call=0.01)
    host, earlier, _, today = await _ground_lost_earlier(again)
    ops = OpsHost.reading(host)
    (tool, *_) = eval_catalogue().mount_all(standard_tools())

    started = await tool.call(
        {"action": "result_regrade_claims", "result_id": earlier.id, "max_regrade_cost_usd": 1.0},
        host=ops,
        caller=Caller(scope_id="u", identity="agent:regrade"),
    )
    assert not started.is_error and started.structured is not None
    (status,) = await await_job(ops, JobsStarted.model_validate(started.structured), "u")

    assert status.state == "completed" and status.result is not None
    report = Regrade.model_validate(status.result)
    assert (report.applied, report.claims_definition, report.claim_criteria) == (True, "current", [_CRITERION])
    assert report.claim_cost_usd == pytest.approx(0.006), "three calls at what each reported"
    cost, ceiling = report.claim_cost_usd, report.claim_ceiling_usd
    assert cost is not None and ceiling is not None and cost <= ceiling <= 1.0
    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored is not None and stored.claim_fingerprints == {_CRITERION: today}
    assert claim_readings(_CRITERION, stored.claim_tallies[_CRITERION])[f"{_CRITERION}_grounded_share"] == 1.0


@pytest.mark.parametrize(
    ("step", "lost_whole"),
    [pytest.param("claim_listing", True, id="lost-whole"), pytest.param("claim_ground", False, id="ground-step-lost")],
)
async def test_a_criterion_a_claims_regrade_loses_is_graded_again_by_the_next_call_of_the_action(
    step: str, lost_whole: bool
) -> None:
    """A re-grade under today's definition records today's fingerprint even when a provider error loses the
    criterion, or its ground step, since that is the definition it was graded under. The next call of the spend
    action grades it again from what the cell stored, rather than finding nothing to do."""
    again = _FakeClaimsJudge(
        usd_per_call=0.01, script={step: [ConnectionError("the provider is unavailable"), _ANSWERS[step]]}
    )
    host, earlier, _, today = await _ground_lost_earlier(again)
    ops = OpsHost.reading(host)
    (tool, *_) = eval_catalogue().mount_all(standard_tools())

    async def regrade_claims() -> Regrade:
        started = await tool.call(
            {"action": "result_regrade_claims", "result_id": earlier.id, "max_regrade_cost_usd": 1.0},
            host=ops,
            caller=Caller(scope_id="u", identity="agent:regrade"),
        )
        assert not started.is_error and started.structured is not None, started.text
        (status,) = await await_job(ops, JobsStarted.model_validate(started.structured), "u")
        assert status.state == "completed" and status.result is not None
        return Regrade.model_validate(status.result)

    await regrade_claims()
    lost = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert lost is not None and lost.claim_fingerprints == {_CRITERION: today}
    if lost_whole:
        assert lost.claim_failures == {_CRITERION: "provider_error"}
    else:
        assert lost.claim_tallies[_CRITERION].ground_loss == "provider_error"

    retried = await regrade_claims()

    assert retried.claim_criteria == [_CRITERION]
    assert retried.claims_redefined == [], "lost under today's definition, never a redefinition"
    assert [(line.criterion, line.lost, line.loss) for line in retried.claims_lost] == [
        (_CRITERION, "criterion" if lost_whole else "ground", "provider_error")
    ]
    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored is not None and stored.claim_failures == {}
    tally = stored.claim_tallies[_CRITERION]
    assert (tally.criterion_fingerprint, tally.ground_loss) == (today, None)
    assert claim_readings(_CRITERION, tally)[f"{_CRITERION}_grounded_share"] == 1.0
    first, second = stored.claim_regrades
    assert (first.prior[_CRITERION].fingerprint, second.prior[_CRITERION].fingerprint) == (_EARLIER, today)
    assert bool(first.lost) == lost_whole and not second.lost
    done = await tool.call(
        {"action": "result_regrade_claims", "result_id": earlier.id, "max_regrade_cost_usd": 1.0},
        host=ops,
        caller=Caller(scope_id="u", identity="agent:regrade"),
    )
    assert done.is_error and "nothing to grade again" in done.text, "graded under today's, nothing is left to do"


async def test_a_regrade_whose_trace_has_no_room_to_keep_the_old_grade_beside_a_new_one_is_refused_before_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old grade is kept on the trace, inside its cap: a cell whose trace could hold its old grade but not a new
    one of the same size beside it is refused by name before any call, rather than graded and then refused by the
    store with its calls paid."""
    again = _FakeClaimsJudge(usd_per_call=0.01)
    host, earlier, earlier_trace, _ = await _ground_lost_earlier(again)
    assert earlier_trace.claim_evidence is not None
    held = claim_payload_bytes(earlier_trace.claim_evidence, earlier_trace.claim_grades)
    monkeypatch.setattr(rejudge_module, "CLAIM_TRACE_BYTES", held + 1024)
    (tool, *_) = eval_catalogue().mount_all(standard_tools())

    refused = await tool.call(
        {"action": "result_regrade_claims", "result_id": earlier.id, "max_regrade_cost_usd": 1.0},
        host=OpsHost.reading(host),
        caller=Caller(scope_id="u", identity="agent:regrade"),
    )

    assert refused.is_error and "beside the grades they replace" in refused.text, refused.text
    assert again.asked == [], "nothing was asked"
    assert off_loop(host.storage.load_eval_result, earlier.id, "u") == earlier
    assert off_loop(host.storage.load_eval_trace, earlier.id, "u") == earlier_trace


def test_the_grades_a_regrade_replaced_count_in_the_traces_claims_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """A replaced grade is part of the trace's claims payload, which a host's store is told it must hold."""
    grade = ClaimGrade(criterion_fingerprint="0" * 64, claim_evidence_digest="1" * 64, calls=())
    alone = claim_payload_bytes(_EVIDENCE, {})
    assert claim_payload_bytes(_EVIDENCE, {}, {_CRITERION: [grade]}) > alone
    monkeypatch.setattr(models_module, "CLAIM_TRACE_BYTES", alone + 64)

    trace = EvalTrace(id="t", scope_id="u", result_id="r", eval_run_id="run", claim_evidence=_EVIDENCE)
    with pytest.raises(ValidationError, match="those a re-grade replaced included"):
        EvalTrace.model_validate(
            {**trace.model_dump(), "claim_grades_replaced": {_CRITERION: [grade.model_dump()] * 4}}
        )


async def test_a_run_graded_under_an_earlier_claim_definition_pools_with_todays_once_graded_again() -> None:
    host, result, trace = await _stored_cell(
        _FakeClaimsJudge(script={"claim_ground": ["not json"]}),
        _template(),
        _FakeClaimsJudge(),
        context_key="e" * 64,
        template_digest="d" * 64,
    )
    run = off_loop(host.storage.load_eval_run, result.eval_run_id, "u")
    assert run is not None
    # A sibling run of the same cell, graded under today's definition.
    sibling = run.model_copy(update={"id": f"{run.id}-today"})
    graded_today = result.model_copy(update={"id": f"{result.id}-today", "eval_run_id": sibling.id})
    earlier, _ = _graded_earlier(host, result, trace)

    def cell(of: Any, results: list[Any]) -> Any:
        return pass_hat_k_cell(of, None, cuts=claim_cuts(results), claims=claim_definitions(results))

    assert cell(run, [earlier]) != cell(sibling, [graded_today]), "an older run compares with none graded today"

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    regraded = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert regraded is not None
    assert cell(run, [regraded]) == cell(sibling, [graded_today])


async def test_the_claims_regrade_action_grades_the_claims_and_leaves_a_failed_judged_dim_as_stored() -> None:
    """A claims re-grade has nothing to do with judged dims: a result whose judged dim failed has its claim criteria
    graded again through the spend action, and the failed dim is left exactly as stored, for its own re-judge."""
    template = _template(rubric=(declared(_RUBRIC[0]),))
    again = _FakeClaimsJudge(usd_per_call=0.01)
    judging = toyhost_host(clients=lambda role, model, *, temperature=None: cast(BoundCompletionClient, again))
    judges = off_loop(build_judge_service, judging, template, _JUDGE, judged_artifact=JudgedArtifact.DOCUMENT)
    host, result, trace = await _stored_cell(
        _FakeClaimsJudge(script={"claim_ground": ["not json"], "judge_reply": ["not json"]}),
        template,
        again,
        kind=_FakeClaimsKind(_output(judged=True), judged_artifact=JudgedArtifact.DOCUMENT),
        effective_judges=judges.effective_judges,
    )
    today = result.claim_fingerprints[_CRITERION]
    earlier, _ = _graded_earlier(host, result, trace)
    assert earlier.judge_error is not None and earlier.rubric_scores == []
    named = await regrade(host, earlier.id, "u", checks=False, claims_definition="current")
    assert named.judge_dims == ["doc.clarity"], "a judged dim whose judging failed, which a re-judge would ask"
    ops = OpsHost.reading(host)
    (tool, *_) = eval_catalogue().mount_all(standard_tools())

    started = await tool.call(
        {"action": "result_regrade_claims", "result_id": earlier.id, "max_regrade_cost_usd": 1.0},
        host=ops,
        caller=Caller(scope_id="u", identity="agent:regrade"),
    )
    assert not started.is_error and started.structured is not None, started.text
    (status,) = await await_job(ops, JobsStarted.model_validate(started.structured), "u")

    assert status.state == "completed" and status.result is not None
    report = Regrade.model_validate(status.result)
    assert (report.claim_criteria, report.judge_dims) == ([_CRITERION], [])
    assert report.judges_not_regraded is not None and "claims_only" in report.judges_not_regraded
    assert "judge_reply" not in again.asked, "the judged dim was not asked again"
    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored is not None and stored.claim_fingerprints == {_CRITERION: today}
    untouched = ("judge_error", "rubric_scores", "judge_cannot_tell", "judge_rescores", "judge_config_ids")
    assert {field: getattr(stored, field) for field in untouched} == {
        field: getattr(earlier, field) for field in untouched
    }, "the failed judged dim stays failed, exactly as stored"


async def test_a_segment_given_outer_whitespace_is_held_trimmed_and_its_digest_is_of_the_trimmed_text() -> None:
    assert Segment(text="  text  ").text == "text"
    padded = ClaimEvidence(
        segmentation="sentences-v1",
        segments=(Segment(text="  Welcome back to the reading room.\n"), Segment(text=f"  {_SENTENCE}  ", unit=0)),
        documents=(_NOTES,),
    )

    _, trace = await _cell(_FakeClaimsJudge(), _template(), _FakeClaimsKind(_output(evidence=padded)))

    grade = trace.claim_grades[_CRITERION]
    assert grade.segment_sha256 == tuple(
        hashlib.sha256(text.encode("utf-8")).hexdigest() for text in ("Welcome back to the reading room.", _SENTENCE)
    ), "each segment's digest is of its text as held, trimmed of its outer whitespace"
    assert hashlib.sha256(f"  {_SENTENCE}  ".encode()).hexdigest() not in grade.segment_sha256


# --- the hosts' text maps: carried, kept and deciding nothing --------------------------------------------------------

#: The shelf notes as a host that rendered them sends them: with its map, a literal per character.
_NOTES_MAPPED = _NOTES.model_copy(
    update={
        "source": TextMap(
            document="doc_" + "f" * 64,
            pieces=tuple(
                TextMapPiece(at=(place, place + 1), literal=_NOTES.text[place]) for place in range(len(_NOTES.text))
            ),
        )
    }
)

_EVIDENCE_MAPPED = _EVIDENCE.model_copy(update={"documents": (_NOTES_MAPPED,)})


def _mapped(host: EvalHost, result: Any, trace: Any) -> Any:
    """``trace`` stored again with its documents' maps, as a host sending them would have stored it: no grade's evidence
    digest moves, so every stored grade still grades it."""
    assert trace.claim_evidence == _EVIDENCE
    mapped = trace.model_copy(update={"claim_evidence": _EVIDENCE_MAPPED})
    off_loop(host.storage.save_eval_result, result, mapped)
    stored = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored is not None and stored.claim_evidence == _EVIDENCE_MAPPED
    return stored


async def test_a_cell_graded_with_and_without_a_map_has_the_same_grades_fingerprints_and_pooling() -> None:
    plain, plain_trace = await _cell(_FakeClaimsJudge(), _template(), _FakeClaimsKind(_output()))
    result, trace = await _cell(_FakeClaimsJudge(), _template(), _FakeClaimsKind(_output(evidence=_EVIDENCE_MAPPED)))

    assert trace.claim_evidence == _EVIDENCE_MAPPED, "the trace keeps the map as sent"
    assert trace.claim_grades == plain_trace.claim_grades, "every grade, its evidence digest and its calls"
    assert result.claim_tallies == plain.claim_tallies and result.claim_failures == plain.claim_failures
    assert result.claim_fingerprints == plain.claim_fingerprints, "the definition, the verifier's identity in it"
    assert result.claim_cut == plain.claim_cut
    assert claim_definitions([result]) == claim_definitions([plain]) and claim_cuts([result]) == claim_cuts([plain])
    run = make_eval_run(scope_id="u", template_id="t", candidate_kind=_KIND, test_case_ids=["c"])
    assert pass_hat_k_cell(run, None, cuts=claim_cuts([result]), claims=claim_definitions([result])) == (
        pass_hat_k_cell(run, None, cuts=claim_cuts([plain]), claims=claim_definitions([plain]))
    ), "the same pass^k cell: the two pool"


async def test_a_regrade_under_todays_definition_keeps_the_stored_map() -> None:
    host, earlier, earlier_trace, today = await _ground_lost_earlier(_FakeClaimsJudge())
    _mapped(host, earlier, earlier_trace)

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored_trace is not None and stored is not None
    assert stored_trace.claim_evidence == _EVIDENCE_MAPPED, "byte for byte"
    assert stored.claim_tallies[_CRITERION].criterion_fingerprint == today
    assert not stored.claim_tallies[_CRITERION].maps_dropped


async def test_a_rejudge_under_the_recorded_definition_keeps_the_stored_map() -> None:
    template = _template(_ONE_REPAIR)
    host, result, trace = await _stored_cell(_spends_its_truth_repairs(), template, _FakeClaimsJudge())
    _mapped(host, result, trace)

    rejudged = await rejudge_result(host, result.id, "u")

    stored_trace = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored_trace is not None and _CRITERION in stored_trace.claim_grades
    assert rejudged.claim_failures == {} and not rejudged.claim_tallies[_CRITERION].maps_dropped
    assert stored_trace.claim_evidence == _EVIDENCE_MAPPED, "byte for byte"


async def test_a_map_yields_at_the_regrade_room_check_and_is_dropped_where_the_trace_would_not_hold_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-grade's room is checked without the maps, so a map never costs a cell its re-grade; where the re-graded
    trace would not also hold the maps, they are dropped and the drop recorded, and the grade is the same."""
    host, earlier, earlier_trace, _ = await _ground_lost_earlier(_FakeClaimsJudge())
    _mapped(host, earlier, earlier_trace)
    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")
    kept_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    kept = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert kept_trace is not None and kept is not None and kept_trace.claim_evidence is not None
    old = earlier_trace.claim_grades[_CRITERION]
    room = claim_payload_bytes(_EVIDENCE_MAPPED, {_CRITERION: old}, {_CRITERION: [old]})
    stored = claim_payload_bytes(kept_trace.claim_evidence, kept_trace.claim_grades, kept_trace.claim_grades_replaced)
    assert claim_payload_bytes(_EVIDENCE_MAPPED, {_CRITERION: old}, {_CRITERION: [old]}, maps=True) > room + 1
    assert (
        claim_payload_bytes(
            kept_trace.claim_evidence, kept_trace.claim_grades, kept_trace.claim_grades_replaced, maps=True
        )
        > stored + 1
    )

    host, earlier, earlier_trace, _ = await _ground_lost_earlier(_FakeClaimsJudge())
    _mapped(host, earlier, earlier_trace)
    # The room check's cap holds the re-grade without the maps and not with them; the trace's then does the same.
    monkeypatch.setattr(rejudge_module, "CLAIM_TRACE_BYTES", room + 1)
    monkeypatch.setattr(grading_module, "CLAIM_TRACE_BYTES", stored + 1)
    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    regraded_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    regraded = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert regraded_trace is not None and regraded is not None
    assert regraded_trace.claim_grades == kept_trace.claim_grades, "graded again as the cell whose map fit"
    assert regraded_trace.claim_grades_replaced == kept_trace.claim_grades_replaced
    assert regraded_trace.claim_evidence == _EVIDENCE.model_copy(update={"maps_dropped": True})
    assert regraded.claim_tallies == {
        name: tally.model_copy(update={"maps_dropped": True}) for name, tally in kept.claim_tallies.items()
    }


async def _regraded_at(
    monkeypatch: pytest.MonkeyPatch, cap: int | None, *, flagged: bool
) -> tuple[str | None, Any, Any]:
    """A completed cell, its ground step lost under an earlier definition and stored with its maps already dropped
    (``flagged``) or never mapped, graded again under today's with every claims cap at ``cap`` (None: as shipped).

    :return: The re-grade's refusal (None when it was not refused), the stored trace and the stored result.
    """
    host, earlier, earlier_trace, _ = await _ground_lost_earlier(_FakeClaimsJudge())
    if flagged:
        trace = earlier_trace.model_copy(update={"claim_evidence": _EVIDENCE.model_copy(update={"maps_dropped": True})})
        tallies = {
            name: tally.model_copy(update={"maps_dropped": True}) for name, tally in earlier.claim_tallies.items()
        }
        off_loop(host.storage.save_eval_result, earlier.model_copy(update={"claim_tallies": tallies}), trace)
    if cap is not None:
        for module in (models_module, grading_module, rejudge_module):
            monkeypatch.setattr(module, "CLAIM_TRACE_BYTES", cap)
    refused: str | None = None
    try:
        await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")
    except ValidationFailedError as refusal:
        refused = str(refusal)
    finally:
        monkeypatch.undo()
    return (
        refused,
        off_loop(host.storage.load_eval_trace, earlier.id, "u"),
        off_loop(host.storage.load_eval_result, earlier.id, "u"),
    )


@pytest.mark.parametrize("cap_at", ["its-map-free-payload", "its-decided-payload"])
async def test_a_regrade_of_a_trace_stored_with_its_maps_dropped_at_exactly_the_cap_ends_as_one_never_mapped(
    monkeypatch: pytest.MonkeyPatch, cap_at: str
) -> None:
    """A trace stored with its maps dropped carries the record of the drop; every decision of its re-grade reserves
    those bytes, so a re-grade at the cap equal to its payload without the record, or with it, ends exactly as the
    re-grade of the same cell never mapped (refused before any call, or graded and stored), never refused after the
    grade was paid for."""
    _, reference, _ = await _regraded_at(monkeypatch, None, flagged=False)
    assert reference is not None and reference.claim_evidence is not None
    stored = claim_payload_bytes(reference.claim_evidence, reference.claim_grades, reference.claim_grades_replaced)
    (old,) = reference.claim_grades_replaced[_CRITERION]
    room = claim_payload_bytes(reference.claim_evidence, {_CRITERION: old}, {_CRITERION: [old]})
    # The binding decision: the room check sizes the new grade as the old, the store holds it as it is.
    decided = max(room, stored)
    cap = decided if cap_at == "its-decided-payload" else decided - len(',"maps_dropped":true')

    plain = await _regraded_at(monkeypatch, cap, flagged=False)
    flagged = await _regraded_at(monkeypatch, cap, flagged=True)

    (plain_refused, plain_trace, plain_result), (refused, trace, result) = plain, flagged
    assert (refused is None) == (plain_refused is None)
    if refused is not None and plain_refused is not None:
        assert refused.split("''s ", 1)[1] == plain_refused.split("''s ", 1)[1], "refused alike, before any call"
    else:
        assert trace.claim_grades[_CRITERION] != old, "graded again, and stored"
    assert (refused is None) == (cap_at == "its-decided-payload"), "the decided payload fits exactly; less refuses"
    assert trace is not None and plain_trace is not None and result is not None and plain_result is not None
    assert trace.claim_grades == plain_trace.claim_grades
    assert trace.claim_grades_replaced == plain_trace.claim_grades_replaced
    assert result.claim_failures == plain_result.claim_failures
    assert result.claim_tallies == {
        name: tally.model_copy(update={"maps_dropped": True}) for name, tally in plain_result.claim_tallies.items()
    }
    assert trace.claim_evidence is not None and trace.claim_evidence.maps_dropped
    assert trace.stored_claims_bytes() <= cap


# =============================================================================
# One re-grade of a result at a time: the result's re-grade guard
# =============================================================================


def _applier(host: EvalHost, judge: _FakeClaimsJudge) -> EvalHost:
    """Another applier over ``host``'s store, judged by ``judge``: what a second process re-grading it is."""
    return toyhost_host(
        clients=lambda role, model, *, temperature=None: cast(BoundCompletionClient, judge), storage=host.storage
    )


def _tokens(host: EvalHost, result_id: str) -> tuple[str | None, str | None]:
    """The stored result's and its trace's tokens: any write of either moves its token."""
    _, result_token = off_loop(host.storage.load_eval_result_with_etag, result_id, "u")
    _, trace_token = off_loop(host.storage.load_eval_trace_with_etag, result_id, "u")
    return result_token, trace_token


def _guard(host: EvalHost, result_id: str) -> EvalRegradeGuard:
    """The result's re-grade guard as stored."""
    guard, _ = off_loop(host.storage.load_regrade_guard_with_etag, result_id, "u")
    assert guard is not None
    return guard


def _running(result_id: str) -> str:
    """The refusal of an applier while another holds the result's guard, naming the guard."""
    return (
        rf"a re-grade of result '{re.escape(result_id)}' is running \(held since .* by its re-grade guard "
        rf"'{re.escape(regrade_guard_doc_id(result_id))}'\)"
    )


async def test_a_second_applier_of_a_result_is_refused_by_name_before_any_call_or_write_and_the_first_lands() -> None:
    """Two appliers on one result, the first parked mid-grade: the second is refused by name with nothing called or
    written, and the result's tallies and the trace's grades are the first's, the grade it replaced kept.

    Red if ``rejudge_result`` took no guard (the second would grade and write, and its trace write could land between
    the first's two), or took it only after its first claims call (the second's judge would be asked)."""
    park = _Park()
    first_judge = _FakeClaimsJudge(script={"claim_listing": [park]})
    host, earlier, earlier_trace, today = await _ground_lost_earlier(first_judge)
    first = asyncio.create_task(rejudge_result(host, earlier.id, "u", claims_definition="current"))
    await park.reached.wait()
    before = _tokens(host, earlier.id)
    second_judge = _FakeClaimsJudge()

    with pytest.raises(ConflictError, match=_running(earlier.id)):
        await rejudge_result(_applier(host, second_judge), earlier.id, "u", claims_definition="current")

    assert second_judge.asked == [], "refused before any call"
    assert _tokens(host, earlier.id) == before, "refused before any write"
    park.go.set()
    landed = await first
    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert stored is not None and stored_trace is not None
    assert stored == landed
    assert first_judge.asked == ["claim_listing", "claim_truth", "claim_ground"]
    assert stored.claim_tallies[_CRITERION].criterion_fingerprint == today
    assert stored_trace.claim_grades[_CRITERION].criterion_fingerprint == today
    (record,) = stored.claim_regrades
    assert record.prior[_CRITERION].tally == earlier.claim_tallies[_CRITERION]
    assert stored_trace.claim_grades_replaced == {_CRITERION: [earlier_trace.claim_grades[_CRITERION]]}


async def test_once_a_re_grade_releases_the_guard_the_next_applier_takes_it_and_applies() -> None:
    """Red if the guard stayed held once a re-judge returned: the next applier would be refused by name."""
    lost = _FakeClaimsJudge(script={"claim_listing": [ConnectionError("unavailable")]})
    host, result, _ = await _stored_cell(
        _FakeClaimsJudge(script={"claim_listing": [ConnectionError("unavailable")]}), _template(), lost
    )
    lost_again = await rejudge_result(host, result.id, "u")
    assert _CRITERION in lost_again.claim_failures, "the first re-judge applied, losing the criterion again"
    assert _guard(host, result.id).holding is None, "and released the guard"

    graded = await rejudge_result(_applier(host, _FakeClaimsJudge()), result.id, "u")

    assert _CRITERION not in graded.claim_failures and _CRITERION in graded.claim_tallies
    assert len(graded.claim_rescores) == 2, "both re-judges applied, one after the other"


async def _held_past_its_lease(store: ClockedStore) -> tuple[EvalHost, Any, Any, str, asyncio.Task[Any], _Park]:
    """A re-grade parked mid-grade holding the result's guard, its lease then lapsed in the store's time with no
    renewal, as a holder that crashed leaves it: the host, the result and trace as stored before, today's fingerprint,
    the parked re-grade and its park."""
    park = _Park()
    host, earlier, earlier_trace, today = await _ground_lost_earlier(
        _FakeClaimsJudge(script={"claim_listing": [park]}), storage=EvalStorage(store)
    )
    parked = asyncio.create_task(rejudge_result(host, earlier.id, "u", claims_definition="current"))
    await park.reached.wait()
    # Its renewal is due a third of a lease from now on the loop, so none lands before the store's clock passes it.
    store.at += timedelta(seconds=DEFAULT_JOB_LEASE_S + 1)
    return host, earlier, earlier_trace, today, parked, park


async def test_a_guard_whose_lease_lapsed_is_taken_over_and_the_taker_applies() -> None:
    """Red if a lapsed guard read as held: a holder that crashed would block every re-grade of its result for good."""
    host, earlier, _, today, parked, park = await _held_past_its_lease(ClockedStore())
    taker_judge = _FakeClaimsJudge()

    taken = await rejudge_result(_applier(host, taker_judge), earlier.id, "u", claims_definition="current")

    assert taker_judge.asked == ["claim_listing", "claim_truth", "claim_ground"]
    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored == taken and stored.claim_fingerprints == {_CRITERION: today}
    park.go.set()
    with pytest.raises(ConflictError, match="is no longer this re-grade's"):
        await parked


async def test_a_holder_whose_guard_was_taken_over_after_its_lapse_writes_nothing_and_names_the_guard() -> None:
    """The holder resumes while the taker is parked mid-grade: it raises naming the guard, and neither the trace nor
    the result moves; the taker then lands, replacing the grade the cell stored.

    Red if a write went ahead without confirming the guard: the holder's trace write is conditional only on the trace
    it read, which the parked taker has not moved, so it would land."""
    host, earlier, earlier_trace, today, parked, park = await _held_past_its_lease(ClockedStore())
    taker_park = _Park()
    taker = asyncio.create_task(
        rejudge_result(
            _applier(host, _FakeClaimsJudge(script={"claim_listing": [taker_park]})),
            earlier.id,
            "u",
            claims_definition="current",
        )
    )
    await taker_park.reached.wait()
    before = _tokens(host, earlier.id)
    park.go.set()

    with pytest.raises(
        ConflictError,
        match=rf"re-grade guard \('{re.escape(regrade_guard_doc_id(earlier.id))}'\) is no longer this re-grade's: "
        r"another re-grade took it after its lease lapsed .*; nothing was stored",
    ):
        await parked

    assert _tokens(host, earlier.id) == before, "neither the trace nor the result moved"
    taker_park.go.set()
    taken = await taker
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert stored_trace is not None and taken.claim_fingerprints == {_CRITERION: today}
    assert stored_trace.claim_grades_replaced == {_CRITERION: [earlier_trace.claim_grades[_CRITERION]]}, (
        "the grade the taker replaced is the cell's own: the holder's never landed"
    )


async def test_a_re_grade_running_longer_than_one_lease_keeps_its_guard_by_renewing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Red if the holder never renewed its guard: once the store's time passed the lease it took, the second applier
    would take it over."""
    monkeypatch.setattr(guarded_regrade_module, "DEFAULT_JOB_LEASE_S", LIVE_HOLDER_LEASE_S)
    store = ClockedStore()
    park = _Park()
    host, earlier, _, today = await _ground_lost_earlier(
        _FakeClaimsJudge(script={"claim_listing": [park]}), storage=EvalStorage(store)
    )
    first = asyncio.create_task(rejudge_result(host, earlier.id, "u", claims_definition="current"))
    await park.reached.wait()
    taken = _guard(host, earlier.id).holding
    assert taken is not None
    first_expiry = taken.expires()
    store.at += timedelta(seconds=LIVE_HOLDER_LEASE_S / 2)

    def renewed() -> bool:
        holding = _guard(host, earlier.id).holding
        return holding is not None and holding.expires() > first_expiry

    # A renewal lands within a third of the lease on the loop; the store's clock is what it extends from.
    await until(renewed)
    store.at = first_expiry + timedelta(seconds=LIVE_HOLDER_LEASE_S / 4)
    second_judge = _FakeClaimsJudge()

    with pytest.raises(ConflictError, match=_running(earlier.id)):
        await rejudge_result(_applier(host, second_judge), earlier.id, "u", claims_definition="current")

    assert second_judge.asked == []
    park.go.set()
    landed = await first
    assert landed.claim_fingerprints == {_CRITERION: today}


async def test_a_re_grade_refused_after_it_took_the_guard_releases_it() -> None:
    """Red if a raise inside the guarded work left the guard held: the next applier would be refused until it lapsed."""
    host, earlier, _, today = await _ground_lost_earlier(_FakeClaimsJudge())

    with pytest.raises(ConflictError, match="not priced when the re-grade was admitted"):
        await rejudge_result(host, earlier.id, "u", claims_definition="current", claim_holds={})

    assert _guard(host, earlier.id).holding is None
    landed = await rejudge_result(host, earlier.id, "u", claims_definition="current")
    assert landed.claim_fingerprints == {_CRITERION: today}


async def test_a_re_grade_cancelled_again_while_it_exits_still_releases_its_guard() -> None:
    """A re-grade parked holding the guard is cancelled, and cancelled again as its exit stops the guard's renewal.

    Red if the second cancel cut the exit short of the release: the guard would stay held, and every re-grade of the
    result would be refused by name until its lease lapsed."""
    park = _Park()
    host, earlier, _, _ = await _ground_lost_earlier(_FakeClaimsJudge(script={"claim_listing": [park]}))
    parked = asyncio.create_task(rejudge_result(host, earlier.id, "u", claims_definition="current"))
    await park.reached.wait()
    parked.cancel()
    await asyncio.sleep(0)  # the first cancel reaches the parked grade, and the guard's exit stops its renewal
    parked.cancel()

    with pytest.raises(asyncio.CancelledError):
        await parked

    assert _guard(host, earlier.id).holding is None, "released though its exit was cancelled"


async def test_an_applied_regrade_takes_the_guard_once_through_rejudge_result() -> None:
    """An applied re-grade is refused by name while another re-grade holds the result, and applies once it holds the
    guard itself.

    Red if ``regrade`` took the guard as well as ``rejudge_result`` (it would refuse itself), or applied around it (a
    held guard would not refuse it)."""
    park = _Park()
    host, earlier, _, _ = await _ground_lost_earlier(_FakeClaimsJudge(script={"claim_listing": [park]}))
    holder = asyncio.create_task(rejudge_result(host, earlier.id, "u", claims_definition="current"))
    await park.reached.wait()
    blocked = _FakeClaimsJudge()

    with pytest.raises(ConflictError, match=_running(earlier.id)):
        await regrade(_applier(host, blocked), earlier.id, "u", checks=False, apply=True, claims_definition="current")

    assert blocked.asked == []
    park.go.set()
    await holder

    other_host, other, _, today = await _ground_lost_earlier(_FakeClaimsJudge())
    report = await regrade(other_host, other.id, "u", checks=False, apply=True, claims_definition="current")
    stored = off_loop(other_host.storage.load_eval_result, other.id, "u")
    assert report.applied and stored is not None and stored.claim_fingerprints == {_CRITERION: today}
    assert _guard(other_host, other.id).holding is None, "taken once, and released"
