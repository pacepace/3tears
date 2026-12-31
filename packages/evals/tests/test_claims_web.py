"""The web check of claims grading: a nominated claim checked on a host's search, inside the truth step.

Every behaviour is driven through the real runner over a scripted judge, which answers each call by the reply schema
it is sent, and a scripted search, so nothing is spent and each page is chosen. The web decides only a claim the judge
itself nominated (no case evidence bears on it, and the judge doubts it); case evidence is never searched past; the
candidate's own documents are never shown; a web verdict quotes a window it was shown; what was not checked reads
``skipped_cap`` and ``unverifiable``, never false; a port's failure loses the criterion once, never retried; and its
searches are billed as the cell's judge spend in rows of their own. A stored cell graded again under today's claim
definition searches nothing: its web step reads the windows the cell stored, through the spend action too, a claim it
nominates with no stored check reads unchecked and is counted as skipped, and stored checks of other claim evidence
refuse the criterion by name before any spend. Its pairing rules: a claim reads the stored check made at its place, of
its own proposition first and else of another (which its record names), each check once, up to the cell's budget; a
stored check that read no window stands, inconclusive, with no call; and a check a grade and the grade it replaced
both hold is read once. The text is invented: a reading room's almanac.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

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
from threetears.evals.kernel.capped_completion import prompt_token_bound
from threetears.evals.kernel.cassettes import CellCassettes
from threetears.evals.kernel.claims.grading import (
    claim_payload_bytes,
    criterion_ceiling,
    criterion_fingerprint,
    criterion_steps,
    within_the_trace,
)
from threetears.evals.kernel.claims.readings import claim_readings
from threetears.evals.kernel.claims.extraction import ExtractedClaim
from threetears.evals.kernel.claims.verification import WebGraded, truth_verdict
from threetears.evals.kernel.claims.failures import ClaimGradingFailed
from threetears.evals.kernel.claims.web import (
    StoredCheck,
    WebCheck,
    WebChecker,
    stored_checks,
    web_definition,
    web_order,
)
from threetears.evals.kernel.scoring import claim_cuts, claim_definitions, claims_mixed, pass_hat_k_cell
from threetears.evals.kernel.usage_capture import RoleUsageLedger
from threetears.evals.kernel.host import ReplayMiss
from threetears.evals.kernel.identity import IDENTITY_VERSION, DerivedVariantIdentity, compute_variant_key
from threetears.evals.kernel.provider import withhold_failure_detail
from threetears.evals.kernel.usage_capture import ExternalRateTable
from threetears.evals.run.budget import BudgetStoppedError, EvalRunCostCap
from threetears.evals.run.judge_service import JudgeService
from threetears.evals.run import runner as runner_module
from threetears.evals.run.runner import RunnerOptions, execute_run, run_one_result
from threetears.evals.kernel.claims import grading as grading_module
from threetears.evals.schema import models as models_module
from threetears.evals.kernel.claims.readings import claim_tally
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.run.judge import JUDGE_REQUEST_SETTINGS
from threetears.evals.run.lifecycle import rejudge_result
from threetears.evals.actions import Caller, eval_catalogue, standard_tools
from threetears.evals.ops import JobsStarted, OpsHost, await_job
from threetears.evals.run import Regrade, regrade
from threetears.evals.run.runner import StoredCell, StoredCells, judge_witnessed_output
from threetears.evals.run.witnessed import WitnessedJudging, record_witnessed_cell, stamp_witnessed_judge
from threetears.evals.schema.completion import BoundCompletionClient, CompletionClient, CompletionProtocolDefect
from threetears.evals.schema.job_lease import JobLease
from threetears.evals.schema import (
    QUERY_UNIT,
    TEXT_MAP_PIECES,
    ClaimUnitWeb,
    Segment,
    TextMap,
    TextMapPiece,
    WebPage,
    WebSearchResult,
)
from threetears.evals.schema.models import (
    CLAIM_TRACE_BYTES,
    ClaimCall,
    ClaimCitation,
    ClaimCriterion,
    ClaimEvidence,
    ClaimGrade,
    EvalTemplate,
    EvalTestCase,
    EvidenceDocument,
    GradedClaim,
    JudgedArtifact,
    PageBudget,
    RepairBudget,
    WebBudget,
    WebCheckRecord,
    WebWindow,
)
from threetears.evals.schema.values import SweepableValue
from threetears.evals.testing import RecordedWebSearch, RecordingRefused

_KIND = "claims-web-single-shot"
_JUDGE = "scripted/claims-judge"
_CRITERION = "almanac.claims"
_PORT = "scripted-search"

_FIRST = "The Lantern Almanac was first printed in 1921."
_SECOND = "Its pages were bound in green cloth."

#: The shelf notes the candidate itself was given: never shown to the web step.
_NOTES = EvidenceDocument(
    id="shelf-notes", provenance="run", title="Shelf notes", text="Shelf notes: the almanac's catalogue number is 77."
)

_SEGMENTS = (Segment(text=_FIRST, unit=0), Segment(text=_SECOND, unit=1), Segment(text="Again: " + _FIRST, unit=2))

_EVIDENCE = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(_NOTES,))

#: The same cell with no units: its web budget is spent in claim order, so a test scripting each check by its place
#: (a search that fails at the second claim) reads the step in the order it scripts.
_UNITLESS = ClaimEvidence(
    segmentation="sentences-v1",
    segments=tuple(Segment(text=segment.text, unit=None) for segment in _SEGMENTS),
    documents=(_NOTES,),
)

#: Case evidence that bears on no claim the cell states.
_ROOM_RULES = "Readers of the Lantern Almanac must wear gloves, and no volume leaves the reading room."

#: A page that states the first claim.
_PAGE = WebPage(
    url="https://example.org/almanac",
    title="The Lantern Almanac",
    text="The Lantern Almanac was first printed in 1921 by Harrow Press. It ran to forty pages.",
)


def _listed(segment: int, text: str, *, restates: str | None = None) -> dict[str, Any]:
    return {
        "segment": segment,
        "claim": text,
        "excerpt": text.rstrip("."),
        "specific": True,
        "hedged": False,
        "attributed": False,
        "scope": "world",
        "restates": restates,
    }


def _listing(*claims: dict[str, Any]) -> str:
    return json.dumps({"claims": list(claims)})


def _truth(claim: int, *, suspect: bool = True, cited: list[dict[str, Any]] | None = None) -> str:
    return json.dumps({"claims": [{"claim": claim, "citations": cited or [], "suspect": suspect}]})


def _truths(*claims: int) -> str:
    """One truth reply doubting each of ``claims``: what a call over a unit, or a cell with no units, answers."""
    return json.dumps({"claims": [{"claim": claim, "citations": [], "suspect": True} for claim in claims]})


def _verdict(outcome: str = "true", **overrides: Any) -> str:
    answer: dict[str, Any] = {
        "outcome": outcome,
        "ids": None,
        "subject": None,
        "value": None,
    }
    if outcome != "inconclusive":
        # The first window's first sentence: "The Lantern Almanac was first printed in 1921 by Harrow Press."
        answer.update(ids=["W1.1"], subject="The Lantern Almanac", value="1921")
    answer.update(overrides)
    return json.dumps(answer)


#: What each step answers by default: one claim, nominated, and found true on its page.
_ANSWERS: dict[str, str] = {
    "claim_listing": _listing(_listed(0, _FIRST)),
    "claim_truth": _truth(0),
    "claim_web_queries": json.dumps({"queries": ["Lantern Almanac first printed"]}),
    "claim_web_verdict": _verdict(),
    "claim_web_repair": _verdict(),
}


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
    sent_settings: Any = None


# parity-with: threetears.evals.schema.completion.BoundCompletionClient
@dataclass
class _FakeWebJudge:
    """Answers each call by the reply schema it is sent, from its script (the last answer repeats), or hangs.

    ``"hang"`` never answers; ``"cut"`` answers cut short at the output cap; ``"defective"`` answers with its
    ``sent_settings`` the wrong type, the host's protocol defect. ``reply_usd`` prices one schema's replies otherwise
    than the rest. ``usd_per_token`` prices each call by the tokens its prompt could be, as the shipped client does,
    and bills it that: a tokenizer that reads the prompt as the bound allows. Records each call's schema name and the prompt it was sent.
    """

    script: dict[str, list[Any]] = field(default_factory=dict)
    usd_per_call: float | None = None
    usd_per_token: float | None = None
    reply_usd: dict[str, float] = field(default_factory=dict)
    model_name: str = _JUDGE
    asked: list[str] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        if self.usd_per_token is not None:
            return self.usd_per_token * prompt_token_bound(system, user, response_format)
        return self.usd_per_call

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        name = (response_format or {}).get("json_schema", {}).get("name", "")
        self.asked.append(name)
        self.prompts.append(system + "\n" + user)
        answers = self.script.get(name) or [_ANSWERS[name]]
        answer = answers[min(self.asked.count(name), len(answers)) - 1]
        if answer == "hang":
            await asyncio.Event().wait()
        if isinstance(answer, BaseException):
            raise answer
        cost = self.reply_usd.get(name, _Reply.cost_usd)
        if self.usd_per_token is not None:
            cost = self.usd_per_token * prompt_token_bound(system, user, response_format)
        if answer == "cut":
            return _Reply(content='{"outcome": "tr', stop_reason="max_tokens", cost_usd=cost)
        if answer == "defective":
            return _Reply(content=_ANSWERS[name], sent_settings="fast", cost_usd=cost)
        return _Reply(content=answer, cost_usd=cost)

    async def aclose(self) -> None:
        """Nothing to release."""


# parity-with: threetears.evals.schema.web_search.WebSearch
@dataclass
class _FakeWebSearch:
    """Answers every query with its pages (``by_query`` first), or raises its failure; records every query asked."""

    pages: tuple[WebPage, ...] = (_PAGE,)
    usd_per_query: float | None = 0.01
    reported_usd: float | None = None
    by_query: dict[str, tuple[WebPage, ...]] = field(default_factory=dict)
    failure: BaseException | None = None
    identity: str = _PORT
    queries: list[str] = field(default_factory=list)
    #: Queries it answers without a search, as a host's cache does.
    cached: frozenset[str] = frozenset()

    async def search(self, query: str) -> WebSearchResult:
        self.queries.append(query)
        if self.failure is not None:
            raise self.failure
        pages = self.by_query.get(query, self.pages)
        if query in self.cached:
            return WebSearchResult(pages=pages, usd=self.reported_usd, searched=False)
        return WebSearchResult(pages=pages, usd=self.reported_usd)

    def price_ceiling(self) -> float | None:
        return self.usd_per_query


# parity-with: threetears.evals.kernel.candidate_kind.CandidateKind
class _FakeWebKind:
    """A single-shot kind graded by code that hands back one canned output and its claim evidence."""

    judged_artifact = JudgedArtifact.UNJUDGED

    def __init__(self, evidence: ClaimEvidence = _EVIDENCE) -> None:
        self.output = CandidateOutput(output=[{"answer": _FIRST}], claim_evidence=evidence)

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


_WEB = WebBudget(max_queries_per_claim=2, max_checked_per_cell=2, results_per_query=2, page_chars=400, window_chars=200)


def _criterion(**overrides: Any) -> ClaimCriterion:
    fields: dict[str, Any] = {
        "name": _CRITERION,
        "pages": PageBudget(per_document_chars=2000, total_chars=4000, window_chars=1000),
        "repairs": RepairBudget(rounds=2, max_items_per_cell=4),
        "web": _WEB,
        "judge": "builtin",
    }
    fields.update(overrides)
    return ClaimCriterion(**fields)


def _template(criterion: ClaimCriterion | None = None) -> EvalTemplate:
    return EvalTemplate(
        scope_id="u",
        name="almanac answers",
        intent="answer questions about the reading room's almanac",
        candidate_kind=_KIND,
        claim_criteria=[criterion or _criterion()],
    )


def _service(judge: _FakeWebJudge) -> JudgeService:
    return JudgeService(
        client_factory=lambda model, temperature: judge, configs={}, failure_describer=withhold_failure_detail
    )


_MODEL_ONLY = {"model": SweepableValue.of("test/model", display="test/model")}

_RATES = ExternalRateTable(rates={(_PORT, "query"): 0.01})


async def _cell(
    judge: _FakeWebJudge,
    port: Any,
    *,
    template: EvalTemplate | None = None,
    rates: ExternalRateTable | None = _RATES,
    evidence: ClaimEvidence = _EVIDENCE,
) -> Any:
    template = template or _template()
    kind = _FakeWebKind(evidence)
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
        options=RunnerOptions(
            candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}, web_search=port, external_rates=rates
        ),
        variant=DerivedVariantIdentity(
            variant_key=compute_variant_key(_MODEL_ONLY), identity_version=IDENTITY_VERSION, levers=_MODEL_ONLY
        ),
    )


async def test_a_nominated_claim_the_web_confirms_reads_true_ungrounded_by_a_quote_of_a_window_it_read() -> None:
    judge = _FakeWebJudge()
    port = _FakeWebSearch()

    result, trace = await _cell(judge, port)

    grade = trace.claim_grades[_CRITERION]
    (claim,) = grade.claims
    assert (claim.verdict, claim.graded_against, claim.nominated_by, claim.web) == (
        "true_ungrounded",
        "web",
        "judge",
        "checked",
    )
    assert judge.asked == ["claim_listing", "claim_truth", "claim_web_queries", "claim_web_verdict"]
    assert claim.decided_by == 3 and grade.calls[3].role == "web", "the reading call fixed the verdict"
    (record,) = grade.web
    assert record.queries == ("Lantern Almanac first printed",) and record.urls == (_PAGE.url,)
    assert [window.text for window in record.windows] == [_PAGE.text], "the windows read are stored on the trace"
    assert record.quote == "The Lantern Almanac was first printed in 1921 by Harrow Press."
    assert record.value_span is not None and (record.value_span.start, record.value_span.end) == (0, len(record.quote))
    assert port.queries == ["Lantern Almanac first printed"]
    (counts,) = result.claim_tallies[_CRITERION].by_judge
    assert (counts.true_ungrounded, counts.web_checked, counts.web_decided, counts.asserted_contradicted) == (
        1,
        1,
        1,
        0,
    )
    assert not grade.web_replayed


async def test_a_nominated_claim_a_window_contradicts_reads_contradicted_against_the_web() -> None:
    page = WebPage(url="https://example.org/almanac", title="", text="The Lantern Almanac was first printed in 1931.")
    contradiction = _verdict("false", value="1931")
    judge = _FakeWebJudge(script={"claim_web_verdict": [contradiction]})

    result, trace = await _cell(judge, _FakeWebSearch(pages=(page,)))

    (claim,) = trace.claim_grades[_CRITERION].claims
    assert (claim.verdict, claim.graded_against) == ("contradicted", "web")
    assert claim_readings(_CRITERION, result.claim_tallies[_CRITERION], grounded=False)[f"{_CRITERION}_false"] == 1


@pytest.mark.parametrize("stance", ["supports", "contradicts"])
async def test_case_evidence_decides_a_claim_the_web_never_searches_past(stance: str) -> None:
    case = EvidenceDocument(id="catalogue", provenance="case", title="Catalogue", text=_FIRST)
    evidence = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(case,))
    cited = {"ids": ["S1.1"], "stance": stance, "subject": "The Lantern Almanac", "value": "1921"}
    judge = _FakeWebJudge(script={"claim_truth": [_truth(0, suspect=False, cited=[cited])]})
    port = _FakeWebSearch()
    template = _template()
    kind = _FakeWebKind(evidence)

    _, trace = await run_one_result(
        toyhost_host(),
        template=template,
        test_case=EvalTestCase(template_id=template.id, scope_id="u"),
        subject_id="subj-1",
        model="test/model",
        k_iteration=1,
        eval_run_id="run-1",
        scope_id="u",
        judge_service=_service(judge),
        options=RunnerOptions(
            candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}, web_search=port, external_rates=_RATES
        ),
        variant=DerivedVariantIdentity(
            variant_key=compute_variant_key(_MODEL_ONLY), identity_version=IDENTITY_VERSION, levers=_MODEL_ONLY
        ),
    )

    (claim,) = trace.claim_grades[_CRITERION].claims
    assert claim.graded_against == "case" and claim.web == "none" and claim.nominated_by is None
    assert claim.verdict == ("supported" if stance == "supports" else "contradicted")
    assert port.queries == [] and "claim_web_queries" not in judge.asked, "the web never overrules case evidence"


async def test_a_case_conflict_the_reask_still_cites_both_sides_of_is_never_searched_with_the_web_on() -> None:
    """A conflict between case documents is the case's to settle: one its re-ask still cites both sides of reads
    unverifiable with the conflict, and the web never checks it, though the web is on and its budget is untouched."""
    later = "The Lantern Almanac was first printed in 1923."
    catalogue = EvidenceDocument(id="catalogue", provenance="case", title="Catalogue", text=_FIRST)
    press = EvidenceDocument(id="press-ledger", provenance="case", title="Press ledger", text=later)
    evidence = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(catalogue, press))
    both = [
        {"ids": ["S1.1"], "stance": "supports", "subject": "The Lantern Almanac", "value": "1921"},
        {"ids": ["S2.1"], "stance": "contradicts", "subject": "The Lantern Almanac", "value": "1923"},
    ]
    judge = _FakeWebJudge(
        script={
            "claim_truth": [_truth(0, suspect=False, cited=both)],
            "claim_reask": [json.dumps({"claims": [{"claim": 0, "citations": both}]})],
        }
    )
    port = _FakeWebSearch()

    result, trace = await _cell(judge, port, evidence=evidence)

    (claim,) = trace.claim_grades[_CRITERION].claims
    assert (claim.verdict, claim.graded_against, claim.evidence_conflict, claim.nominated_by, claim.web) == (
        "unverifiable",
        None,
        True,
        None,
        "none",
    )
    assert judge.asked.count("claim_reask") == 1
    assert port.queries == [] and "claim_web_queries" not in judge.asked, "the web never decides a case conflict"
    (counts,) = result.claim_tallies[_CRITERION].by_judge
    assert (counts.unverifiable, counts.evidence_conflicts) == (1, 1)


async def test_the_web_step_is_shown_neither_the_candidates_documents_nor_any_case_evidence() -> None:
    judge = _FakeWebJudge()
    case = EvidenceDocument(id="rules", provenance="case", title="Reading room rules", text=_ROOM_RULES)
    evidence = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(_NOTES, case))

    await _cell(judge, _FakeWebSearch(), evidence=evidence)

    truth = [prompt for name, prompt in zip(judge.asked, judge.prompts, strict=True) if name == "claim_truth"]
    assert truth and _ROOM_RULES in truth[0], "the control: the truth step was shown the case document"
    web_prompts = [prompt for name, prompt in zip(judge.asked, judge.prompts, strict=True) if "web" in name]
    assert web_prompts and not any(_NOTES.text in prompt or _ROOM_RULES in prompt for prompt in web_prompts)


async def test_searches_are_billed_to_the_judge_role_in_a_row_of_their_own_per_query() -> None:
    queries = json.dumps({"queries": ["Lantern Almanac first printed", "Lantern Almanac 1921"]})
    judge = _FakeWebJudge(script={"claim_web_queries": [queries]})

    result, _ = await _cell(judge, _FakeWebSearch())

    (row,) = [row for row in result.usage if row.role == "judge" and row.provider == _PORT]
    assert (row.provider_unit, row.provider_units, row.call_count) == ("query", 2, 2)
    assert (row.model, row.prompt_tokens, row.completion_tokens) == (None, None, None), "a search spends no tokens"
    assert row.cost_usd == pytest.approx(0.02) and row.price_source == f"{_PORT}:configured_rate"
    assert not [row for row in result.usage if row.role == "external"], "a search is judging, never production spend"
    (calls,) = [row for row in result.usage if row.role == "judge" and row.provider is None]
    assert calls.call_count == 4


async def test_a_host_counts_a_ports_searches_by_the_unit_the_schema_names() -> None:
    result, _ = await _cell(_FakeWebJudge(), _FakeWebSearch())

    searched = [row for row in result.usage if row.role == "judge" and row.provider_unit == QUERY_UNIT]
    assert [(row.provider, row.provider_units) for row in searched] == [(_PORT, 1)]
    assert QUERY_UNIT == "query", "stored rows name it, so a rename leaves every search already counted behind"


async def test_a_cache_hit_beside_a_live_search_at_a_rate_of_nothing_is_a_call_of_no_query_unit() -> None:
    # Both report they cost nothing, so they share one row: its units are the searches made, its calls every answer.
    queries = json.dumps({"queries": ["Lantern Almanac first printed", "Lantern Almanac 1921"]})
    judge = _FakeWebJudge(script={"claim_web_queries": [queries]})
    port = _FakeWebSearch(reported_usd=0.0, cached=frozenset({"Lantern Almanac 1921"}))

    result, _ = await _cell(judge, port, rates=ExternalRateTable(rates={(_PORT, "query"): 0.0}))

    assert port.queries == ["Lantern Almanac first printed", "Lantern Almanac 1921"]
    (row,) = [row for row in result.usage if row.role == "judge" and row.provider == _PORT]
    assert (row.provider_unit, row.provider_units, row.call_count) == ("query", 1, 2)
    assert (row.cost_usd, row.price_source) == (0.0, f"{_PORT}:reported")


async def test_an_answer_served_without_a_search_and_no_cost_is_billed_nothing_in_a_row_of_its_own() -> None:
    queries = json.dumps({"queries": ["Lantern Almanac first printed", "Lantern Almanac 1921"]})
    judge = _FakeWebJudge(script={"claim_web_queries": [queries]})
    port = _FakeWebSearch(cached=frozenset({"Lantern Almanac 1921"}))

    result, _ = await _cell(judge, port)

    rows = {row.price_source: row for row in result.usage if row.provider == _PORT}
    searched, served = rows[f"{_PORT}:configured_rate"], rows[f"{_PORT}:not_searched"]
    assert (searched.provider_units, searched.call_count, searched.cost_usd) == (1, 1, 0.01)
    assert (served.provider_units, served.call_count, served.cost_usd) == (0, 1, 0.0), "no rate prices no search"


def test_a_result_left_unsaid_reads_searched_unless_replayed_and_never_says_both() -> None:
    assert WebSearchResult(pages=()).searched is True
    assert WebSearchResult(pages=(), replayed=True).searched is False
    assert WebSearchResult(pages=(), searched=False).searched is False
    with pytest.raises(ValueError, match="replayed=True with searched=True"):
        WebSearchResult(pages=(), replayed=True, searched=True)


async def test_a_port_with_no_declared_rate_bills_each_query_at_its_own_ceiling_named_as_such() -> None:
    result, _ = await _cell(_FakeWebJudge(), _FakeWebSearch(usd_per_query=0.005), rates=None)

    (row,) = [row for row in result.usage if row.provider == _PORT]
    assert (row.cost_usd, row.price_source) == (0.005, f"{_PORT}:price_ceiling")


async def test_a_decisive_answer_citing_an_id_of_no_window_read_is_asked_again_and_the_fixed_answer_stands() -> None:
    invented = _verdict(ids=["W9.1"])
    judge = _FakeWebJudge(script={"claim_web_verdict": [invented]})

    _, trace = await _cell(judge, _FakeWebSearch())

    assert judge.asked[-2:] == ["claim_web_verdict", "claim_web_repair"]
    grade = trace.claim_grades[_CRITERION]
    (claim,) = grade.claims
    assert claim.verdict == "true_ungrounded" and grade.calls[claim.decided_by or 0].role == "repair"


#: A case document that supports the second claim, so the cell holds a verdict case evidence decided.
_BINDING = EvidenceDocument(id="binding", provenance="case", title="Binding notes", text=_SECOND)

#: Two claims: the first nominated for the web, the second supported by case evidence.
_MIXED = {
    "claim_listing": [_listing(_listed(0, _FIRST), _listed(1, _SECOND))],
    "claim_truth": [
        _truth(0),
        _truth(
            1,
            suspect=False,
            cited=[{"ids": ["S1.1"], "stance": "supports", "subject": "Its pages", "value": "green cloth"}],
        ),
    ],
}

_UNQUOTED = _verdict("false", ids=["W9.1"])


@pytest.mark.parametrize(
    ("script", "port", "loss"),
    [
        pytest.param(
            {"claim_web_verdict": [_UNQUOTED], "claim_web_repair": [_UNQUOTED]},
            None,
            "repair_budget_spent",
            id="unquoted",
        ),
        pytest.param({"claim_web_queries": ["not json"]}, None, "unreadable", id="unreadable"),
        pytest.param({"claim_web_verdict": ["cut"]}, None, "cut_short", id="cut-short"),
        pytest.param(
            {"claim_web_verdict": [ConnectionError("the provider is unavailable")]},
            None,
            "provider_error",
            id="provider",
        ),
        pytest.param({}, ConnectionError("the search is unavailable"), "port_error", id="port"),
    ],
)
async def test_a_failed_web_step_is_its_own_loss_and_every_verdict_case_evidence_decided_stands(
    script: dict[str, list[Any]], port: BaseException | None, loss: str
) -> None:
    # A failure here must never cost a cell its case-decided truth: how many claims the judge doubts differs by arm.
    judge = _FakeWebJudge(script={**_MIXED, **script})
    evidence = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(_BINDING,))

    result, trace = await _cell(judge, _FakeWebSearch(failure=port), evidence=evidence)

    assert result.claim_failures == {}, "a web step's failure is never the criterion's loss"
    tally = result.claim_tallies[_CRITERION]
    assert tally.web_loss == loss
    grade = trace.claim_grades[_CRITERION]
    assert grade.web_loss == loss and grade.web == ()
    doubted, supported = grade.claims
    assert (doubted.web, doubted.verdict, doubted.graded_against) == ("lost", "unverifiable", None)
    assert (supported.verdict, supported.graded_against) == ("supported", "case"), "case evidence's verdict stands"
    (counts,) = tally.by_judge
    assert (counts.asserted_contradicted, counts.unverifiable, counts.web_skipped) == (0, 1, 0), "never read as false"
    assert claim_tally(grade, evidence, grounded_in=None).web_loss == loss, "recomputed from the stored grade, it stays"


def _no_window(ref: str) -> str:
    """What the web step names to the model when an answer cites a window it was not shown."""
    return f"it cites {ref}, which is no sentence, row or title shown for this claim; cite only ids of the evidence shown for it"


async def test_a_web_step_its_repairs_lose_keeps_its_calls_and_the_failure_each_repair_named() -> None:
    # Each repair's answer fails anew: the record keeps the fault each repair was asked to fix, and the last
    # answer's own fault as the failure that spent the budget.
    judge = _FakeWebJudge(
        script={
            "claim_web_verdict": [_verdict(ids=["W9.1"])],
            "claim_web_repair": [_verdict(ids=["W8.1"]), _verdict(ids=["W7.1"])],
        }
    )

    result, trace = await _cell(judge, _FakeWebSearch())

    assert result.claim_failures == {} and result.claim_tallies[_CRITERION].web_loss == "repair_budget_spent"
    record = trace.claim_losses[_CRITERION]
    assert [(call.step, call.role, call.reason) for call in record.calls] == [
        ("extract", "extract", None),
        ("truth", "truth", None),
        ("web", "web", None),
        ("web", "web", None),
        ("web", "repair", _no_window("W9.1")),
        ("web", "repair", _no_window("W8.1")),
    ], "each repair names the failure it was asked to fix"
    assert record.failure == (
        "web step: the web check of claim 0 could not be repaired within the step's repair budget: "
        + _no_window("W7.1")
    ), "the failure kept is the last answer's own, which no call named"
    assert [ClaimCall.model_validate(call.model_dump(exclude={"step", "reason"})) for call in record.calls] == list(
        trace.claim_grades[_CRITERION].calls
    ), "the calls kept are the grade's own, in its order"


async def test_a_search_port_failing_keeps_the_web_steps_calls_and_never_the_ports_message() -> None:
    judge = _FakeWebJudge()

    result, trace = await _cell(judge, _FakeWebSearch(failure=ConnectionError("the search is unavailable")))

    assert result.claim_tallies[_CRITERION].web_loss == "port_error"
    record = trace.claim_losses[_CRITERION]
    assert [call.step for call in record.calls][-1] == "web", "the call that wrote the search is kept"
    assert record.failure is None and "unavailable" not in record.model_dump_json(), "the port's message is its own"


async def test_web_replies_asked_again_after_they_could_not_be_read_keep_why_they_could_not() -> None:
    judge = _FakeWebJudge(
        script={
            "claim_web_queries": ["not json", _ANSWERS["claim_web_queries"]],
            "claim_web_verdict": ["not json", _verdict(ids=["W9.1"])],
            "claim_web_repair": [_verdict(ids=["W9.1"])],
        }
    )

    result, trace = await _cell(judge, _FakeWebSearch())

    assert result.claim_tallies[_CRITERION].web_loss == "repair_budget_spent"
    web = [call for call in trace.claim_losses[_CRITERION].calls if call.role == "web"]
    assert len(web) == 4 and web[0].reason is None and web[2].reason is None, "each first ask names nothing"
    assert web[1].reason and web[3].reason, "the searches and the reading asked again each name why"


async def test_claims_past_the_cells_web_budget_read_skipped_cap_and_unverifiable_never_false() -> None:
    listing = _listing(_listed(0, _FIRST), _listed(1, _SECOND))
    judge = _FakeWebJudge(script={"claim_listing": [listing], "claim_truth": [_truth(0), _truth(1)]})
    template = _template(_criterion(web=_WEB.model_copy(update={"max_checked_per_cell": 1})))

    result, trace = await _cell(judge, _FakeWebSearch(), template=template)

    # Which of the two units' claims the one check reaches is the spread's (test_the_web_budget_checks_one_...).
    checked, skipped = sorted(trace.claim_grades[_CRITERION].claims, key=lambda claim: claim.web)
    assert (checked.web, checked.verdict) == ("checked", "true_ungrounded")
    assert (skipped.web, skipped.verdict, skipped.graded_against) == ("skipped_cap", "unverifiable", None)
    readings = claim_readings(_CRITERION, result.claim_tallies[_CRITERION], grounded=False)
    assert readings[f"{_CRITERION}_web_skipped"] == 1 and readings[f"{_CRITERION}_false"] == 0
    assert judge.asked.count("claim_web_queries") == 1


async def test_a_restatement_takes_its_originals_web_outcome_from_the_one_check_made() -> None:
    listing = _listing(_listed(0, _FIRST), {**_listed(2, _FIRST), "restates": _FIRST.rstrip(".")})
    contradiction = _verdict("false", value="1931")
    page = WebPage(url="https://example.org/almanac", title="", text="The Lantern Almanac was first printed in 1931.")
    judge = _FakeWebJudge(script={"claim_listing": [listing], "claim_web_verdict": [contradiction]})
    port = _FakeWebSearch(pages=(page,))

    result, trace = await _cell(judge, port)

    grade = trace.claim_grades[_CRITERION]
    original, again = grade.claims
    assert (again.web, again.verdict, again.graded_against) == ("checked", "contradicted", "web")
    assert again.decided_by == original.decided_by
    assert [record.claim for record in grade.web] == [0], "one check, the original's, which the restatement shares"
    assert len(port.queries) == 1
    (counts,) = result.claim_tallies[_CRITERION].by_judge
    assert counts.asserted_contradicted == 2, "a restatement is counted as heard, with its original's verdict"


async def test_a_port_failing_a_search_is_never_retried_and_keeps_the_checks_already_decided() -> None:
    listing = _listing(_listed(0, _FIRST), _listed(1, _SECOND))
    queries = [json.dumps({"queries": ["first"]}), json.dumps({"queries": ["second"]})]
    judge = _FakeWebJudge(
        script={"claim_listing": [listing], "claim_truth": [_truths(0, 1)], "claim_web_queries": queries}
    )

    @dataclass
    class _FailsSecond(_FakeWebSearch):  # parity-exempt: a scripted search whose second query fails, for one test
        async def search(self, query: str) -> WebSearchResult:
            if query == "second":
                self.queries.append(query)
                raise ConnectionError("the search is unavailable")
            return await super().search(query)

    port = _FailsSecond()

    result, trace = await _cell(judge, port, evidence=_UNITLESS)

    assert port.queries == ["first", "second"], "the engine never retries a port's search"
    first, second = trace.claim_grades[_CRITERION].claims
    assert (first.web, first.verdict) == ("checked", "true_ungrounded"), "the check already decided stands"
    assert (second.web, second.verdict) == ("lost", "unverifiable")
    assert result.claim_tallies[_CRITERION].web_loss == "port_error" and result.claim_failures == {}
    (row,) = [row for row in result.usage if row.provider == _PORT]
    assert row.call_count == 2, "a search sent is billed, answered or not"


async def test_a_replay_miss_from_the_port_fails_the_run_naming_the_search(tmp_path: Path) -> None:
    recording = tmp_path / "search.jsonl"
    recorder = RecordedWebSearch.record(_FakeWebSearch(), recording)
    await recorder.search("something else entirely")

    with pytest.raises(ReplayMiss, match="Lantern Almanac first printed"):
        await _cell(_FakeWebJudge(), RecordedWebSearch.replay(recording))


async def test_a_recorded_search_replays_by_identity_and_query_and_its_grades_say_they_were_replayed(
    tmp_path: Path,
) -> None:
    recording = tmp_path / "search.jsonl"
    live = _FakeWebSearch()
    _, recorded = await _cell(_FakeWebJudge(), RecordedWebSearch.record(live, recording))
    replaying = RecordedWebSearch.replay(recording)

    result, replayed = await _cell(_FakeWebJudge(), replaying)

    assert replaying.identity == _PORT and replaying.price_ceiling() == 0.0
    assert replayed.claim_grades[_CRITERION].web == recorded.claim_grades[_CRITERION].web
    assert replayed.claim_grades[_CRITERION].web_replayed and not recorded.claim_grades[_CRITERION].web_replayed
    assert len(live.queries) == 1, "the replay searched nothing"
    (row,) = [row for row in result.usage if row.provider == _PORT]
    assert row.cost_usd == 0.0, "a replay spends nothing, whatever rate the run declares"
    assert (row.provider_units, row.call_count) == (0, 1), "a replay is a call of the port and no search"


async def test_recording_a_query_the_file_holds_answers_from_the_file(tmp_path: Path) -> None:
    live = _FakeWebSearch()
    recording = tmp_path / "search.jsonl"
    recorder = RecordedWebSearch.record(live, recording)

    first = await recorder.search("q")
    again = await recorder.search("q")
    later = await RecordedWebSearch.record(live, recording).search("q")

    assert live.queries == ["q"], "a query the recording holds is never searched live again"
    assert again.pages == first.pages == later.pages and (again.usd, later.usd) == (0.0, 0.0)
    assert not first.replayed and not again.replayed, "a repeat of this port's own live search is no replay"
    assert later.replayed, "an answer from a recording made earlier is"
    assert first.searched and not again.searched and not later.searched, "only the live answer searched"


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85"], ids=["line", "paragraph", "next-line"])
async def test_a_page_whose_text_holds_a_unicode_line_separator_replays_as_it_was_recorded(
    tmp_path: Path, separator: str
) -> None:
    page = dataclasses.replace(_PAGE, text=f"before{separator}after")
    recording = tmp_path / "search.jsonl"
    await RecordedWebSearch.record(_FakeWebSearch(pages=(page,)), recording).search("q")

    assert (await RecordedWebSearch.replay(recording).search("q")).pages == (page,)


async def test_two_searches_of_one_query_at_once_are_both_answered_what_the_replay_serves(tmp_path: Path) -> None:
    """Both miss the recording and both search live, and the engine answers them differently."""
    both_asked = asyncio.Barrier(2)

    @dataclass
    class _FakeMovingWeb(_FakeWebSearch):
        """A live search whose results change between two calls, which overlap."""

        async def search(self, query: str) -> WebSearchResult:
            self.queries.append(query)
            nth = len(self.queries)
            await both_asked.wait()
            return WebSearchResult(pages=(dataclasses.replace(_PAGE, text=f"answer {nth}"),), usd=0.01 * nth)

    live = _FakeMovingWeb()
    recording = tmp_path / "search.jsonl"
    recorder = RecordedWebSearch.record(live, recording)

    async with asyncio.timeout(10):
        answers = await asyncio.gather(recorder.search("q"), recorder.search("q"))
    served = await RecordedWebSearch.replay(recording).search("q")

    assert live.queries == ["q", "q"], "the control: both were sent"
    assert [answer.pages for answer in answers] == [served.pages, served.pages]
    assert sorted(answer.usd or 0.0 for answer in answers) == [0.01, 0.02], "each search says what it cost itself"
    assert all(answer.searched and not answer.replayed for answer in answers), "each sent a search"


async def test_a_recording_run_that_repeats_a_query_never_marks_its_own_grades_replayed(tmp_path: Path) -> None:
    # Two claims whose checks write the same search: the second is answered from the recording this run just made.
    listing = _listing(_listed(0, _FIRST), _listed(1, _SECOND))
    judge = _FakeWebJudge(script={"claim_listing": [listing], "claim_truth": [_truth(0), _truth(1)]})
    live = _FakeWebSearch()

    result, trace = await _cell(judge, RecordedWebSearch.record(live, tmp_path / "search.jsonl"))

    grade = trace.claim_grades[_CRITERION]
    assert len(grade.web) == 2 and live.queries == ["Lantern Almanac first printed"], "the control: one live search"
    assert not grade.web_replayed, "the run searched live, and its grades say so"
    units = sum(row.provider_units or 0 for row in result.usage if row.provider == _PORT)
    calls = sum(row.call_count or 0 for row in result.usage if row.provider == _PORT)
    assert (units, calls) == (1, 2), "the repeat is a call of the port, billed no query unit"


async def test_a_recording_takes_one_port_and_refuses_a_second_onto_its_file(tmp_path: Path) -> None:
    recording = tmp_path / "search.jsonl"
    await RecordedWebSearch.record(_FakeWebSearch(), recording).search("q")

    with pytest.raises(RecordingRefused, match="a file of its own"):
        RecordedWebSearch.record(_FakeWebSearch(identity="another-search"), recording)
    with pytest.raises(RecordingRefused, match="does not exist"):
        RecordedWebSearch.replay(tmp_path / "missing.jsonl")


async def test_a_criterion_with_a_web_budget_and_no_port_is_refused_before_any_call() -> None:
    judge = _FakeWebJudge()

    with pytest.raises(ValueError, match="has no web search"):
        await _cell(judge, None)
    assert judge.asked == []


async def _run(
    port: Any,
    *,
    rates: ExternalRateTable | None,
    cap_usd: float | None,
    judge: _FakeWebJudge | None = None,
    template: EvalTemplate | None = None,
    evidence: ClaimEvidence = _EVIDENCE,
) -> Any:
    judge = judge or _FakeWebJudge()
    template = template or _template()
    host = toyhost_host()
    case = EvalTestCase(template_id=template.id, scope_id="u")
    run = make_eval_run(
        scope_id="u", template_id=template.id, candidate_kind=_KIND, test_case_ids=[case.id], judge_model=_JUDGE
    )
    off_loop(host.storage.save_eval_run, run)
    cap = EvalRunCostCap(run.id, cap_usd, enabled=True) if cap_usd is not None else None
    kind = _FakeWebKind(evidence)
    try:
        await execute_run(
            host,
            run=run,
            template=template,
            test_cases=[case],
            judge_service=_service(judge),
            options=RunnerOptions(
                candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}, web_search=port, external_rates=rates
            ),
            **cast("dict[str, Any]", {"budget_gate": cap.check, "on_cost": cap.record} if cap is not None else {}),
        )
    except BudgetStoppedError:
        pass
    return judge, off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)


async def test_an_unpriced_port_under_an_enforcing_cap_is_refused_at_launch_unless_a_rate_prices_it() -> None:
    unpriced = _FakeWebSearch(usd_per_query=None)

    with pytest.raises(ValueError, match="states no price_ceiling"):
        await _run(unpriced, rates=None, cap_usd=5.0)
    judge, (result,) = await _run(unpriced, rates=_RATES, cap_usd=5.0)
    assert "claim_web_verdict" in judge.asked and result.claim_tallies
    _, (uncapped,) = await _run(unpriced, rates=None, cap_usd=None)
    (row,) = [row for row in uncapped.usage if row.provider == _PORT]
    assert row.cost_usd is None, "with no cap, an unpriced port's searches are counted and unpriced"


async def test_a_cost_cap_refusing_the_web_step_leaves_its_claims_unchecked_and_truth_standing() -> None:
    # The judge's calls are unpriced, so each is sent only while the run is within its $0.003 cap; each costs $0.002.
    # The listing and the truth call go out; the call writing the searches is refused.
    judge, (result,) = await _run(_FakeWebSearch(usd_per_query=0.0), rates=None, cap_usd=0.003)

    assert judge.asked == ["claim_listing", "claim_truth"]
    assert result.claim_failures == {}, "a web step the cap refused is no loss of the criterion"
    (counts,) = result.claim_tallies[_CRITERION].by_judge
    assert (counts.web_skipped, counts.unverifiable, counts.asserted_contradicted) == (1, 1, 0)


async def test_a_deadline_in_the_web_step_keeps_truth_and_reads_the_unchecked_claims_skipped() -> None:
    judge = _FakeWebJudge(script={"claim_web_queries": ["hang"]})
    template = _template()
    host = toyhost_host()
    case = EvalTestCase(template_id=template.id, scope_id="u")
    run = make_eval_run(
        scope_id="u", template_id=template.id, candidate_kind=_KIND, test_case_ids=[case.id], judge_model=_JUDGE
    )
    off_loop(host.storage.save_eval_run, run)
    kind = _FakeWebKind()

    await execute_run(
        host,
        run=run,
        template=template,
        test_cases=[case],
        judge_service=_service(judge),
        options=RunnerOptions(
            candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)},
            web_search=_FakeWebSearch(),
            external_rates=_RATES,
            cell_timeout_s=0.5,
        ),
    )

    (result,) = off_loop(host.storage.query_eval_results_by_run, run.id, run.scope_id)
    assert result.termination == "cell_timeout" and result.claim_failures == {}
    (counts,) = result.claim_tallies[_CRITERION].by_judge
    assert (counts.web_skipped, counts.unverifiable) == (1, 1)


def test_the_web_step_is_priced_per_claim_checked_with_its_own_repair_budget() -> None:
    judge = _FakeWebJudge(usd_per_call=1.0)
    criterion = _criterion(web=_WEB.model_copy(update={"max_checked_per_cell": 1}))
    # Three units, three attempts each, four repairs per step: the extraction 3 + 4 and the truth step 3 x 3 + 4.
    # The web step: per claim checked (one), 3 query calls + 2 searches at $0.5 + 3 reading calls; then 4 repairs.
    assert (
        criterion_ceiling(criterion, _EVIDENCE, key=None, client=cast(CompletionClient, judge), query_usd=0.5)
        == 7 + 13 + 7 + 4
    )
    assert criterion_ceiling(criterion, _EVIDENCE, key=None, client=cast(CompletionClient, judge)) is None, (
        "an unpriced search bounds nothing"
    )


def test_a_criterions_fingerprint_moves_with_its_web_budget() -> None:
    def fingerprint(criterion: ClaimCriterion) -> str:
        return criterion_fingerprint(criterion, *criterion_steps(criterion, cast(CompletionClient, _FakeWebJudge())))

    base = fingerprint(_criterion())
    assert fingerprint(_criterion(web=None)) != base
    assert fingerprint(_criterion(web=_WEB.model_copy(update={"results_per_query": 1}))) != base


def _graded(**changes: Any) -> GradedClaim:
    fields: dict[str, Any] = {
        "segment": 0,
        "unit": 0,
        "claim": _FIRST,
        "excerpt": _FIRST,
        "start": 0,
        "end": len(_FIRST),
        "scope": "world",
        "specific": True,
        "hedged": False,
        "attributed": False,
        "suspect": True,
        "nominated_by": "judge",
        "verdict": "contradicted",
        "graded_against": "web",
        "web": "checked",
        "decided_by": 0,
    }
    fields.update(changes)
    return GradedClaim(**fields)


def _grade(claims: tuple[GradedClaim, ...], web: tuple[WebCheckRecord, ...]) -> ClaimGrade:
    return ClaimGrade(
        criterion_fingerprint="a" * 64,
        claim_evidence_digest="b" * 64,
        calls=(ClaimCall(role="web", served_model=_JUDGE, judge_temperature=0.0),),
        claims=claims,
        web=web,
    )


_RECORD = WebCheckRecord(
    claim=0,
    queries=("q",),
    windows=(WebWindow(url="https://example.org/a", text="It was first printed in 1931."),),
    outcome="false",
    deciding_url="https://example.org/a",
    quote="It was first printed in 1931.",
    value_span=cast(Any, {"start": 24, "end": 28}),
)


def test_a_grade_holds_one_web_record_per_check_which_each_restatement_shares() -> None:
    again = _graded(segment=0, restates=0)

    assert _grade((_graded(), again), (_RECORD,)).claims[1].web == "checked"
    with pytest.raises(ValidationError, match="takes its original's web check"):
        _grade((_graded(), _graded(restates=0, web="none", verdict="unverifiable", graded_against=None)), (_RECORD,))
    with pytest.raises(ValidationError, match="its claims read checked"):
        _grade((_graded(), again), (_RECORD, _RECORD.model_copy(update={"claim": 1})))
    with pytest.raises(ValidationError, match="web check found 'false'"):
        _grade((_graded(), _graded(restates=0, verdict="true_ungrounded")), (_RECORD,))


async def test_a_search_whose_result_reports_its_cost_is_billed_at_that_over_any_declared_rate() -> None:
    result, _ = await _cell(_FakeWebJudge(), _FakeWebSearch(reported_usd=0.003))

    (row,) = [row for row in result.usage if row.provider == _PORT]
    assert (row.cost_usd, row.price_source) == (0.003, f"{_PORT}:reported")


async def test_only_the_first_results_per_query_of_a_search_are_read() -> None:
    pages = tuple(
        WebPage(url=f"https://example.org/{n}", title="", text=f"The Lantern Almanac, page {n}.") for n in range(3)
    )
    template = _template(_criterion(web=_WEB.model_copy(update={"results_per_query": 2})))

    _, trace = await _cell(
        _FakeWebJudge(script={"claim_web_verdict": [_verdict("inconclusive")]}),
        _FakeWebSearch(pages=pages),
        template=template,
    )

    (record,) = trace.claim_grades[_CRITERION].web
    assert record.urls == ("https://example.org/0", "https://example.org/1")
    assert {window.url for window in record.windows} == {"https://example.org/0", "https://example.org/1"}


async def test_a_page_two_searches_return_is_read_once() -> None:
    queries = json.dumps({"queries": ["Lantern Almanac first printed", "Lantern Almanac 1921"]})

    _, trace = await _cell(_FakeWebJudge(script={"claim_web_queries": [queries]}), _FakeWebSearch())

    (record,) = trace.claim_grades[_CRITERION].web
    assert record.urls == (_PAGE.url, _PAGE.url), "every result is recorded, in order"
    assert [window.url for window in record.windows] == [_PAGE.url], "and the page is read once"


async def test_at_most_page_chars_of_a_page_is_read_in_windows_cut_around_the_claim() -> None:
    filler = "The reading room opens at nine and closes at five. " * 40
    page = WebPage(url="https://example.org/long", title="", text=filler + _PAGE.text + " " + filler)
    budget = _WEB.model_copy(update={"page_chars": 300, "window_chars": 100})

    _, trace = await _cell(
        _FakeWebJudge(script={"claim_web_verdict": [_verdict("inconclusive")]}),
        _FakeWebSearch(pages=(page,)),
        template=_template(_criterion(web=budget)),
    )

    (record,) = trace.claim_grades[_CRITERION].web
    assert len(page.text) > 3 * 300 and sum(len(window.text) for window in record.windows) <= 300
    assert any("1921" in window.text for window in record.windows), "the windows read are those the claim names"


async def test_a_reply_writing_more_searches_than_the_budget_is_asked_again() -> None:
    too_many = json.dumps({"queries": ["a", "b", "c"]})
    judge = _FakeWebJudge(script={"claim_web_queries": [too_many, _ANSWERS["claim_web_queries"]]})
    port = _FakeWebSearch()

    await _cell(judge, port)

    assert judge.asked.count("claim_web_queries") == 2 and port.queries == ["Lantern Almanac first printed"]


async def _witnessed_judged(judge: _FakeWebJudge, port: Any, **options: Any) -> Any:
    """``judge_witnessed_output`` over one witnessed cell of the almanac answer, on ``port``."""
    template = _template()
    return await judge_witnessed_output(
        template=template,
        test_case=EvalTestCase(template_id=template.id, scope_id="u"),
        output=CandidateOutput(output=[{"answer": _FIRST}], claim_evidence=_EVIDENCE),
        goal_outcomes=[],
        judged_artifact=JudgedArtifact.UNJUDGED,
        judge_service=_service(judge),
        concurrency=1,
        eval_run_id="run-1",
        web_search=port,
        **options,
    )


async def test_a_witnessed_cell_checks_its_nominated_claims_on_the_web_search_it_is_handed() -> None:
    judge = _FakeWebJudge()
    port = _FakeWebSearch()

    judged, _ = await _witnessed_judged(judge, port, external_rates=_RATES)

    assert judged.claims is not None and judged.claims.failures == {}
    (counts,) = judged.claims.tallies[_CRITERION].by_judge
    assert (counts.true_ungrounded, counts.web_checked) == (1, 1) and port.queries == ["Lantern Almanac first printed"]
    (row,) = [row for row in judged.usage if row.provider == _PORT]
    assert (row.role, row.provider_unit, row.call_count, row.cost_usd) == ("judge", "query", 1, 0.01)


@pytest.mark.parametrize(
    ("port", "options", "refusal"),
    [
        pytest.param(None, {}, "has no web search", id="no-port"),
        pytest.param(
            _FakeWebSearch(usd_per_query=None), {"enforced": True}, "states no price_ceiling", id="unpriced-enforced"
        ),
        pytest.param(_FakeWebSearch(usd_per_query=-1.0), {}, "a ceiling is a finite amount", id="ceiling-no-amount"),
    ],
)
async def test_a_witnessed_cell_is_refused_by_the_runs_own_web_rule_before_any_call(
    port: Any, options: dict[str, Any], refusal: str
) -> None:
    judge = _FakeWebJudge()

    with pytest.raises(ValueError, match=refusal):
        await _witnessed_judged(judge, port, **options)

    assert judge.asked == []


async def test_an_unpriced_port_on_a_witnessed_cell_is_admitted_when_a_rate_prices_it_or_nothing_is_enforced() -> None:
    priced, _ = await _witnessed_judged(
        _FakeWebJudge(), _FakeWebSearch(usd_per_query=None), external_rates=_RATES, enforced=True
    )
    unenforced, _ = await _witnessed_judged(_FakeWebJudge(), _FakeWebSearch(usd_per_query=None))

    assert [row.cost_usd for row in priced.usage if row.provider == _PORT] == [0.01]
    assert [row.cost_usd for row in unenforced.usage if row.provider == _PORT] == [None], "counted, unpriced"


async def test_a_port_whose_ceiling_is_no_amount_is_refused_at_launch_with_no_cap() -> None:
    with pytest.raises(ValueError, match="a ceiling is a finite amount"):
        await _run(_FakeWebSearch(usd_per_query=-1.0), rates=None, cap_usd=None)


async def test_a_hold_overflow_inside_the_web_step_reads_skipped_cap_and_truth_stands() -> None:
    # The port says its search cost far more than its ceiling: the hold the criterion was priced at has no room left
    # for the reading call, which is the criterion's own hold refusing it, never a loss of the web step.
    judge = _FakeWebJudge(usd_per_call=0.001)

    judge, (result,) = await _run(_FakeWebSearch(reported_usd=5.0), rates=None, cap_usd=1000.0, judge=judge)

    assert "claim_web_queries" in judge.asked and "claim_web_verdict" not in judge.asked
    assert result.claim_failures == {}
    tally = result.claim_tallies[_CRITERION]
    (counts,) = tally.by_judge
    assert tally.web_loss is None and (counts.web_skipped, counts.unverifiable) == (1, 1), "a budget stop, no loss"


async def _stored_web_cell(
    first: _FakeWebJudge,
    again: _FakeWebJudge,
    port: Any,
    *,
    template: EvalTemplate | None = None,
    evidence: ClaimEvidence = _EVIDENCE,
) -> tuple[Any, Any]:
    """One cell graded by ``first`` on ``port`` and stored under a finished run, on a host whose judge is ``again``."""
    host = toyhost_host(clients=lambda role, model, *, temperature=None: cast(BoundCompletionClient, again))
    template = template or _template()
    case = EvalTestCase(template_id=template.id, scope_id="u")
    off_loop(host.storage.save_template, template)
    off_loop(host.storage.save_test_case, case)
    run = make_eval_run(
        scope_id="u",
        template_id=template.id,
        candidate_kind=_KIND,
        test_case_ids=[case.id],
        status="completed",
        judge_model=_JUDGE,
        effective_judges={},
        judge_asked_settings=JUDGE_REQUEST_SETTINGS,
    )
    off_loop(host.storage.save_eval_run, run)
    kind = _FakeWebKind(evidence)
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
            candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}, web_search=port, external_rates=_RATES
        ),
        variant=DerivedVariantIdentity(
            variant_key=compute_variant_key(_MODEL_ONLY), identity_version=IDENTITY_VERSION, levers=_MODEL_ONLY
        ),
    )
    off_loop(host.storage.save_eval_result, outcome.result, outcome.trace)
    return host, outcome.result


_LOST_FIRST = {"claim_listing": [ConnectionError("the provider is unavailable")]}


async def test_a_rejudge_grades_a_lost_web_criterion_again_whole_searching_through_the_port_it_is_handed() -> None:
    host, result = await _stored_web_cell(_FakeWebJudge(script=_LOST_FIRST), _FakeWebJudge(), _FakeWebSearch())
    assert result.claim_failures == {_CRITERION: "provider_error"}
    port = _FakeWebSearch()

    rejudged = await rejudge_result(host, result.id, "u", web_search=port)

    assert port.queries == ["Lantern Almanac first printed"], "the web step searched live through the port"
    assert rejudged.claim_failures == {} and rejudged.claim_tallies[_CRITERION].by_judge[0].true_ungrounded == 1
    stored = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored is not None and stored.claim_grades[_CRITERION].web[0].urls == (_PAGE.url,)
    (rescore,) = rejudged.claim_rescores
    (searched,) = [row for row in rescore.usage if row.provider == _PORT]
    assert (searched.provider_unit, searched.call_count) == ("query", 1), "the re-judge billed its search"


async def test_a_rejudge_of_a_lost_web_criterion_with_no_port_is_refused_by_name_before_any_call() -> None:
    again = _FakeWebJudge()
    host, result = await _stored_web_cell(_FakeWebJudge(script=_LOST_FIRST), again, _FakeWebSearch())

    with pytest.raises(ValidationFailedError, match=f"claim criteria '{_CRITERION}'.*declare a web budget"):
        await rejudge_result(host, result.id, "u")

    assert again.asked == [], "refused before any call"
    stored = off_loop(host.storage.load_eval_result, result.id, "u")
    assert stored is not None and stored.claim_failures == {_CRITERION: "provider_error"}, "never read as a new loss"


async def test_a_regrade_reports_a_lost_web_criterion_and_applied_grades_it_again_on_the_port_it_is_handed() -> None:
    """The re-grade door names the claim criteria a result lost and, applied, grades them again through the re-judge,
    its web step searching live on the port the caller hands in, billed at the run's rates."""
    again = _FakeWebJudge()
    host, result = await _stored_web_cell(_FakeWebJudge(script=_LOST_FIRST), again, _FakeWebSearch())

    reported = await regrade(host, result.id, "u", checks=False)
    assert (reported.claim_criteria, reported.applied, again.asked) == ([_CRITERION], False, [])

    port = _FakeWebSearch()
    applied = await regrade(host, result.id, "u", checks=False, apply=True, web_search=port, external_rates=_RATES)

    assert applied.claim_criteria == [_CRITERION] and applied.claim_cost_usd is not None
    assert port.queries == ["Lantern Almanac first printed"], "the web step searched live through the port"
    stored = off_loop(host.storage.load_eval_result, result.id, "u")
    assert stored is not None and stored.claim_failures == {} and stored.claim_tallies[_CRITERION].by_judge


async def test_a_regrade_of_a_lost_web_criterion_with_no_port_is_refused_by_name_before_anything_is_written() -> None:
    again = _FakeWebJudge()
    host, result = await _stored_web_cell(_FakeWebJudge(script=_LOST_FIRST), again, _FakeWebSearch())
    before, etag = off_loop(host.storage.load_eval_result_with_etag, result.id, "u")

    with pytest.raises(ValidationFailedError, match=f"claim criteria '{_CRITERION}'.*declare a web budget"):
        await regrade(host, result.id, "u", apply=True)

    assert again.asked == [], "refused before any call"
    after, etag_after = off_loop(host.storage.load_eval_result_with_etag, result.id, "u")
    assert (after, etag_after) == (before, etag), "nothing was written, the re-graded checks included"


async def test_the_regrade_action_names_a_lost_claim_criterion_and_refuses_to_grade_it_with_no_model_call() -> None:
    """The action makes no model call: it reports the lost criterion, refuses ``apply`` naming it, and with
    ``judges=false`` stores the re-graded checks alone, asking and searching nothing."""
    again = _FakeWebJudge()
    host, result = await _stored_web_cell(_FakeWebJudge(script=_LOST_FIRST), again, _FakeWebSearch())
    before = off_loop(host.storage.load_eval_result, result.id, "u")
    (tool, *_) = eval_catalogue().mount_all(standard_tools())
    caller = Caller(scope_id="u", identity="agent:regrade")

    async def call(**params: Any) -> Any:
        return await tool.call(
            {"action": "result_regrade", "result_id": result.id, **params}, host=OpsHost.reading(host), caller=caller
        )

    reported, refused, checks_only = await call(), await call(apply=True), await call(apply=True, judges=False)

    assert not reported.is_error and reported.structured is not None
    assert reported.structured["claim_criteria"] == [_CRITERION]
    assert refused.is_error and _CRITERION in refused.text and "asking its judge again spends" in refused.text
    assert not checks_only.is_error and checks_only.structured is not None and checks_only.structured["applied"]
    assert again.asked == []
    after = off_loop(host.storage.load_eval_result, result.id, "u")
    assert after is not None and before is not None and after.claim_failures == before.claim_failures


async def _pending_web_cell() -> tuple[Any, Any, _FakeWebJudge]:
    """A web criterion graded and its grade stored, its row then left pending, as a row written before its trace is."""
    again = _FakeWebJudge()
    host, result = await _stored_web_cell(_FakeWebJudge(), again, _FakeWebSearch())
    assert result.claim_tallies and not result.claim_failures
    pending = result.model_copy(update={"claim_tallies": {}, "claim_failures": {_CRITERION: "trace_pending"}})
    _, etag = off_loop(host.storage.load_eval_result_with_etag, result.id, "u")
    off_loop(partial(host.storage.replace_eval_result, pending, if_match=etag))
    return host, result, again


async def test_a_pending_criterion_is_never_due_a_paid_regrade_and_is_settled_free_with_no_port() -> None:
    host, result, again = await _pending_web_cell()

    reported = await regrade(host, result.id, "u", checks=False)
    assert (reported.claim_criteria, reported.claims_pending) == ([], [_CRITERION]), "pending is no loss to pay for"

    applied = await regrade(host, result.id, "u", checks=False, apply=True)

    assert applied.claim_criteria == [] and again.asked == [], "settled with no call and no port"
    stored = off_loop(host.storage.load_eval_result, result.id, "u")
    assert stored is not None and stored.claim_failures == {}
    assert stored.claim_tallies[_CRITERION] == result.claim_tallies[_CRITERION], "recomputed from the stored grade"


async def test_the_regrade_action_applies_over_a_pending_criterion_without_refusing_it() -> None:
    host, result, again = await _pending_web_cell()
    (tool, *_) = eval_catalogue().mount_all(standard_tools())

    applied = await tool.call(
        {"action": "result_regrade", "result_id": result.id, "apply": True},
        host=OpsHost.reading(host),
        caller=Caller(scope_id="u", identity="agent:regrade"),
    )

    assert not applied.is_error and applied.structured is not None and applied.structured["claim_criteria"] == []
    assert again.asked == []
    stored = off_loop(host.storage.load_eval_result, result.id, "u")
    assert stored is not None and stored.claim_failures == {}


#: The fingerprint an earlier build graded the cells below under: invented, and never today's.
_EARLIER = "e" * 64


def _graded_earlier(host: Any, result: Any) -> tuple[Any, Any]:
    """Store ``result`` and its trace as an earlier build left them: every criterion under an earlier definition."""
    trace = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert trace is not None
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


async def _checked_earlier(again: _FakeWebJudge) -> tuple[Any, Any, Any, _FakeWebSearch, str]:
    """A cell whose one claim the web checked true, stored under an earlier definition, its port then made to fail
    any search; and today's fingerprint."""
    port = _FakeWebSearch()
    host, result = await _stored_web_cell(_FakeWebJudge(), again, port)
    today = result.claim_fingerprints[_CRITERION]
    earlier, earlier_trace = _graded_earlier(host, result)
    (record,) = earlier_trace.claim_grades[_CRITERION].web
    assert record.outcome == "true" and port.queries == ["Lantern Almanac first printed"]
    port.failure = AssertionError("a re-grade under today's definition searched")
    return host, earlier, earlier_trace, port, today


async def test_the_claims_regrade_action_grades_a_web_criterion_again_over_the_stored_windows_searching_nothing() -> (
    None
):
    """Under today's definition the web step reads the windows the cell stored, so the spend action, which no web
    search reaches, grades a criterion with a web budget; nothing is searched, and the price is the stored windows'."""
    again = _FakeWebJudge(usd_per_call=0.01)
    host, earlier, earlier_trace, port, today = await _checked_earlier(again)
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
    assert (report.applied, report.claim_criteria) == (True, [_CRITERION])
    assert again.asked == ["claim_listing", "claim_truth", "claim_web_verdict"], "no search was written"
    assert port.queries == ["Lantern Almanac first printed"], "the first grade's search alone"
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert stored_trace is not None
    grade = stored_trace.claim_grades[_CRITERION]
    (old,) = earlier_trace.claim_grades[_CRITERION].web
    (record,) = grade.web
    assert grade.criterion_fingerprint == today
    assert (record.queries, record.urls, record.windows) == (old.queries, old.urls, old.windows)
    (claim,) = grade.claims
    assert (claim.verdict, claim.web, claim.web_unstored) == ("true_ungrounded", "checked", False)
    criterion = _criterion()
    ceiling = criterion_ceiling(
        criterion,
        _EVIDENCE,
        key=None,
        client=cast(CompletionClient, again),
        stored_web=stored_checks([earlier_trace.claim_grades[_CRITERION]]),
    )
    assert report.claim_ceiling_usd == ceiling, "priced on the stored windows, with no search"
    assert report.claim_cost_usd == pytest.approx(0.006), "three calls, and no search billed"
    assert report.claim_cost_usd is not None and ceiling is not None and report.claim_cost_usd <= ceiling
    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored is not None and stored.claim_fingerprints == {_CRITERION: today}
    assert not [row for row in stored.claim_regrades[0].usage if row.provider == _PORT], "no search in its spend"


async def test_a_regraded_web_cell_and_a_live_web_cell_of_the_same_criterion_share_no_pass_hat_k_cell() -> None:
    """A re-graded cell's web readings rest on the original run's searches and windows, a known input difference from
    a cell that searched live under the same definition: the two never pool by assumption (owner principle)."""
    port = _FakeWebSearch()
    host, live = await _stored_web_cell(_FakeWebJudge(), _FakeWebJudge(), port)
    run = off_loop(host.storage.load_eval_run, live.eval_run_id, "u")
    assert run is not None
    # A sibling run of the same cell, which searched live under today's definition.
    sibling = run.model_copy(update={"id": f"{run.id}-today"})
    searched_live = live.model_copy(update={"id": f"{live.id}-today", "eval_run_id": sibling.id})
    earlier, _ = _graded_earlier(host, live)
    port.failure = AssertionError("a re-grade under today's definition searched")

    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    regraded = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert regraded is not None
    assert regraded.claim_fingerprints == live.claim_fingerprints, "graded under the same definition"
    assert regraded.claim_tallies[_CRITERION].web_stored and not live.claim_tallies[_CRITERION].web_stored

    def cell(of: Any, results: list[Any]) -> Any:
        return pass_hat_k_cell(of, None, cuts=claim_cuts(results), claims=claim_definitions(results))

    assert cell(run, [regraded]) != cell(sibling, [searched_live]), "a re-read of stored windows is another input"
    assert claims_mixed(claim_definitions([regraded, searched_live])) == [_CRITERION], "one run of both is mixed"


async def test_a_cell_lost_beside_cells_regraded_over_stored_searches_does_not_split_the_runs_definition() -> None:
    """A lost cell holds no web readings, so the stored-web mark cannot split it from its siblings: a run re-graded whole
    over stored searches reads one definition even where the re-grade lost a cell no further re-grade takes."""
    port = _FakeWebSearch()
    host, live = await _stored_web_cell(_FakeWebJudge(), _FakeWebJudge(), port)
    earlier, _ = _graded_earlier(host, live)
    port.failure = AssertionError("a re-grade under today's definition searched")
    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")
    regraded = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert regraded is not None and regraded.claim_tallies[_CRITERION].web_stored
    today = regraded.claim_fingerprints[_CRITERION]
    # A sibling cell the same re-grade lost, which no re-grade takes again: today's definition, no tally.
    lost = regraded.model_copy(
        update={
            "id": f"{regraded.id}-lost",
            "claim_tallies": {},
            "claim_failures": {_CRITERION: "unresolved_over_ceiling"},
        }
    )
    searched_live = live.model_copy(update={"id": f"{live.id}-live"})

    assert claim_definitions([regraded, lost]) == {_CRITERION: frozenset({f"{today}+stored-web"})}
    assert claims_mixed(claim_definitions([regraded, lost])) == [], "the run pools under the marked definition"
    assert claims_mixed(claim_definitions([searched_live, lost])) == [], "beside live cells it reads as they do"
    assert claims_mixed(claim_definitions([regraded, searched_live, lost])) == [_CRITERION], "both inputs stay mixed"
    assert claim_definitions([lost]) == {_CRITERION: frozenset({today})}, "alone it reads the definition it records"


async def test_a_web_step_lost_under_todays_definition_is_reported_lost_as_the_web_with_its_own_loss() -> None:
    """The next re-grade takes a criterion again whose web step alone an earlier one lost: the report names the web
    step and what lost it, never the criterion or its ground step, and never calls it redefined."""
    again = _FakeWebJudge(script={"claim_web_verdict": [ConnectionError("the provider is unavailable"), _verdict()]})
    host, earlier, _, _, today = await _checked_earlier(again)
    await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")
    lost = off_loop(host.storage.load_eval_result, earlier.id, "u")
    lost_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    assert lost is not None and lost_trace is not None
    assert lost.claim_failures == {} and lost.claim_tallies[_CRITERION].web_loss == "provider_error"
    (claim,) = lost_trace.claim_grades[_CRITERION].claims
    assert (claim.web, claim.web_cut) == ("lost", False), "a step that failed is no cut"

    report = await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    assert report.claims_redefined == []
    assert [(line.criterion, line.fingerprint, line.lost, line.loss) for line in report.claims_lost] == [
        (_CRITERION, today, "web", "provider_error")
    ]
    graded = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert graded is not None and graded.claim_tallies[_CRITERION].web_loss is None, "graded again by the same route"


async def test_a_claim_todays_grade_nominates_with_no_stored_check_reads_unchecked_and_is_counted_as_skipped() -> None:
    both = json.dumps(
        {
            "claims": [
                {"claim": 0, "citations": [], "suspect": True},
                {"claim": 1, "citations": [], "suspect": True},
            ]
        }
    )
    again = _FakeWebJudge(
        script={"claim_listing": [_listing(_listed(0, _FIRST), _listed(1, _SECOND))], "claim_truth": [both]}
    )
    host, earlier, _, port, _ = await _checked_earlier(again)

    report = await regrade(host, earlier.id, "u", checks=False, apply=True, claims_definition="current")

    assert report.claim_criteria == [_CRITERION]
    assert again.asked.count("claim_web_verdict") == 1 and "claim_web_queries" not in again.asked
    assert port.queries == ["Lantern Almanac first printed"], "nothing searched for the new claim"
    stored_trace = off_loop(host.storage.load_eval_trace, earlier.id, "u")
    stored = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert stored_trace is not None and stored is not None
    first, second = stored_trace.claim_grades[_CRITERION].claims
    assert (first.web, first.web_unstored, first.verdict) == ("checked", False, "true_ungrounded")
    assert (second.web, second.web_unstored, second.verdict) == ("skipped_cap", True, "unverifiable")
    assert second.model_dump(mode="json")["web_unstored"] is True, "the reason is stored on the claim"
    (counts,) = stored.claim_tallies[_CRITERION].by_judge
    assert (counts.web_checked, counts.web_skipped, counts.unverifiable) == (1, 1, 1)
    assert counts.web_unstored == 1, "the tally counts the skip as unstored, apart from the budget's"
    assert claim_readings(_CRITERION, stored.claim_tallies[_CRITERION])[f"{_CRITERION}_web_skipped"] == 1


@pytest.mark.parametrize("apply", [False, True])
async def test_stored_web_checks_of_other_claim_evidence_refuse_the_criterion_by_name_before_any_spend(
    apply: bool,
) -> None:
    again = _FakeWebJudge(usd_per_call=0.01)
    host, earlier, earlier_trace, _, _ = await _checked_earlier(again)
    grade = earlier_trace.claim_grades[_CRITERION]
    elsewhere = earlier_trace.model_copy(
        update={"claim_grades": {_CRITERION: grade.model_copy(update={"claim_evidence_digest": "f" * 64})}}
    )
    off_loop(host.storage.save_eval_result, earlier, elsewhere)
    before = off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u")

    with pytest.raises(ValidationFailedError, match=repr(_CRITERION)) as refused:
        await regrade(host, earlier.id, "u", checks=False, apply=apply, claims_definition="current")

    assert "other claim evidence" in refused.value.message
    assert again.asked == [], "refused before any call"
    assert off_loop(host.storage.load_eval_result_with_etag, earlier.id, "u") == before
    assert off_loop(host.storage.load_eval_trace, earlier.id, "u") == elsewhere


async def test_a_web_search_handed_to_a_regrade_under_todays_definition_is_refused_before_anything_is_read() -> None:
    again = _FakeWebJudge()
    host, earlier, _, port, _ = await _checked_earlier(again)

    with pytest.raises(ValidationFailedError, match="searches nothing"):
        await regrade(host, earlier.id, "u", apply=True, claims_definition="current", web_search=port)
    with pytest.raises(ValidationFailedError, match="searches nothing"):
        await rejudge_result(host, earlier.id, "u", claims_definition="current", web_search=port)

    assert again.asked == [] and off_loop(host.storage.load_eval_result, earlier.id, "u") == earlier


async def test_a_take_up_grades_the_cells_it_runs_on_the_runs_own_web_search() -> None:
    host, earlier = await _stored_web_cell(_FakeWebJudge(), _FakeWebJudge(), _FakeWebSearch())
    template = off_loop(host.storage.load_template, _template().id, "u") or _template()
    second = EvalTestCase(template_id=template.id, scope_id="u")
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
    (first_case,) = [c for c in off_loop(host.storage.query_test_cases, "u") if c.id == earlier.test_case_id]
    row = off_loop(host.storage.load_eval_result, earlier.id, "u")
    assert row is not None
    port = _FakeWebSearch()
    kind = _FakeWebKind()

    await execute_run(
        host,
        run=taken_up,
        template=template,
        test_cases=[first_case, second],
        judge_service=_service(_FakeWebJudge()),
        options=RunnerOptions(
            candidate_kinds={_KIND: lambda _cell: cast(CandidateKind, kind)}, web_search=port, external_rates=_RATES
        ),
        stored=StoredCells(done=(StoredCell.from_result(row),)),
    )

    assert port.queries == ["Lantern Almanac first printed"], "only the cell the take-up ran searched, on its port"
    rows = off_loop(host.storage.query_eval_results_by_run, taken_up.id, "u")
    (ran,) = [r for r in rows if r.test_case_id == second.id]
    assert ran.claim_failures == {} and ran.claim_tallies[_CRITERION].by_judge[0].web_checked == 1


async def test_a_rejudge_bills_an_unreported_search_in_the_runs_order_its_declared_rate_before_the_ceiling() -> None:
    host, result = await _stored_web_cell(_FakeWebJudge(script=_LOST_FIRST), _FakeWebJudge(), _FakeWebSearch())

    rejudged = await rejudge_result(
        host, result.id, "u", web_search=_FakeWebSearch(usd_per_query=0.5), external_rates=_RATES
    )

    (searched,) = [row for row in rejudged.claim_rescores[0].usage if row.provider == _PORT]
    assert (searched.cost_usd, searched.price_source) == (0.01, f"{_PORT}:configured_rate")


async def test_a_rejudge_bills_an_answer_its_port_served_without_searching_as_a_call_of_no_query_unit() -> None:
    host, result = await _stored_web_cell(_FakeWebJudge(script=_LOST_FIRST), _FakeWebJudge(), _FakeWebSearch())
    port = _FakeWebSearch(usd_per_query=0.5, cached=frozenset({"Lantern Almanac first printed"}))

    rejudged = await rejudge_result(host, result.id, "u", web_search=port, external_rates=_RATES)

    assert port.queries == ["Lantern Almanac first printed"], "the control: the rejudge asked the port"
    (served,) = [row for row in rejudged.claim_rescores[0].usage if row.provider == _PORT]
    assert (served.provider_units, served.call_count) == (0, 1)
    assert (served.cost_usd, served.price_source) == (0.0, f"{_PORT}:not_searched"), "no rate prices no search"


# =============================================================================
# A witnessed cell's web step, recorded through record_witnessed_cell
# =============================================================================


async def _witnessed_cell(
    judge: _FakeWebJudge,
    port: Any,
    *,
    template: EvalTemplate | None = None,
    evidence: ClaimEvidence = _EVIDENCE,
    judging: WitnessedJudging | None = None,
) -> tuple[Any, Any]:
    """One witnessed cell of the almanac answer recorded on a judged witnessed run, its claims checked on ``port``."""
    host = toyhost_host(clients=lambda role, model, *, temperature=None: cast(BoundCompletionClient, judge))
    template = template or _template()
    off_loop(host.storage.save_template, template)
    case = EvalTestCase(id="visit-1", scope_id="u", template_id=None)
    off_loop(host.storage.save_test_case, case)
    run = stamp_witnessed_judge(
        host,
        make_eval_run(
            id="run-witnessed",
            scope_id="u",
            template_id=None,
            candidate_kind=_KIND,
            test_case_ids=[case.id],
            apparatus_provenance="witnessed",
        ),
        template,
        judge_model=_JUDGE,
        judged_artifact=JudgedArtifact.UNJUDGED,
        configured_max_cost_usd=5.0,
        enforcement_enabled=True,
    )
    return await record_witnessed_cell(
        host,
        run,
        case,
        CandidateOutput(output=[{"answer": _FIRST}], claim_evidence=evidence),
        k_iteration=1,
        result_id="witnessed-1",
        scored_at="2026-11-22T12:00:00+00:00",
        judged_artifact=JudgedArtifact.UNJUDGED,
        judging=judging or WitnessedJudging(run.id),
        web_search=port,
        external_rates=_RATES,
    )


async def test_a_witnessed_cell_replays_its_searches_from_a_recording_and_its_grade_says_so(tmp_path: Path) -> None:
    recording = tmp_path / "search.jsonl"
    live = _FakeWebSearch()
    await _witnessed_cell(_FakeWebJudge(), RecordedWebSearch.record(live, recording))

    result, trace = await _witnessed_cell(_FakeWebJudge(), RecordedWebSearch.replay(recording))

    assert len(live.queries) == 1, "the replay searched nothing"
    grade = trace.claim_grades[_CRITERION]
    assert grade.web_replayed and result.claim_tallies[_CRITERION].by_judge[0].true_ungrounded == 1
    (row,) = [row for row in result.usage if row.provider == _PORT]
    assert (row.role, row.cost_usd) == ("judge", 0.0), "a replay spends nothing, whatever rate the run declares"


async def test_a_witnessed_cells_web_step_keeps_the_cells_budget_and_loses_only_the_webs_decisions() -> None:
    listing = _listing(_listed(0, _FIRST), _listed(1, _SECOND))
    script = {"claim_listing": [listing], "claim_truth": [_truth(0), _truth(1)]}
    one_check = _template(_criterion(web=_WEB.model_copy(update={"max_checked_per_cell": 1})))

    budgeted, _ = await _witnessed_cell(_FakeWebJudge(script=script), _FakeWebSearch(), template=one_check)
    failed, trace = await _witnessed_cell(
        _FakeWebJudge(script={**_MIXED}),
        _FakeWebSearch(failure=ConnectionError("the search is unavailable")),
        evidence=ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(_BINDING,)),
    )

    (counts,) = budgeted.claim_tallies[_CRITERION].by_judge
    assert (counts.web_checked, counts.web_skipped, counts.unverifiable) == (1, 1, 1), "past its budget: skipped"
    assert failed.claim_failures == {} and failed.claim_tallies[_CRITERION].web_loss == "port_error"
    doubted, supported = trace.claim_grades[_CRITERION].claims
    assert (doubted.web, doubted.verdict) == ("lost", "unverifiable")
    assert (supported.verdict, supported.graded_against) == ("supported", "case"), "case evidence's verdict stands"


async def test_a_witnessed_web_calls_defect_counts_its_searches_against_the_runs_ceiling() -> None:
    judging = WitnessedJudging("run-witnessed")

    with pytest.raises(CompletionProtocolDefect):
        await _witnessed_cell(
            _FakeWebJudge(script={"claim_web_verdict": ["defective"]}), _FakeWebSearch(), judging=judging
        )

    # The listing, the truth call, the searches' writing and the defective reading at $0.002 each, and one search at
    # the declared $0.01.
    assert judging.spent([]) == [pytest.approx(4 * 0.002 + 0.01)]


# =============================================================================
# Budgets: what the hold admits, and what the trace holds
# =============================================================================


@pytest.mark.parametrize(
    ("judge", "cap_usd"),
    [
        pytest.param(
            _FakeWebJudge(usd_per_call=0.002, reply_usd={"claim_web_queries": 5.0}), 1000.0, id="criterions-hold"
        ),
        pytest.param(_FakeWebJudge(), 0.005, id="runs-cap"),
    ],
)
async def test_a_search_refused_at_admission_is_never_sent_and_its_claim_reads_skipped(
    judge: _FakeWebJudge, cap_usd: float
) -> None:
    # criterions-hold: the reply writing the searches cost far more than its ceiling, so the hold has no room for even a
    # free search. runs-cap: the judge's calls are unpriced, each sent only within the run's $0.005 cap; the listing,
    # the truth call and the searches' writing go out at $0.002 each, and the search would be sent past it.
    port = _FakeWebSearch(usd_per_query=0.0)

    judge, (result,) = await _run(port, rates=None, cap_usd=cap_usd, judge=judge)

    assert "claim_web_queries" in judge.asked and port.queries == [], "the search was refused before it was sent"
    assert "claim_web_verdict" not in judge.asked and result.claim_failures == {}
    (counts,) = result.claim_tallies[_CRITERION].by_judge
    assert (counts.web_skipped, counts.unverifiable, counts.asserted_contradicted) == (1, 1, 0)
    assert not [row for row in result.usage if row.provider == _PORT], "a search never sent is never billed"


async def test_a_search_reporting_more_than_its_price_overshoots_the_hold_by_that_one_search_alone() -> None:
    queries = json.dumps({"queries": ["Lantern Almanac first printed", "Lantern Almanac 1921"]})
    judge = _FakeWebJudge(script={"claim_web_queries": [queries]}, usd_per_call=0.002)
    port = _FakeWebSearch(reported_usd=5.0)

    judge, (result,) = await _run(port, rates=None, cap_usd=1000.0, judge=judge)

    assert port.queries == ["Lantern Almanac first printed"], "the search after it is refused at admission"
    # The criterion was held at its ceiling, each search priced at the port's own $0.01 ceiling.
    hold = criterion_ceiling(
        _criterion(),
        _EVIDENCE,
        key=None,
        client=cast(CompletionClient, _FakeWebJudge(usd_per_call=0.002)),
        query_usd=0.01,
    )
    assert hold is not None
    billed = sum(row.cost_usd or 0.0 for row in result.usage if row.role == "judge")
    assert hold < billed <= hold + (5.0 - 0.01), "past the hold by at most the one search's excess over its price"
    (counts,) = result.claim_tallies[_CRITERION].by_judge
    assert result.claim_failures == {} and counts.web_skipped == 1


#: A web budget whose one check reads up to 200,000 characters of one page.
_WIDE = WebBudget(
    max_queries_per_claim=1, max_checked_per_cell=1, results_per_query=1, page_chars=200_000, window_chars=200_000
)

#: A page that states the first claim, then runs on past the wide budget's window.
_LONG_PAGE = WebPage(url=_PAGE.url, title="", text=_PAGE.text + " " + "The reading room opens at nine. " * 7000)


@pytest.mark.parametrize(
    ("character", "asked", "checked"),
    [
        # Four bytes a character, the width a page's text is priced at before any page is fetched.
        pytest.param("\N{GRINNING FACE}", 2, 1, id="four-bytes-fits"),
        # Three bytes as written, and 33 once a tokenizer normalises it.
        pytest.param("\N{ARABIC LIGATURE SALLALLAHOU ALAYHE WASALLAM}", 1, 0, id="wider-stops-at-the-hold"),
    ],
)
async def test_a_page_wider_than_four_bytes_a_character_stops_the_web_step_at_its_hold_as_a_budget_does(
    character: str, asked: int, checked: int
) -> None:
    # The page's first reading will not parse, so it is asked again: within the hold at the width it was priced at, and
    # past it where the text is wider.
    judge = _FakeWebJudge(script={**_MIXED, "claim_web_verdict": ["not json", _verdict()]}, usd_per_token=1e-6)
    budget = _WIDE.model_copy(update={"page_chars": 31_000, "window_chars": 31_000})
    criterion = _criterion(web=budget, repairs=RepairBudget(rounds=1, max_items_per_cell=1))
    page = WebPage(url=_PAGE.url, title=_PAGE.title, text=_PAGE.text + " " + character * 30_000)
    evidence = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(_BINDING,))

    judge, (result,) = await _run(
        _FakeWebSearch(pages=(page,), usd_per_query=0.0),
        rates=None,
        cap_usd=1000.0,
        judge=judge,
        template=_template(criterion),
        evidence=evidence,
    )

    assert judge.asked.count("claim_web_verdict") == asked, "a call the hold has no room for is never sent"
    tally = result.claim_tallies[_CRITERION]
    assert result.claim_failures == {} and tally.web_loss is None, "a budget's stop, no loss"
    (counts,) = tally.by_judge
    assert (counts.web_checked, counts.web_skipped) == (checked, 1 - checked)
    assert (counts.claims, counts.unverifiable, counts.true_ungrounded) == (2, 1 - checked, checked), (
        "the verdict case evidence gave the other claim stands"
    )
    held = criterion_ceiling(
        criterion, evidence, key=None, client=cast(CompletionClient, _FakeWebJudge(usd_per_token=1e-6)), query_usd=0.0
    )
    billed = sum(row.cost_usd or 0.0 for row in result.usage if row.role == "judge")
    assert held is not None and billed <= held, "nothing is spent past the hold"


def _filled(chars: int) -> ClaimEvidence:
    """The mixed cell's evidence with a segment of about ``chars`` characters that states nothing."""
    filler = Segment(text="Shelf mark. " * (chars // 12), unit=3)
    return ClaimEvidence(segmentation="sentences-v1", segments=(*_SEGMENTS, filler), documents=(_BINDING,))


async def test_web_windows_that_would_outgrow_the_trace_are_the_web_steps_loss_alone_and_truth_stands() -> None:
    # The evidence leaves the trace about 100,000 bytes, and the one check reads a 200,000-character window.
    evidence = _filled(CLAIM_TRACE_BYTES - 100_000)
    template = _template(_criterion(web=_WIDE))

    kept, kept_trace = await _cell(
        _FakeWebJudge(script=_MIXED), _FakeWebSearch(pages=(_LONG_PAGE,)), template=template, evidence=_filled(12)
    )
    result, trace = await _cell(
        _FakeWebJudge(script=_MIXED), _FakeWebSearch(pages=(_LONG_PAGE,)), template=template, evidence=evidence
    )

    assert len(kept_trace.claim_grades[_CRITERION].web) == 1 and kept.claim_tallies[_CRITERION].web_loss is None
    assert result.claim_failures == {}, "windows past the trace's cap are never the criterion's loss"
    grade = trace.claim_grades[_CRITERION]
    assert grade.web == () and grade.web_loss == result.claim_tallies[_CRITERION].web_loss == "evidence_over_cap"
    doubted, supported = grade.claims
    assert (doubted.web, doubted.verdict, doubted.graded_against) == ("lost", "unverifiable", None)
    assert (supported.verdict, supported.graded_against) == ("supported", "case"), "case evidence's verdict stands"
    assert claim_payload_bytes(evidence, trace.claim_grades) <= CLAIM_TRACE_BYTES


#: A page the candidate read, its text as long as a map's cap allows pieces, and its host's map of it, a literal per
#: character: the heaviest map a host may send for it, about 600 KB, and no part of what any step shows.
_READ_TEXT = "Shelf. " * (TEXT_MAP_PIECES // 7)
_READ = EvidenceDocument(id="read-page", provenance="run", title="A page it read", text=_READ_TEXT)
_READ_MAPPED = _READ.model_copy(
    update={
        "source": TextMap(
            document="doc_" + "e" * 64,
            pieces=tuple(
                TextMapPiece(at=(place, place + 1), literal=_READ_TEXT[place]) for place in range(len(_READ_TEXT))
            ),
        )
    }
)


def _near_the_cap(document: EvidenceDocument) -> ClaimEvidence:
    """``_filled``'s evidence beside ``document``: about 100,000 bytes short of the trace's cap without its map."""
    filler = Segment(text="Shelf mark. " * ((CLAIM_TRACE_BYTES - 100_000 - len(_READ_TEXT)) // 12), unit=3)
    return ClaimEvidence(segmentation="sentences-v1", segments=(*_SEGMENTS, filler), documents=(_BINDING, document))


async def test_a_map_yields_at_the_trace_cap_so_a_near_cap_cell_grades_as_it_does_without_one() -> None:
    """Without its map the evidence fits the trace; with it, the evidence alone would not. The cell is graded as the
    same cell with no map (the evidence-alone check and the web checks kept both read without maps), and the trace
    stores it with its maps dropped, the drop recorded on the evidence and the tally and read by nothing else."""
    template = _template(_criterion(web=_WIDE))
    plain, mapped = _near_the_cap(_READ), _near_the_cap(_READ_MAPPED)
    assert claim_payload_bytes(mapped, {}, maps=True) > CLAIM_TRACE_BYTES >= claim_payload_bytes(mapped, {})

    kept, kept_trace = await _cell(
        _FakeWebJudge(script=_MIXED), _FakeWebSearch(pages=(_LONG_PAGE,)), template=template, evidence=plain
    )
    result, trace = await _cell(
        _FakeWebJudge(script=_MIXED), _FakeWebSearch(pages=(_LONG_PAGE,)), template=template, evidence=mapped
    )

    assert trace.claim_grades == kept_trace.claim_grades, "graded as the cell with no map, web checks and all"
    assert trace.claim_grades[_CRITERION].web_loss == "evidence_over_cap", "the web checks kept were cut alike"
    assert result.claim_failures == kept.claim_failures == {}
    assert result.claim_fingerprints == kept.claim_fingerprints and result.claim_cut == kept.claim_cut
    assert result.claim_tallies == {
        name: tally.model_copy(update={"maps_dropped": True}) for name, tally in kept.claim_tallies.items()
    }
    assert trace.claim_evidence == plain.model_copy(update={"maps_dropped": True}), "every map dropped, and said so"
    assert kept_trace.claim_evidence == plain and not kept.claim_tallies[_CRITERION].maps_dropped


async def test_a_map_that_fits_beside_the_grades_is_stored_as_sent() -> None:
    evidence = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(_BINDING, _READ_MAPPED))

    result, trace = await _cell(_FakeWebJudge(script=_MIXED), _FakeWebSearch(pages=(_PAGE,)), evidence=evidence)

    assert trace.claim_evidence == evidence
    assert not trace.claim_evidence.maps_dropped and not result.claim_tallies[_CRITERION].maps_dropped


@pytest.mark.parametrize("cap_at", ["its-map-free-payload", "its-decided-payload"])
async def test_a_cell_at_exactly_the_trace_cap_grades_as_without_its_map_and_is_stored_with_it_dropped(
    monkeypatch: pytest.MonkeyPatch, cap_at: str
) -> None:
    """Every decision reserves the bytes of a drop's record, so a cell whose maps are dropped is stored within the
    cap it was decided at and graded as the same cell with no map. Run at the cap equal to the cell's payload without
    that record, and at the cap equal to the payload a decision measures, record and all."""
    plain = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(_BINDING, _READ))
    mapped = plain.model_copy(update={"documents": (_BINDING, _READ_MAPPED)})
    _, reference = await _cell(_FakeWebJudge(script=_MIXED), _FakeWebSearch(pages=(_PAGE,)), evidence=plain)
    decided = claim_payload_bytes(plain, reference.claim_grades)
    cap = decided if cap_at == "its-decided-payload" else decided - len(',"maps_dropped":true')
    for module in (models_module, grading_module, runner_module):
        monkeypatch.setattr(module, "CLAIM_TRACE_BYTES", cap)

    kept, kept_trace = await _cell(_FakeWebJudge(script=_MIXED), _FakeWebSearch(pages=(_PAGE,)), evidence=plain)
    result, trace = await _cell(_FakeWebJudge(script=_MIXED), _FakeWebSearch(pages=(_PAGE,)), evidence=mapped)

    assert trace.claim_grades == kept_trace.claim_grades, "graded as the cell with no map"
    assert result.claim_failures == kept.claim_failures == {}
    assert result.claim_tallies == {
        name: tally.model_copy(update={"maps_dropped": True}) for name, tally in kept.claim_tallies.items()
    }
    assert trace.claim_evidence == plain.model_copy(update={"maps_dropped": True})
    assert trace.stored_claims_bytes() <= cap
    if cap_at == "its-decided-payload":
        assert trace.claim_grades == reference.claim_grades, "nothing trimmed: the decided payload fits exactly"
    else:
        assert trace.claim_grades[_CRITERION].web_loss == "evidence_over_cap", "the reserved bytes trim it alike"


# =============================================================================
# A re-judge finishes a lost web step, and only that step
# =============================================================================


@dataclass
class _FailingSearch(
    _FakeWebSearch
):  # parity-exempt: a scripted search that fails the queries it names, for one family
    failing: frozenset[str] = frozenset()

    async def search(self, query: str) -> WebSearchResult:
        if query in self.failing:
            self.queries.append(query)
            raise ConnectionError("the search is unavailable")
        return await super().search(query)


def _queries(query: str) -> str:
    return json.dumps({"queries": [query]})


#: Three doubted claims, each nominated for the web.
_THREE = {
    "claim_listing": [_listing(_listed(0, _FIRST), _listed(1, _SECOND), _listed(2, _FIRST))],
    "claim_truth": [_truth(0), _truth(1), _truth(2)],
}


async def test_a_rejudge_finishes_a_lost_web_step_alone_and_never_searches_a_check_already_made() -> None:
    # The first grade checked claim 0, then the port failed claim 1's search: claims 1 and 2 read lost.
    first = _FakeWebJudge(
        script={
            **_THREE,
            "claim_truth": [_truths(0, 1, 2)],
            "claim_web_queries": [_queries("first"), _queries("second")],
        }
    )
    again = _FakeWebJudge(script={"claim_web_queries": [_queries("second")]})
    host, result = await _stored_web_cell(
        first, again, _FailingSearch(failing=frozenset({"second"})), evidence=_UNITLESS
    )
    assert result.claim_failures == {} and result.claim_tallies[_CRITERION].web_loss == "port_error"
    stored = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored is not None
    before = stored.claim_grades[_CRITERION]
    port = _FakeWebSearch()

    rejudged = await rejudge_result(host, result.id, "u", web_search=port)

    assert again.asked == ["claim_web_queries", "claim_web_verdict"], "the extraction and truth step are never asked"
    assert port.queries == ["second"], "the check already made is never searched again"
    finished = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert finished is not None
    grade = finished.claim_grades[_CRITERION]
    assert grade.calls[: len(before.calls)] == before.calls and grade.web[0] == before.web[0]
    assert grade.claims[0] == before.claims[0], "the claim checked before stands as stored"
    assert [claim.truth_citations for claim in grade.claims] == [claim.truth_citations for claim in before.claims]
    checked, skipped = grade.claims[1], grade.claims[2]
    assert (checked.web, checked.verdict, checked.decided_by) == ("checked", "true_ungrounded", len(before.calls) + 1)
    assert (skipped.web, skipped.verdict) == ("skipped_cap", "unverifiable"), "the cell's budget counts claim 0's check"
    assert grade.web_loss is None and rejudged.claim_failures == {}
    (counts,) = rejudged.claim_tallies[_CRITERION].by_judge
    assert (counts.web_checked, counts.web_skipped, counts.true_ungrounded) == (2, 1, 2)
    (rescore,) = rejudged.claim_rescores
    assert (rescore.criteria, rescore.web_steps, rescore.prior, rescore.lost) == (
        [_CRITERION],
        [_CRITERION],
        {_CRITERION: "port_error"},
        {},
    )
    (searched,) = [row for row in rescore.usage if row.provider == _PORT]
    assert searched.call_count == 1, "the re-judge billed its search"


async def test_a_web_step_finished_again_keeps_the_repairs_it_spent_and_loses_only_the_web_again() -> None:
    # The cell's one web repair went on claim 0's first answer; claim 1's search then failed.
    unquoted = _verdict(ids=["W9.1"])
    listing = _listing(_listed(0, _FIRST), _listed(1, _SECOND))
    first = _FakeWebJudge(
        script={
            "claim_listing": [listing],
            "claim_truth": [_truths(0, 1)],
            "claim_web_queries": [_queries("first"), _queries("second")],
            "claim_web_verdict": [unquoted],
        }
    )
    again = _FakeWebJudge(script={"claim_web_queries": [_queries("second")], "claim_web_verdict": [unquoted]})
    template = _template(_criterion(repairs=RepairBudget(rounds=2, max_items_per_cell=1)))
    host, result = await _stored_web_cell(
        first, again, _FailingSearch(failing=frozenset({"second"})), template=template, evidence=_UNITLESS
    )
    assert "claim_web_repair" in first.asked, "the control: the first grade spent the step's one repair"

    rejudged = await rejudge_result(host, result.id, "u", web_search=_FakeWebSearch())

    assert "claim_web_repair" not in again.asked, "no repair is left for the step it finishes"
    assert rejudged.claim_failures == {} and rejudged.claim_tallies[_CRITERION].web_loss == "repair_budget_spent"
    finished = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert finished is not None
    grade = finished.claim_grades[_CRITERION]
    assert (grade.claims[0].web, grade.claims[0].verdict) == ("checked", "true_ungrounded"), "truth stands"
    assert (grade.claims[1].web, grade.claims[1].verdict) == ("lost", "unverifiable")
    (rescore,) = rejudged.claim_rescores
    assert (rescore.prior, rescore.lost) == ({_CRITERION: "port_error"}, {_CRITERION: "repair_budget_spent"})


async def test_a_rejudge_of_a_lost_web_step_with_no_port_is_refused_by_name_before_any_call() -> None:
    again = _FakeWebJudge()
    host, result = await _stored_web_cell(
        _FakeWebJudge(), again, _FakeWebSearch(failure=ConnectionError("the search is unavailable"))
    )

    with pytest.raises(ValidationFailedError, match=f"claim criteria '{_CRITERION}'.*declare a web budget"):
        await rejudge_result(host, result.id, "u")

    assert again.asked == []
    stored = off_loop(host.storage.load_eval_result, result.id, "u")
    assert (
        stored is not None and stored.claim_tallies[_CRITERION].web_loss == "port_error" and not stored.claim_rescores
    )


@pytest.mark.parametrize("lost", ["criterion", "web-step"])
async def test_a_loss_to_the_traces_cap_is_never_graded_again_and_a_rejudge_refuses_it_by_name(lost: str) -> None:
    # The evidence a re-judge reads is the evidence the cell graded, so the grade would outgrow the trace again.
    again = _FakeWebJudge()
    failing = _FakeWebSearch(failure=ConnectionError("the search is unavailable"))
    first = _FakeWebJudge(script=_LOST_FIRST if lost == "criterion" else {})
    host, result = await _stored_web_cell(first, again, failing)
    trace = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert trace is not None
    if lost == "criterion":
        result = result.model_copy(update={"claim_failures": {_CRITERION: "evidence_over_cap"}})
    else:
        tally = result.claim_tallies[_CRITERION].model_copy(update={"web_loss": "evidence_over_cap"})
        grade = trace.claim_grades[_CRITERION].model_copy(update={"web_loss": "evidence_over_cap"})
        result = result.model_copy(update={"claim_tallies": {_CRITERION: tally}})
        trace = trace.model_copy(update={"claim_grades": {_CRITERION: grade}})
    off_loop(host.storage.save_eval_result, result, trace)
    port = _FakeWebSearch()

    with pytest.raises(ValidationFailedError, match=f"'{_CRITERION}' to the trace's cap \\(evidence_over_cap\\)"):
        await rejudge_result(host, result.id, "u", web_search=port)

    assert again.asked == [] and port.queries == [], "refused before any call or search"


async def test_a_rejudge_grades_the_other_lost_criterion_and_names_the_one_lost_to_the_traces_cap_as_skipped() -> None:
    # Two criteria, both lost on the first grade; the cell's store then says the second outgrew the trace.
    other = "almanac.dates"
    template = _template(_criterion())
    template = template.model_copy(update={"claim_criteria": [_criterion(), _criterion(name=other, web=None)]})
    again = _FakeWebJudge()
    host, result = await _stored_web_cell(_FakeWebJudge(script=_LOST_FIRST), again, _FakeWebSearch(), template=template)
    assert result.claim_failures == {_CRITERION: "provider_error", other: "provider_error"}
    trace = off_loop(host.storage.load_eval_trace, result.id, "u")
    over = result.model_copy(update={"claim_failures": {_CRITERION: "provider_error", other: "evidence_over_cap"}})
    off_loop(host.storage.save_eval_result, over, trace)

    rejudged = await rejudge_result(host, result.id, "u", web_search=_FakeWebSearch())

    assert again.asked.count("claim_listing") == 1, "only the criterion not lost to the cap is graded again"
    assert rejudged.claim_failures == {other: "evidence_over_cap"}, "the one lost to the cap is left as stored"
    assert set(rejudged.claim_tallies) == {_CRITERION}
    (rescore,) = rejudged.claim_rescores
    assert (rescore.criteria, rescore.skipped) == ([_CRITERION], {other: "evidence_over_cap"})


# =============================================================================
# A web check cites by ids, and its record keeps a quote a build reading no ids reads
# =============================================================================

#: One window wide enough for a sentence past the quote cap.
_ONE_WINDOW = WebBudget(
    max_queries_per_claim=1, max_checked_per_cell=1, results_per_query=1, page_chars=2000, window_chars=1000
)

#: A sentence of more than 300 characters, its subject at its start and its value near its end.
_LONG_SENTENCE = (
    "The Lantern Almanac, "
    + "which the reading room keeps in a glass case beside the stairs, " * 6
    + "was first printed in 1921 by Harrow Press."
)


async def test_a_web_record_over_a_long_sentence_quotes_its_first_characters_for_a_build_reading_no_ids() -> None:
    """The record stores the whole sentence its id names, and, for a build that reads no ids, its first 300
    characters as the quote, the value span the whole of it: code places no word in the text."""
    assert len(_LONG_SENTENCE) > 300
    page = WebPage(url=_PAGE.url, title="The Lantern Almanac", text=_LONG_SENTENCE)
    template = _template(_criterion(web=_ONE_WINDOW))

    _, trace = await _cell(_FakeWebJudge(), _FakeWebSearch(pages=(page,)), template=template)

    (record,) = trace.claim_grades[_CRITERION].web
    assert (record.ids, record.text) == (("W1.1",), _LONG_SENTENCE)
    assert record.quote == _LONG_SENTENCE[:300]
    assert record.value_span is not None and (record.value_span.start, record.value_span.end) == (0, 300)
    assert record.subject_span is None
    assert (record.subject_words, record.value_words) == ("The Lantern Almanac", "1921")


async def test_a_web_check_citing_a_reference_with_the_sentence_it_points_back_to_stores_both() -> None:
    """ "It was first printed in 1921." cited with the sentence naming what "It" is: both ids stand, each with its
    span in the window's text, and the grader's words are stored as it gave them, never checked."""
    text = "Caf\u00e9 \U0001f3b8 notes. The Lantern Almanac is a pamphlet. It was first printed in 1921."
    page = WebPage(url=_PAGE.url, title="The Lantern Almanac", text=text)
    verdict = _verdict(ids=["W1.3", "W1.2"], subject="the pamphlet", value="that first printing")

    _, trace = await _cell(_FakeWebJudge(script={"claim_web_verdict": [verdict]}), _FakeWebSearch(pages=(page,)))

    (record,) = trace.claim_grades[_CRITERION].web
    assert record.ids == ("W1.2", "W1.3")
    assert record.text == "The Lantern Almanac is a pamphlet.\nIt was first printed in 1921."
    (window,) = record.windows
    assert [window.text[span.start : span.end] for span in record.spans if span is not None] == [
        "The Lantern Almanac is a pamphlet.",
        "It was first printed in 1921.",
    ]
    assert (record.subject_words, record.value_words) == ("the pamphlet", "that first printing")


async def test_a_web_id_written_in_its_brackets_as_the_window_shows_it_is_that_id_with_no_repair() -> None:
    """Each window's sentences are shown under their ids in square brackets; a verdict copying that form names the
    id."""
    text = "The Lantern Almanac is a pamphlet. It was first printed in 1921."
    page = WebPage(url=_PAGE.url, title="The Lantern Almanac", text=text)
    judge = _FakeWebJudge(script={"claim_web_verdict": [_verdict(ids=["[W1.2]", " [W1.1] "])]})

    _, trace = await _cell(judge, _FakeWebSearch(pages=(page,)))

    assert "claim_web_repair" not in judge.asked
    (record,) = trace.claim_grades[_CRITERION].web
    assert record.ids == ("W1.1", "W1.2")


#: A decisive record by ids, every field a check stores.
_BY_IDS: dict[str, Any] = {
    **_RECORD.model_dump(),
    "ids": ("W1.1",),
    "spans": ({"start": 0, "end": 29},),
    "text": "It was first printed in 1931.",
    "value_words": "1931",
    "subject_words": "It",
}


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        pytest.param({"text": None}, "ids store the text they hold", id="ids-without-text"),
        pytest.param({"quote": "printed in 1932"}, "its quote is a stretch of the text", id="quote-outside-the-text"),
        pytest.param({"spans": ()}, "one beside each", id="ids-without-spans"),
        pytest.param({"ids": ("W1.1", "W1.1"), "spans": ({"start": 0, "end": 29},) * 2}, "more than once", id="twice"),
        pytest.param(
            {"outcome": "inconclusive", "deciding_url": None, "quote": None, "value_span": None},
            "names no deciding page or quote",
            id="inconclusive-with-ids",
        ),
    ],
)
def test_a_web_record_by_ids_holds_together(fields: dict[str, Any], refusal: str) -> None:
    assert WebCheckRecord.model_validate(_BY_IDS).ids == ("W1.1",)
    assert WebCheckRecord.model_validate({**_BY_IDS, "value_words": None, "subject_words": None}).value_words is None
    with pytest.raises(ValidationError, match=refusal):
        WebCheckRecord.model_validate({**_BY_IDS, **fields})


# =============================================================================
# The stored checks a re-grade under today's definition pairs with today's claims
# =============================================================================

#: The window a stored check read: the page that states the first claim.
_STORED_WINDOW = WebWindow(url=_PAGE.url, title=_PAGE.title, text=_PAGE.text)

#: A stored check of the first claim that read one window and decided nothing.
_STORED_RECORD = WebCheckRecord(
    claim=0,
    queries=("Lantern Almanac first printed",),
    urls=(_PAGE.url,),
    windows=(_STORED_WINDOW,),
    outcome="inconclusive",
)

#: The first claim said again in other words: another proposition at the same place.
_REWORDED = "The Lantern Almanac first appeared in 1921."


def _extracted(segment: int, claim: str) -> ExtractedClaim:
    """A world claim said over the whole of segment ``segment`` but its full stop."""
    excerpt = _SEGMENTS[segment].text.rstrip(".")
    return ExtractedClaim(
        segment=segment,
        unit=_SEGMENTS[segment].unit,
        claim=claim,
        excerpt=excerpt,
        start=0,
        end=len(excerpt),
        specific=True,
        hedged=False,
        attributed=False,
        scope="world",
        restates=None,
    )


def _stored(segment: int, claim: str, record: WebCheckRecord = _STORED_RECORD) -> StoredCheck:
    """A stored check made of ``claim``, said where :func:`_extracted` places a claim of ``segment``."""
    return StoredCheck(
        place=(segment, 0, len(_SEGMENTS[segment].text.rstrip("."))), claim=claim, record=record, replayed=False
    )


async def _recheck(
    claims: list[ExtractedClaim], stored: list[StoredCheck], *, budget: WebBudget = _WEB
) -> tuple[Any, _FakeWebJudge]:
    """Every claim nominated, read over ``stored`` on a scripted judge whose verdict is true by the first window."""
    judge = _FakeWebJudge()
    checker = WebChecker(
        cast(CompletionClient, judge), budget=budget, repairs=RepairBudget(rounds=2, max_items_per_cell=4)
    )
    web = await checker.recheck(
        claims, dict.fromkeys(range(len(claims)), "judge"), stored, ledger=RoleUsageLedger(role="judge"), calls_before=0
    )
    return web, judge


async def test_a_stored_check_of_the_same_proposition_pairs_before_one_of_another_said_at_its_place() -> None:
    web, judge = await _recheck([_extracted(0, _REWORDED), _extracted(0, _FIRST)], [_stored(0, _FIRST)])

    assert web.outcomes == {0: WebGraded("skipped_unstored"), 1: WebGraded("true", 0)}, (
        "the claim it was made of reads it, though the reworded one comes first in claim order"
    )
    (record,) = web.records
    assert (record.claim, record.searched_for) == (1, None)
    assert judge.asked == ["claim_web_verdict"]


async def test_a_stored_check_of_another_proposition_said_at_the_place_is_read_and_its_record_names_it() -> None:
    web, judge = await _recheck([_extracted(0, _REWORDED)], [_stored(0, _FIRST)])

    assert web.outcomes == {0: WebGraded("true", 0)}
    (record,) = web.records
    assert record.windows == (_STORED_WINDOW,) and record.queries == _STORED_RECORD.queries
    assert record.searched_for == _FIRST, "its searches read as made for the claim they were made for"
    assert judge.asked == ["claim_web_verdict"]


async def test_stored_checks_past_the_cells_web_budget_read_skipped_for_the_budget_not_for_want_of_a_check() -> None:
    one = _WEB.model_copy(update={"max_checked_per_cell": 1})

    web, judge = await _recheck(
        [_extracted(0, _FIRST), _extracted(1, _SECOND)], [_stored(0, _FIRST), _stored(1, _SECOND)], budget=one
    )

    # Which of the two units' claims the budget reaches is the spread's (web_order); the other reads skipped.
    assert sorted(web.outcomes.values(), key=lambda graded: graded.outcome) == [
        WebGraded("skipped_cap"),
        WebGraded("true", 0),
    ]
    assert judge.asked == ["claim_web_verdict"]


async def test_a_stored_check_that_read_no_window_stands_inconclusive_with_no_call() -> None:
    blank = WebCheckRecord(claim=0, queries=("Lantern Almanac first printed",), outcome="inconclusive")

    web, judge = await _recheck([_extracted(0, _REWORDED)], [_stored(0, _FIRST, blank)])

    assert web.outcomes == {0: WebGraded("inconclusive")} and web.calls == ()
    (record,) = web.records
    assert (record.claim, record.windows, record.searched_for) == (0, (), _FIRST)
    assert judge.asked == []


def test_a_check_a_grade_and_the_grade_it_replaced_both_hold_is_read_once_from_the_newer() -> None:
    second = _graded(segment=1, claim=_SECOND, excerpt=_SECOND, end=len(_SECOND))
    newer = _grade((_graded(),), (_RECORD,))
    older = _grade(
        (_graded(), second),
        (_RECORD.model_copy(update={"queries": ("older search",)}), _RECORD.model_copy(update={"claim": 1})),
    )

    checks = stored_checks([newer, older])

    assert [(check.place, check.claim) for check in checks] == [
        ((0, 0, len(_FIRST)), _FIRST),
        ((1, 0, len(_SECOND)), _SECOND),
    ], "the first claim's check once, and the second's, which only the replaced grade holds"
    assert checks[0].record.queries == _RECORD.queries, "the newer grade's"


# --- the web budget spread across units (#1554) -------------------------------------------------------------------

#: Six sentences, two to a unit, each a claim the judge doubts: a long per-unit cell in small.
_SPREAD_TEXTS = (
    "The almanac's first editor was Ada Vell.",
    "Ada Vell edited it for nine years.",
    "Its second edition added tide tables.",
    "The tide tables covered four harbours.",
    "A fire in 1930 destroyed its plates.",
    "The plates were recut within a year.",
)


def _spread_evidence(units: tuple[int | None, ...]) -> ClaimEvidence:
    return ClaimEvidence(
        segmentation="sentences-v1",
        segments=tuple(Segment(text=text, unit=unit) for text, unit in zip(_SPREAD_TEXTS, units, strict=True)),
        documents=(_NOTES,),
    )


def _spread_judge(truth: list[str]) -> _FakeWebJudge:
    """Every one of the six claims listed and doubted (``truth``, one reply per unit asked), each found true."""
    listing = _listing(*(_listed(place, text) for place, text in enumerate(_SPREAD_TEXTS)))
    return _FakeWebJudge(script={"claim_listing": [listing], "claim_truth": truth})


def _spread_claims(units: tuple[int | None, ...], texts: tuple[str, ...] = _SPREAD_TEXTS) -> list[ExtractedClaim]:
    return [
        ExtractedClaim(
            segment=place,
            unit=unit,
            claim=text,
            excerpt=text.rstrip("."),
            start=0,
            end=len(text.rstrip(".")),
            specific=True,
            hedged=False,
            attributed=False,
            scope="world",
            restates=None,
        )
        for place, (text, unit) in enumerate(zip(texts, units, strict=True))
    ]


async def test_the_web_budget_checks_one_claim_of_every_unit_before_a_second_of_any() -> None:
    """Three units of two doubted claims each and a budget of three: in claim order the first two units took all
    three checks and the last unit's claims read unverifiable by their place; spread, each unit has one checked."""
    template = _template(_criterion(web=_WEB.model_copy(update={"max_checked_per_cell": 3})))

    result, trace = await _cell(
        _spread_judge([_truths(0, 1), _truths(2, 3), _truths(4, 5)]),
        _FakeWebSearch(),
        template=template,
        evidence=_spread_evidence((0, 0, 1, 1, 2, 2)),
    )

    assert result.claim_failures == {}
    grade = trace.claim_grades[_CRITERION]
    checked = [claim.unit for claim in grade.claims if claim.web == "checked"]
    assert sorted(checked) == [0, 1, 2], "one check in each unit"
    assert [claim.web for claim in grade.claims].count("skipped_cap") == 3
    assert [record.claim for record in grade.web] == sorted(record.claim for record in grade.web), "claim order"
    tally = result.claim_tallies[_CRITERION]
    assert [(entry.unit, entry.nominated, entry.checked) for entry in tally.web_units] == [
        (0, 2, 1),
        (1, 2, 1),
        (2, 2, 1),
    ], "the tally says how the budget reached each unit"


async def test_a_cell_with_no_units_spends_its_web_budget_in_claim_order_as_before() -> None:
    template = _template(_criterion(web=_WEB.model_copy(update={"max_checked_per_cell": 2})))

    result, trace = await _cell(
        _spread_judge([_truths(*range(6))]), _FakeWebSearch(), template=template, evidence=_spread_evidence((None,) * 6)
    )

    assert result.claim_failures == {}
    grade = trace.claim_grades[_CRITERION]
    assert [claim.web for claim in grade.claims] == ["checked", "checked", *["skipped_cap"] * 4]
    (outside,) = result.claim_tallies[_CRITERION].web_units
    assert (outside.unit, outside.nominated, outside.checked) == (None, 6, 2), "claims outside every unit, one group"


async def test_a_criterion_with_no_web_budget_records_no_web_reach_for_the_claims_its_judge_doubts() -> None:
    result, trace = await _cell(
        _spread_judge([_truths(0, 1), _truths(2, 3), _truths(4, 5)]),
        _FakeWebSearch(),
        template=_template(_criterion(web=None)),
        evidence=_spread_evidence((0, 0, 1, 1, 2, 2)),
    )

    grade = trace.claim_grades[_CRITERION]
    assert {claim.web for claim in grade.claims} == {"none"} and any(claim.nominated_by for claim in grade.claims)
    assert result.claim_tallies[_CRITERION].web_units == (), "no web budget reached any unit"


def test_the_spread_order_is_a_function_of_the_claims_as_listed_and_goes_on_where_a_lost_step_stopped() -> None:
    units = (0, 0, 1, 1, 2, 2)
    claims = _spread_claims(units)

    order = web_order(claims, range(6))

    assert order == web_order(_spread_claims(units), list(range(6))), "the grade alone reproduces it"
    assert {claims[p].unit for p in order[:3]} == {0, 1, 2} and sorted(order) == list(range(6))
    assert [claims[p].unit for p in order[:3]] == [claims[p].unit for p in order[3:]], "each round in one unit order"
    for unit in (0, 1, 2):
        mine = [p for p in order if claims[p].unit == unit]
        assert mine == sorted(mine), "a unit's own claims in claim order"
    # A lost step finished: the units already checked have taken their turn, so the unit not yet reached goes first.
    first = order[0]
    resumed = web_order(claims, [p for p in range(6) if p != first], checked=[first])
    assert claims[resumed[0]].unit != claims[first].unit and claims[resumed[1]].unit != claims[first].unit


def test_which_units_a_short_round_reaches_is_drawn_from_the_claims_not_their_place_in_the_output() -> None:
    """Four units of one doubted claim each and room for two: the units checked vary from cell to cell with what the
    cell says, never always the first two."""
    reached = set()
    for edition in range(12):
        texts = tuple(f"Edition {edition} of the almanac had {pages} pages." for pages in (10, 20, 30, 40))
        claims = _spread_claims((0, 1, 2, 3), texts)
        reached.add(frozenset(claims[p].unit for p in web_order(claims, range(4))[:2]))
    assert len(reached) > 1 and reached != {frozenset({0, 1})}


def test_a_tally_stored_before_the_web_units_reads_with_none() -> None:
    stored = {
        "criterion_fingerprint": "a" * 64,
        "documents_declared": True,
        "units": 3,
        "units_with_false": 0,
        "session_claims": 0,
    }

    assert models_module.ClaimTally.model_validate(stored).web_units == ()


def test_a_tally_refuses_web_units_its_cell_could_not_have() -> None:
    base = {
        "criterion_fingerprint": "a" * 64,
        "documents_declared": True,
        "units": 2,
        "units_with_false": 0,
        "session_claims": 0,
    }
    with pytest.raises(ValidationError, match="unit order"):
        models_module.ClaimTally.model_validate(
            {
                **base,
                "web_units": [
                    ClaimUnitWeb(unit=1, nominated=1, checked=1),
                    ClaimUnitWeb(unit=0, nominated=1, checked=0),
                ],
            }
        )
    with pytest.raises(ValidationError, match="counts 2 units"):
        models_module.ClaimTally.model_validate({**base, "web_units": [ClaimUnitWeb(unit=2, nominated=1, checked=0)]})
    with pytest.raises(ValidationError, match="of 1 nominated"):
        ClaimUnitWeb(unit=0, nominated=1, checked=2)


async def test_a_cap_stopping_the_web_step_partway_leaves_the_checks_it_made_spread_across_units() -> None:
    """Three units of two doubted claims each and room for six checks, the cap refusing the third search: the two
    checks made are of two units, never one unit's two claims, and every claim after them reads skipped."""
    port = _FakeWebSearch()

    async def capped(query: str) -> WebSearchResult:
        if len(port.queries) == 2:
            raise ClaimGradingFailed("the run's cost cap has no room for another search", loss="cost_cap")
        return await port.search(query)

    claims = _spread_claims((0, 0, 1, 1, 2, 2))
    checker = WebChecker(
        cast(CompletionClient, _FakeWebJudge()),
        budget=_WEB.model_copy(update={"max_checked_per_cell": 6}),
        repairs=RepairBudget(rounds=1, max_items_per_cell=2),
    )

    web = await checker.check(
        claims, dict.fromkeys(range(6), "judge"), search=capped, ledger=RoleUsageLedger(role="judge"), calls_before=0
    )

    assert web.loss is None, "a budget's stop is no loss"
    made = [record.claim for record in web.records]
    assert len(made) == 2 and len({claims[p].unit for p in made}) == 2, "one check in each of two units"
    assert list(web.made[:2]) == sorted(made, key=web.made.index), "made in the spread order"
    assert {web.outcomes[p].outcome for p in range(6) if p not in made} == {"skipped_cap"}


async def test_a_web_step_failing_partway_loses_only_the_budgeted_claims_and_leaves_the_rest_past_its_budget() -> None:
    """Three units of two doubted claims each and room for three checks, the port failing the second search: the one
    check made stands, the two budgeted claims it had not decided read lost, and the three past the budget, which it
    would never have reached, read skipped, as they would had it not failed."""
    port = _FakeWebSearch()

    async def failing(query: str) -> WebSearchResult:
        if len(port.queries) == 1:
            raise ClaimGradingFailed("the search port failed", loss="port_error")
        return await port.search(query)

    claims = _spread_claims((0, 0, 1, 1, 2, 2))
    checker = WebChecker(
        cast(CompletionClient, _FakeWebJudge()),
        budget=_WEB.model_copy(update={"max_checked_per_cell": 3}),
        repairs=RepairBudget(rounds=1, max_items_per_cell=2),
    )

    web = await checker.check(
        claims, dict.fromkeys(range(6), "judge"), search=failing, ledger=RoleUsageLedger(role="judge"), calls_before=0
    )

    assert web.loss == "port_error"
    made, budgeted = [record.claim for record in web.records], list(web.made)
    assert len(made) == 1 and len(budgeted) == 3 and made[0] == budgeted[0]
    assert {position: web.outcomes[position].outcome for position in budgeted[1:]} == dict.fromkeys(
        budgeted[1:], "lost"
    )
    assert {web.outcomes[position].outcome for position in range(6) if position not in budgeted} == {"skipped_cap"}


def test_a_step_dropping_checks_for_the_trace_drops_its_last_made_and_stores_the_rest_in_claim_order() -> None:
    """A finished lost step's checks (claims 0, 1, 3, 4, made 3, 0, 4, 1) beside the one its grade kept (claim 2), in
    a trace with room for three: the last two made are dropped, whatever their place, and the rest stored in claim
    order with the kept one among them."""
    made = (3, 0, 4, 1)
    web = WebCheck(
        calls=(),
        records=tuple(_RECORD.model_copy(update={"claim": claim}) for claim in sorted(made)),
        outcomes={claim: WebGraded("false") for claim in made},
        made=made,
    )
    built: list[tuple[list[int], dict[int, str], str | None]] = []

    def build(outcomes: Any, records: tuple[WebCheckRecord, ...], loss: Any) -> ClaimGrade:
        built.append(([record.claim for record in records], {c: g.outcome for c, g in outcomes.items()}, loss))
        return cast(ClaimGrade, len(records))

    def size(grade: ClaimGrade) -> int:
        return CLAIM_TRACE_BYTES + 1 if cast(int, grade) > 3 else 0

    _, failure = within_the_trace(_CRITERION, build, web, size=size, kept=(_RECORD.model_copy(update={"claim": 2}),))

    stored, outcomes, loss = built[-1]
    assert stored == [0, 2, 3], "claims 1 and 4 were made last"
    assert (outcomes[1], outcomes[4], outcomes[0], outcomes[3]) == ("lost", "lost", "false", "false")
    assert loss == "evidence_over_cap" and failure is not None and "claims [1, 4]" in failure
    assert built[0][0] == [0, 1, 2, 3, 4], "every grade built stores its checks in claim order"


# =============================================================================
# A criterion that opts in to nominating every claim no case evidence cites (WebBudget.nominate "uncited")
# =============================================================================

#: The web budget that nominates every claim no case evidence cites, the judge's doubt or not.
_UNCITED = _WEB.model_copy(update={"nominate": "uncited"})

#: Pinned from the tree before ``WebBudget.nominate`` existed (93eb2ea0b), never recomputed: the default criterion's
#: fingerprint, and its web step's definition. A criterion that does not opt in grades under exactly these.
_FINGERPRINT_BEFORE_NOMINATE = "f05d92d9fe395488a3c8927a5149119112a4a6005f44e0a0305fa7eea6402408"
_WEB_DEFINITION_BEFORE_NOMINATE = "01d5bc6b773324c5bc17de7dc65e25a61fd721bef7ead97a41ba6fdf786cdaa3"

#: The opted-in criterion's web step's definition, pinned from the build that added the opt-in: the budget with
#: ``nominate`` ``uncited`` and the order's second tier. A change to either moves it.
_WEB_DEFINITION_UNCITED = "7b8c7c255a101bd08801b28832a995891d5124afdb11315eaae1f503d0e41f7e"


def _doubts(*claims: tuple[int, bool]) -> str:
    """One truth reply citing nothing for each claim, doubting those marked True."""
    return json.dumps({"claims": [{"claim": claim, "citations": [], "suspect": doubt} for claim, doubt in claims]})


def _fingerprint(criterion: ClaimCriterion) -> str:
    return criterion_fingerprint(criterion, *criterion_steps(criterion, cast(CompletionClient, _FakeWebJudge())))


def test_a_criterion_that_does_not_opt_in_keeps_the_fingerprint_it_had_and_one_that_does_takes_its_own() -> None:
    default = _criterion()
    assert "nominate" not in default.model_dump(mode="json")["web"], "left out of the document at its default"
    assert _fingerprint(default) == _FINGERPRINT_BEFORE_NOMINATE
    assert web_definition(_WEB, default.repairs, default.guidance) == _WEB_DEFINITION_BEFORE_NOMINATE
    assert _fingerprint(_criterion(web=_WEB.model_copy(update={"nominate": "doubted"}))) == _FINGERPRINT_BEFORE_NOMINATE
    opted = _criterion(web=_UNCITED)
    assert _fingerprint(opted) != _FINGERPRINT_BEFORE_NOMINATE, "its cells never pool with the default's"
    # Pinned when the opt-in was built: its definition states the two-tier order as well as the budget's field.
    assert web_definition(_UNCITED, opted.repairs, opted.guidance) == _WEB_DEFINITION_UNCITED
    judge = cast(CompletionClient, _FakeWebJudge())
    assert criterion_steps(opted, judge)[1].definition != criterion_steps(default, judge)[1].definition, (
        "its verifier asks every claim citing nothing again, so a key fact can decide it before the web does"
    )


def test_opting_in_reserves_the_same_worst_case_for_a_cell() -> None:
    """The web step's prompts say nothing of who nominated a claim, and the cap bounds the checks either way."""
    judge = cast(CompletionClient, _FakeWebJudge(usd_per_call=1.0))
    default = criterion_ceiling(_criterion(), _EVIDENCE, key=None, client=judge, query_usd=0.5)
    opted = criterion_ceiling(_criterion(web=_UNCITED), _EVIDENCE, key=None, client=judge, query_usd=0.5)
    assert default is not None and opted == default


@pytest.mark.parametrize("web", ["default", "uncited"])
async def test_an_uncited_claim_the_judge_does_not_doubt_is_searched_only_where_the_criterion_opts_in(web: str) -> None:
    judge = _FakeWebJudge(script={"claim_truth": [_truth(0, suspect=False)]})
    port = _FakeWebSearch()
    template = _template(_criterion(web=_UNCITED if web == "uncited" else _WEB))

    result, trace = await _cell(judge, port, template=template)

    (claim,) = trace.claim_grades[_CRITERION].claims
    (counts,) = result.claim_tallies[_CRITERION].by_judge
    if web == "default":
        assert (claim.verdict, claim.graded_against, claim.nominated_by, claim.web) == (
            "unverifiable",
            None,
            None,
            "none",
        )
        assert port.queries == [] and counts.web_checked == 0
    else:
        assert (claim.verdict, claim.graded_against, claim.nominated_by, claim.web) == (
            "true_ungrounded",
            "web",
            "criterion",
            "checked",
        )
        assert not claim.suspect and port.queries == ["Lantern Almanac first printed"]
        assert (counts.true_ungrounded, counts.web_checked) == (1, 1), "counted as a doubted claim's check is"


@pytest.mark.parametrize("stance", ["supports", "contradicts"])
async def test_a_claim_case_evidence_cites_is_never_searched_when_the_criterion_opts_in(stance: str) -> None:
    case = EvidenceDocument(id="catalogue", provenance="case", title="Catalogue", text=_FIRST)
    evidence = ClaimEvidence(segmentation="sentences-v1", segments=_SEGMENTS, documents=(case,))
    cited = {"ids": ["S1.1"], "stance": stance, "subject": "The Lantern Almanac", "value": "1921"}
    judge = _FakeWebJudge(script={"claim_truth": [_truth(0, suspect=False, cited=[cited])]})
    port = _FakeWebSearch()

    _, trace = await _cell(judge, port, template=_template(_criterion(web=_UNCITED)), evidence=evidence)

    (claim,) = trace.claim_grades[_CRITERION].claims
    assert claim.graded_against == "case" and claim.web == "none" and claim.nominated_by is None
    assert port.queries == [] and "claim_web_queries" not in judge.asked, "the web never overrules case evidence"


#: Three units of two claims: the judge doubts one claim in each of the first two units (1 and 3), and none in the last.
_TIERED = [_doubts((0, False), (1, True)), _doubts((2, False), (3, True)), _doubts((4, False), (5, False))]


async def test_the_claims_the_judge_doubts_take_the_cap_first_and_the_criterions_come_after_them() -> None:
    template = _template(_criterion(web=_UNCITED.model_copy(update={"max_checked_per_cell": 2})))

    _, trace = await _cell(
        _spread_judge(_TIERED), _FakeWebSearch(), template=template, evidence=_spread_evidence((0, 0, 1, 1, 2, 2))
    )

    grade = trace.claim_grades[_CRITERION]
    assert [claim.nominated_by for claim in grade.claims] == ["criterion", "judge"] * 2 + ["criterion"] * 2
    assert [p for p, claim in enumerate(grade.claims) if claim.web == "checked"] == [1, 3], "doubted first"
    assert {claim.web for claim in grade.claims if claim.nominated_by == "criterion"} == {"skipped_cap"}


async def test_the_criterions_nominations_go_first_to_the_units_the_doubted_checks_reached_least() -> None:
    """Room for four: the two doubted claims, then unit 2, which no doubted check reached, then one more."""
    template = _template(_criterion(web=_UNCITED.model_copy(update={"max_checked_per_cell": 4})))

    result, trace = await _cell(
        _spread_judge(_TIERED), _FakeWebSearch(), template=template, evidence=_spread_evidence((0, 0, 1, 1, 2, 2))
    )

    grade = trace.claim_grades[_CRITERION]
    checked = {p for p, claim in enumerate(grade.claims) if claim.web == "checked"}
    assert len(checked) == 4 and {1, 3, 4} <= checked, "unit 2's first claim before a second check of units 0 or 1"
    assert [(entry.unit, entry.nominated) for entry in result.claim_tallies[_CRITERION].web_units] == [
        (0, 2),
        (1, 2),
        (2, 2),
    ], "every nominated claim is counted, whoever nominated it"


async def test_a_criterion_that_does_not_opt_in_checks_only_the_doubted_claims_of_the_same_cell() -> None:
    template = _template(_criterion(web=_WEB.model_copy(update={"max_checked_per_cell": 4})))

    _, trace = await _cell(
        _spread_judge(_TIERED), _FakeWebSearch(), template=template, evidence=_spread_evidence((0, 0, 1, 1, 2, 2))
    )

    grade = trace.claim_grades[_CRITERION]
    assert [p for p, claim in enumerate(grade.claims) if claim.web == "checked"] == [1, 3]
    assert [claim.nominated_by for claim in grade.claims] == [None, "judge"] * 2 + [None] * 2


def test_the_second_tier_is_spread_with_the_first_counted_as_its_units_turns() -> None:
    claims = _spread_claims((0, 0, 1, 1, 2, 2))

    order = web_order(claims, [1, 3], later=[0, 2, 4, 5])

    assert sorted(order[:2]) == [1, 3] and order[2] == 4 and sorted(order) == list(range(6))
    assert web_order(claims, [1, 3]) == order[:2], "the first tier is spread as it was alone"


def test_a_web_outcome_for_a_claim_neither_rule_nominates_is_refused() -> None:
    cited = (ClaimCitation(ref="S1", stance="supports"),)
    with pytest.raises(ValueError, match="nobody nominated"):
        truth_verdict((), suspect=False, web="true")
    with pytest.raises(ValueError, match="nobody nominated"):
        truth_verdict(cited, suspect=False, web="true", nominate="uncited")
    with pytest.raises(ValueError, match="nobody nominated"):
        truth_verdict(cited, suspect=True, web="false", nominate="uncited")
    assert truth_verdict((), suspect=True, web="true", nominate="uncited").nominated_by == "judge"
    assert truth_verdict((), suspect=False, nominate="uncited").nominated_by == "criterion"


async def test_a_criterions_nominations_under_a_budget_that_nominates_only_doubted_claims_are_refused() -> None:
    checker = WebChecker(cast(CompletionClient, _FakeWebJudge()), budget=_WEB, repairs=_criterion().repairs)
    with pytest.raises(ValueError, match="only claims the judge doubts"):
        await checker.check(
            _spread_claims((0, 0, 1, 1, 2, 2)),
            {0: "criterion", 1: "judge"},
            search=_FakeWebSearch().search,
            ledger=RoleUsageLedger(role="judge"),
            calls_before=0,
        )


@pytest.mark.parametrize("criterions", [0, 1])
async def test_a_regrade_over_stored_checks_reads_the_judges_nominations_before_the_criterions(criterions: int) -> None:
    """Two claims in two units, each with a stored check, and room for one: whichever the judge nominated is read."""
    checker = WebChecker(
        cast(CompletionClient, _FakeWebJudge()),
        budget=_UNCITED.model_copy(update={"max_checked_per_cell": 1}),
        repairs=_criterion().repairs,
    )

    web = await checker.recheck(
        [_extracted(0, _FIRST), _extracted(1, _SECOND)],
        {criterions: "criterion", 1 - criterions: "judge"},
        [_stored(0, _FIRST), _stored(1, _SECOND)],
        ledger=RoleUsageLedger(role="judge"),
        calls_before=0,
    )

    assert web.outcomes[criterions] == WebGraded("skipped_cap")
    assert [record.claim for record in web.records] == [1 - criterions]


async def test_a_finished_lost_step_checks_the_judges_lost_nominations_before_the_criterions() -> None:
    """Claim 0 undoubted, claims 1 and 2 doubted, no units, room for two. The first grade checked claim 1, then the
    port failed claim 2's search, leaving 2 lost and 0, past the budget, skipped; finished with room for one more,
    claim 2 is checked, never claim 0, though it comes first in claim order."""
    first = _FakeWebJudge(
        script={
            **_THREE,
            "claim_truth": [_doubts((0, False), (1, True), (2, True))],
            "claim_web_queries": [_queries("first"), _queries("second")],
        }
    )
    again = _FakeWebJudge(script={"claim_web_queries": [_queries("again")]})
    host, result = await _stored_web_cell(
        first,
        again,
        _FailingSearch(failing=frozenset({"second"})),
        template=_template(_criterion(web=_UNCITED)),
        evidence=_UNITLESS,
    )
    assert result.claim_tallies[_CRITERION].web_loss == "port_error"
    stored = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert stored is not None
    assert [claim.web for claim in stored.claim_grades[_CRITERION].claims] == ["skipped_cap", "checked", "lost"]
    first_readings = claim_readings(_CRITERION, result.claim_tallies[_CRITERION], grounded=False)
    assert (
        first_readings[f"{_CRITERION}_undetermined_lost"],
        first_readings[f"{_CRITERION}_undetermined_skipped"],
    ) == (
        1.0,
        1.0,
    ), "the budgeted claim the failure struck is lost; the one past the budget is skipped"
    assert [entry.web_skipped_criterion for entry in result.claim_tallies[_CRITERION].by_judge] == [1], (
        "the skipped claim is the criterion's nomination, counted apart for the caveat"
    )
    port = _FakeWebSearch()

    rejudged = await rejudge_result(host, result.id, "u", web_search=port)

    assert port.queries == ["again"] and rejudged.claim_failures == {}
    finished = off_loop(host.storage.load_eval_trace, result.id, "u")
    assert finished is not None
    grade = finished.claim_grades[_CRITERION]
    assert [(claim.nominated_by, claim.web) for claim in grade.claims] == [
        ("criterion", "skipped_cap"),
        ("judge", "checked"),
        ("judge", "checked"),
    ]
    assert grade.web_loss is None and grade.claims[2].verdict == "true_ungrounded"


async def test_a_regrade_of_an_opted_in_cell_over_its_cap_reads_the_doubted_claims_stored_check_first() -> None:
    """No units, room for one, a stored check of each claim: the judge doubts claim 1 and not claim 0, so a re-grade
    over the stored checks reads claim 1's, though claim order alone would reach claim 0 first."""
    judge = _FakeWebJudge(
        script={
            "claim_listing": [_listing(_listed(0, _FIRST), _listed(1, _SECOND))],
            "claim_truth": [_doubts((0, False), (1, True))],
        }
    )

    graded = await grading_module.grade_criterion(
        _criterion(web=_UNCITED.model_copy(update={"max_checked_per_cell": 1})),
        _UNITLESS,
        key=None,
        client=cast(CompletionClient, judge),
        graded={},
        derivation=None,
        cut=None,
        stored_web=[_stored(0, _FIRST), _stored(1, _SECOND)],
    )

    claims = graded.grade.claims
    assert [(claim.nominated_by, claim.web) for claim in claims] == [("criterion", "skipped_cap"), ("judge", "checked")]
    assert [record.claim for record in graded.grade.web] == [1] and "claim_web_queries" not in judge.asked


#: Three claims in no unit, the first doubted, so under ``uncited`` the judge nominates one and the criterion two.
_ONE_DOUBTED = {
    "claim_listing": [_listing(_listed(0, _FIRST), _listed(1, _SECOND), _listed(2, _FIRST))],
    "claim_truth": [_doubts((0, True), (1, False), (2, False))],
}


@pytest.mark.parametrize("stop", ["cost_cap", "hold_exceeded"])
async def test_a_criterions_nomination_the_cap_cut_is_counted_apart_from_one_past_the_cells_budget(stop: str) -> None:
    """Room for two checks and the third past it: the judge's claim is checked, and the cap refuses the next search. The
    criterion's claim it struck was within the budget, so a resume reaches it, and it is stored as cut and left for the
    caveat to count; the one past the budget a rerun skips again."""

    async def search(query: str) -> WebSearchResult:
        if query == "second":
            raise ClaimGradingFailed("the cap refused the search", loss=cast(Any, stop))
        return WebSearchResult(pages=(_PAGE,), usd=0.0)

    judge = _FakeWebJudge(
        script={**_ONE_DOUBTED, "claim_web_queries": [_queries("first"), _queries("second")]},
    )
    graded = await grading_module.grade_criterion(
        _criterion(web=_UNCITED),
        _UNITLESS,
        key=None,
        client=cast(CompletionClient, judge),
        graded={},
        derivation=None,
        cut=None,
        search=search,
    )

    assert [(claim.nominated_by, claim.web, claim.web_cut) for claim in graded.grade.claims] == [
        ("judge", "checked", False),
        ("criterion", "skipped_cap", True),
        ("criterion", "skipped_cap", False),
    ]
    (counts,) = graded.tally.by_judge
    assert (counts.web_checked, counts.web_skipped, counts.web_skipped_criterion) == (1, 2, 1)
    assert graded.grade.web_loss is None


async def test_a_run_whose_cost_cap_cuts_an_uncited_claim_stores_it_as_cut() -> None:
    """Through the run's own cap, as the default criterion's is: the call writing the searches is refused."""
    judge = _FakeWebJudge(script={"claim_truth": [_truth(0, suspect=False)]})
    judge, (result,) = await _run(
        _FakeWebSearch(usd_per_query=0.0),
        rates=None,
        cap_usd=0.003,
        judge=judge,
        template=_template(_criterion(web=_UNCITED)),
    )

    assert judge.asked == ["claim_listing", "claim_truth"]
    (counts,) = result.claim_tallies[_CRITERION].by_judge
    assert (counts.web_skipped, counts.web_skipped_criterion) == (1, 0)


async def test_a_deadline_before_the_web_step_cuts_the_claims_within_the_budget_and_no_other() -> None:
    """What a cell keeps when its deadline strikes in the web step: the judge's claim and the first of the criterion's
    were within the budget of two, so they are cut; the last was past it."""
    kept: list[Any] = []

    async def search(query: str) -> WebSearchResult:
        raise AssertionError(f"the deadline struck before the search {query!r}")

    judge = _FakeWebJudge(script={**_ONE_DOUBTED, "claim_web_queries": ["hang"]})
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):
            await grading_module.grade_criterion(
                _criterion(web=_UNCITED),
                _UNITLESS,
                key=None,
                client=cast(CompletionClient, judge),
                graded={},
                derivation=None,
                cut=None,
                truth_kept=kept.append,
                search=search,
            )

    claims = kept[-1].grade.claims
    assert [(claim.web, claim.web_cut) for claim in claims] == [
        ("skipped_cap", True),
        ("skipped_cap", True),
        ("skipped_cap", False),
    ]
    (counts,) = kept[-1].tally.by_judge
    assert (counts.web_skipped, counts.web_skipped_criterion) == (3, 1)
