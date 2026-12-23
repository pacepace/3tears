"""Every call the three claims steps send, and what each leaves on record: the extraction, the verify steps and the web.

Each step is driven once through every call it can make: a first ask, a reply asked again because it would not parse or
was not the shape, an answer repaired, a repair that could not be used, the truth step's re-ask, and a reading of web
windows. The prompt of each call (system, user and response format, as sent) is pinned by its SHA-256, so one byte
moving in any of them fails here naming the call. The step, role and stated reason of each are pinned as text, in the
order made. Each step's definition and a criterion's fingerprint are pinned beside them, with and without a host's
guidance, and so is what each step prices.

Then each step is run again once per call with that call's reply cut short, and again with a reply no grade can record:
the calls before it are the same ones, a cut reply is billed and recorded before it is refused with that step's own
message, loss and failure step, and a reply that cannot be recorded is billed and nowhere on record. The text is
invented: a harbour walk's bridge.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from types import SimpleNamespace
from typing import Any, NamedTuple, cast

import pytest

from packages.evals.tests.bound_client_support import BoundClientDouble
from threetears.evals.kernel import RoleUsageLedger
from threetears.evals.kernel.capped_completion import prompt_token_bound
from threetears.evals.kernel.claims.call_sink import ClaimCallSink
from threetears.evals.kernel.claims.extraction import ExtractedClaim
from threetears.evals.kernel.claims.failures import ClaimGradingFailed
from threetears.evals.kernel.claims.grading import criterion_fingerprint, criterion_steps, web_checker
from threetears.evals.kernel.claims.web import StoredCheck
from threetears.evals.kernel.provider import describe_incomplete_completion
from threetears.evals.schema import CompletionClient, Segment, WebPage, WebSearchResult
from threetears.evals.schema.completion import CompletionProtocolDefect
from threetears.evals.schema.models import (
    ClaimCriterion,
    EvidenceDocument,
    PageBudget,
    RepairBudget,
    WebBudget,
    WebCheckRecord,
    WebWindow,
)
from threetears.evals.schema.reference import ReferenceEntity, ReferenceFact, ReferenceKey

_MODEL = "scripted/claims"

_CELL = (
    Segment(text="Welcome! We walk the old harbour."),
    Segment(text="First stop: the Varn Bridge, built in 1894 by Hela Orsk.", unit=0),
    Segment(text="The mill beside it burned in 1901.", unit=1),
)

_KEY = ReferenceKey(
    core=(
        ReferenceEntity(
            name="Varn Bridge",
            aliases=("The Long Span",),
            facts=(ReferenceFact(claim="The Varn Bridge was built by Hela Orsk.", source_url="https://example.org/v"),),
        ),
    )
)

#: A guide book, the erratum that overrides it, and the page the candidate itself read.
_DOCUMENTS = (
    EvidenceDocument(
        id="guide", provenance="case", title="Harbour guide", text="The Varn Bridge opened in 1893. It is iron."
    ),
    EvidenceDocument(
        id="erratum",
        provenance="case",
        title="Erratum",
        text="The Varn Bridge was built in 1894.",
        overrides=("guide",),
    ),
    EvidenceDocument(
        id="read", provenance="run", title="A page read", text="The mill burned in 1901. No one was hurt."
    ),
)

_PAGES = (
    WebPage(url="https://example.org/mill", title="The mill", text="The mill burned in 1901. It was never rebuilt."),
    WebPage(url="https://example.org/short", title="", text="Mill fire, 1901.", snippet_only=True),
)

_CRITERION = ClaimCriterion(
    name="harbour.claims",
    guidance="  A date is a claim of its own.\n",
    grounded_in=("run",),
    pages=PageBudget(per_document_chars=2000, total_chars=4000, window_chars=1000),
    repairs=RepairBudget(rounds=2, max_items_per_cell=4),
    web=WebBudget(
        max_queries_per_claim=2, max_checked_per_cell=1, results_per_query=2, page_chars=400, window_chars=200
    ),
    judge="builtin",
)

#: A criterion that opts into nothing: no guidance, no groundedness, no web check.
_PLAIN = _CRITERION.model_copy(update={"guidance": "", "grounded_in": None, "web": None})


@dataclass(frozen=True)
class _Reply:
    """One completion, shaped as the engine's completion port describes it."""

    content: str
    stop_reason: str = "end_turn"
    model: str = _MODEL
    served_model: str | None = _MODEL
    input_tokens: int | None = 300
    output_tokens: int | None = 80
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.002
    price_source: str | None = "scripted"
    temperature: float | None = None


# parity-with: threetears.evals.schema.completion.BoundCompletionClient
@dataclass
class _FakeRecordingClient(BoundClientDouble):
    """Answers each call with the next scripted reply, keeping each prompt's digest, and prices a call at a dollar for
    each token its prompt could be, so a ceiling moves with every byte priced."""

    replies: list[Any]
    model_name: str = _MODEL
    sent: list[str] = field(default_factory=list)

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> Any:
        # Keys in the order sent, never sorted: what is pinned is what a provider is sent.
        prompt = json.dumps([system, user, response_format], ensure_ascii=False)
        self.sent.append(hashlib.sha256(prompt.encode("utf-8")).hexdigest())
        return self.replies[len(self.sent) - 1]

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        return float(prompt_token_bound(system, user, response_format))


class _Call(NamedTuple):
    """One call as pinned: the step the sink wrote it under, its role, the reason it named, and its prompt's digest."""

    step: str
    role: str
    reason: str | None
    prompt: str


@dataclass(frozen=True)
class _Ran:
    """What one run of a step left: its calls, how many replies it billed, and how it failed, if it did."""

    calls: list[_Call]
    sent: list[str]
    billed: int
    failure: tuple[str, str | None, str | None] | None
    recorded: int


def _item(segment: int | None, claim: str, excerpt: str) -> dict[str, Any]:
    item: dict[str, Any] = {} if segment is None else {"segment": segment}
    return item | {
        "claim": claim,
        "excerpt": excerpt,
        "specific": True,
        "hedged": False,
        "attributed": False,
        "scope": "world",
        "restates": None,
    }


def _extracted(segment: int, claim: str, excerpt: str) -> ExtractedClaim:
    start = _CELL[segment].text.index(excerpt)
    return ExtractedClaim(
        segment=segment,
        unit=_CELL[segment].unit,
        claim=claim,
        excerpt=excerpt,
        start=start,
        end=start + len(excerpt),
        specific=True,
        hedged=False,
        attributed=False,
        scope="world",
        restates=None,
    )


_BRIDGE = "The Varn Bridge was built in 1894."
_MILL = "The mill beside the bridge burned in 1901."

_CLAIMS = (
    _extracted(1, _BRIDGE, "the Varn Bridge, built in 1894"),
    _extracted(2, _MILL, "The mill beside it burned in 1901"),
)

_EXTRACT_REPLIES = [
    "no JSON here",
    # Seven problems, of which a reason names five.
    json.dumps({"claims": [{"segment": 1}]}),
    json.dumps({"claims": [_item(1, _BRIDGE, "built in 1895"), _item(2, _MILL, "The mill beside it burned in 1901")]}),
    json.dumps({"claim": _BRIDGE}),
    json.dumps(_item(None, _BRIDGE, "the Varn Bridge, built in 1894")),
]


def _truth(claim: int, *citations: tuple[str, str], suspect: bool = False) -> dict[str, Any]:
    return {
        "claim": claim,
        "citations": [{"ids": [ref], "stance": stance, "subject": None, "value": None} for ref, stance in citations],
        "suspect": suspect,
    }


def _reply(*answers: dict[str, Any]) -> str:
    return json.dumps({"claims": list(answers)})


def _without(answer: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {key: value for key, value in answer.items() if key not in keys}


_VERIFY_REPLIES = [
    # The truth step, one batch per unit: the bridge's is unreadable, then the wrong shape, then cites an id no evidence
    # has; the mill's answers at once.
    "no JSON here",
    json.dumps({"claims": [{"claim": 0}]}),
    _reply(_truth(0, ("S9.1", "supports"))),
    _reply(_truth(1, suspect=True)),
    # The bridge's repair is the wrong shape, then doubts the claim.
    json.dumps({"citations": 1}),
    json.dumps(_without(_truth(0, suspect=True), "claim")),
    # A key fact names the doubted bridge, so it is asked again beside that fact: a reply leaving it out, then one
    # citing a passage it was not shown, then the repair of that.
    json.dumps({"claims": []}),
    _reply(_without(_truth(0, ("S1.1", "supports")), "suspect")),
    json.dumps(_without(_truth(0, ("K1.1", "supports")), "claim")),
    # The ground step: the wrong shape, an id not shown, the mill's batch, and the bridge's repair.
    json.dumps({"claims": [{"claim": 0}]}),
    json.dumps({"claims": [{"claim": 0, "citations": [{"ids": ["S9.1"], "subject": None, "value": None}]}]}),
    json.dumps({"claims": [{"claim": 1, "citations": [{"ids": ["S3.1"], "subject": None, "value": None}]}]}),
    json.dumps({"citations": []}),
]


def _verdict(outcome: str, *ids: str) -> str:
    return json.dumps({"outcome": outcome, "ids": list(ids) or None, "subject": None, "value": None})


_WEB_REPLIES = [
    "no JSON here",
    json.dumps({"queries": 1}),
    json.dumps({"queries": ["mill fire", "mill 1901"]}),
    json.dumps({"outcome": "perhaps"}),
    _verdict("true", "W9.1"),
    json.dumps({"outcome": "perhaps"}),
    _verdict("true", "W1.1"),
]


async def _extract(client: CompletionClient, sink: ClaimCallSink, ledger: RoleUsageLedger) -> tuple[Any, int]:
    extractor, _ = criterion_steps(_CRITERION, client, sink=sink)
    calls: list[Any] = []
    try:
        await extractor.extract(_CELL, ledger=ledger, calls=calls)
    except ClaimGradingFailed as failed:
        return (str(failed), failed.loss, failed.step), len(calls)
    return None, len(calls)


async def _verify(client: CompletionClient, sink: ClaimCallSink, ledger: RoleUsageLedger) -> tuple[Any, int]:
    _, verifier = criterion_steps(_CRITERION, client, sink=sink)
    try:
        verified = await verifier.verify(_CLAIMS, key=_KEY, documents=_DOCUMENTS, ledger=ledger)
    except ClaimGradingFailed as failed:
        # A truth step's failure takes its calls with it, which is what the sink is for.
        return (str(failed), failed.loss, failed.step), len(sink.calls)
    lost = None if verified.ground_loss is None else (verified.ground_failure, verified.ground_loss, None)
    return lost, len(verified.calls)


async def _web(client: CompletionClient, sink: ClaimCallSink, ledger: RoleUsageLedger) -> tuple[Any, int]:
    checker = web_checker(_CRITERION, client, sink=sink)
    assert checker is not None

    async def search(query: str) -> WebSearchResult:
        return WebSearchResult(pages=_PAGES, usd=0.0)

    checked = await checker.check(_CLAIMS, {1: "judge"}, search=search, ledger=ledger, calls_before=0)
    return None if checked.loss is None else (checked.failure, checked.loss, None), len(checked.calls)


type _Drive = Callable[[CompletionClient, ClaimCallSink, RoleUsageLedger], Awaitable[tuple[Any, int]]]

_STEPS: dict[str, tuple[_Drive, list[str]]] = {
    "extract": (_extract, _EXTRACT_REPLIES),
    "verify": (_verify, _VERIFY_REPLIES),
    "web": (_web, _WEB_REPLIES),
}


async def _run(step: str, replies: list[Any]) -> _Ran:
    drive, _ = _STEPS[step]
    client = _FakeRecordingClient(replies)
    sink, ledger = ClaimCallSink(), RoleUsageLedger(role="judge")
    failure: tuple[str, str | None, str | None] | None
    try:
        failure, recorded = await drive(cast(CompletionClient, client), sink, ledger)
    except CompletionProtocolDefect as defect:
        failure, recorded = (type(defect).__name__, None, None), len(sink.calls)
    return _Ran(
        calls=[
            _Call(call.step, call.role, call.reason, prompt)
            for call, prompt in zip(sink.calls, client.sent, strict=False)
        ],
        sent=client.sent,
        billed=sum(row.call_count or 0 for row in ledger.rows()),
        failure=failure,
        recorded=recorded,
    )


_NOT_JSON = "No valid JSON object found in LLM response (12 chars)"
_SHAPE = "it is not the shape the response format states ({})"
_CORRECTION = "{}; and the last correction could not be used: {}"
_NOT_IN_SEGMENT = (
    "its excerpt is not in segment 1; an excerpt is one unbroken stretch of the segment, copied as it is written"
)
_UNKNOWN_ID = (
    "it cites {}, which is no sentence, row or title shown for this claim; cite only ids of the evidence shown for it"
)


def _missing(*fields: str) -> str:
    """The reason a reply leaving ``fields`` out is named."""
    return _SHAPE.format("; ".join(f"{name}: Field required" for name in fields))


_NO_OUTCOME = _SHAPE.format("outcome: Input should be 'true', 'false' or 'inconclusive'")

#: Every call each step makes over its script, in order.
_CALLS: dict[str, list[_Call]] = {
    "extract": [
        _Call("extract", "extract", None, "7e2754884d9878bbf246d92445a1f687fc7d50c1b922a624cd2261e63581637e"),
        _Call("extract", "extract", _NOT_JSON, "1327031d0f408c75efc40d6aa784103506f9e3eb76ebea0f8be004042e68c03c"),
        _Call(
            "extract",
            "extract",
            _missing(
                "claims/0/claim", "claims/0/excerpt", "claims/0/specific", "claims/0/hedged", "claims/0/attributed"
            ),
            "a4f70e764fc24ea633e0dc508ec94b07541fd9d68fbe650ae331101b204b49ac",
        ),
        _Call("extract", "repair", _NOT_IN_SEGMENT, "5a63287acfc046379c20ad2f7c6c450619d41dbcef71a6f6ccab1581418bd138"),
        _Call(
            "extract",
            "repair",
            _CORRECTION.format(
                _NOT_IN_SEGMENT,
                _missing("excerpt", "specific", "hedged", "attributed", "scope"),
            ),
            "c216016e61b4b4200e942f13a1ba8cd0580a590f69427a6a77afc2fdbf2284f2",
        ),
    ],
    "verify": [
        _Call("truth", "truth", None, "3338ccf3b7a71776566ba4efc83d3a49012d6f297ffe9ccd41fc6c14b087869d"),
        _Call("truth", "truth", _NOT_JSON, "7b6b5685a88abc3d7ff9fc3963d38d0a24eac859925604578a4f189fb1b1d725"),
        _Call(
            "truth",
            "truth",
            _missing("claims/0/citations", "claims/0/suspect"),
            "9a5dcf0e81eb64ab1cbc0e906b1da129b9dabe4ec50c74f7a5f5b62076f1c24b",
        ),
        _Call("truth", "truth", None, "df7521f3ce8ec5e71552cfaa996298a920f5f8120fb7936cc1dd105333ceaebe"),
        _Call(
            "truth",
            "repair",
            _UNKNOWN_ID.format("S9.1"),
            "ea5ffcd653cda2a071455a76fd65b0700adad03d9d60ae95932b4b2859e43381",
        ),
        _Call(
            "truth",
            "repair",
            _CORRECTION.format(
                _UNKNOWN_ID.format("S9.1"),
                _SHAPE.format("citations: Input should be a valid list; suspect: Field required"),
            ),
            "7652707c3f1646309d36929f102752088c6c9a86f66327878b7067157e233756",
        ),
        _Call("reask", "truth", None, "addee924baccf0c4ba4c5030c8a17d35f0ac3d785ed197c1fd20a15360bac654"),
        _Call(
            "reask",
            "truth",
            "it must answer claims [0] once each, and it leaves out claims [0]",
            "6e808f70480e39808e10287d011f9c912b3ab3837a03e4e3f3561e7b6719e655",
        ),
        _Call(
            "reask",
            "repair",
            _UNKNOWN_ID.format("S1.1"),
            "116437c6c575f19c122033aef5d9736324084bda457dd4e91b366ae2886a4b05",
        ),
        _Call("ground", "ground", None, "c59526be85ba24cc2d5489989c16ec1b423e78c342096d63c0fe05142f67d436"),
        _Call(
            "ground",
            "ground",
            _missing("claims/0/citations"),
            "bdc031c424a731f11839422306d730a28fbccb50dd3ea7faed1d8ad93121d8f6",
        ),
        _Call("ground", "ground", None, "259c59bcb41be9f95c044c3ee048a2ebeb3d2d8ef62e9a18d08b0c0491903dd3"),
        _Call(
            "ground",
            "repair",
            _UNKNOWN_ID.format("S9.1"),
            "b6959005fb02f9c8ddab125fa37bd48ef355674664b2db20b3ac390d1f3b44d5",
        ),
    ],
    "web": [
        _Call("web", "web", None, "6a84cd4f09d8f22d7fb3572115d8018c3af6b901d622bb2dc931f686467cc3b4"),
        _Call("web", "web", _NOT_JSON, "7909c313b45fe137a21d92fe737050b5ac079d3cb31f0ce8b0114cdf9ba0ffb9"),
        _Call(
            "web",
            "web",
            _SHAPE.format("queries: Input should be a valid list"),
            "645e0673facc471468ca4dd3050e8a7b89240497afe9f2ba3847187a064e4efd",
        ),
        _Call("web", "web", None, "8597466249da1195fc0cfa6d029e248dff8b96ef0c82040d2d2a9a92dcf3e960"),
        _Call("web", "web", _NO_OUTCOME, "efb66b76c4aadf2e2417b178e4f482d178c7ea5ff27269ae1eded7cabb673a0d"),
        _Call(
            "web",
            "repair",
            _UNKNOWN_ID.format("W9.1"),
            "d3db6092a00ee12fce47dc3b651107a06ad61efd418e4ab13590f3eb10ebbf8e",
        ),
        _Call(
            "web",
            "repair",
            _CORRECTION.format(_UNKNOWN_ID.format("W9.1"), _NO_OUTCOME),
            "67012a436905cf4255d6401507b323f9d6e7ca5b33a62e2866ef28da90e92e6f",
        ),
    ],
}


@pytest.mark.parametrize("step", list(_STEPS))
async def test_every_prompt_a_step_sends_is_the_one_pinned_and_each_reply_is_billed_and_recorded_once(
    step: str,
) -> None:
    ran = await _run(step, [_Reply(content) for content in _STEPS[step][1]])

    assert ran.failure is None
    assert ran.calls == _CALLS[step]
    assert len(ran.sent) == ran.billed == ran.recorded == len(_CALLS[step])


_EVERY_CALL = [pytest.param(step, at, id=f"{step}-{at}") for step, calls in _CALLS.items() for at in range(len(calls))]


def _cut_failure(call: _Call, cut: str | None) -> tuple[str, str, str | None]:
    """How the step ``call`` belongs to fails when its reply is cut short: its own words, loss and failure step."""
    if call.step == "extract":
        return f"the claim extractor's reply was cut short: {cut}", "cut_short", "extract"
    if call.step == "web":
        return f"a web check's {call.role} reply was cut short: {cut}", "cut_short", None
    # A ground failure is the verification's ground loss, and names no step the criterion was lost at.
    return (
        f"the claim verifier's {call.role} reply was cut short: {cut}",
        "cut_short",
        None if call.step == "ground" else "truth",
    )


@pytest.mark.parametrize(("step", "at"), _EVERY_CALL)
async def test_a_reply_cut_short_is_billed_and_recorded_then_refused_in_its_steps_own_words(step: str, at: int) -> None:
    replies: list[Any] = [_Reply(content) for content in _STEPS[step][1]]
    replies[at] = replace(replies[at], stop_reason="max_tokens")

    ran = await _run(step, replies)

    assert ran.calls == _CALLS[step][: at + 1], "the call cut short is on record, and none is made after it"
    assert len(ran.sent) == ran.billed == ran.recorded == at + 1
    assert ran.failure == _cut_failure(_CALLS[step][at], describe_incomplete_completion(replies[at]))


@pytest.mark.parametrize(("step", "at"), _EVERY_CALL)
async def test_a_reply_no_grade_can_record_is_billed_before_it_is_refused(step: str, at: int) -> None:
    replies: list[Any] = [_Reply(content) for content in _STEPS[step][1]]
    unrecordable = asdict(replies[at])
    # A completion that says nothing of its temperature: a ledger can bill it, and no claim call can record it.
    del unrecordable["temperature"]
    replies[at] = SimpleNamespace(**unrecordable)

    ran = await _run(step, replies)

    assert ran.calls == _CALLS[step][:at], "it is nowhere on record"
    assert (len(ran.sent), ran.billed, ran.recorded) == (at + 1, at + 1, at), "and it was billed"
    assert ran.failure is not None
    # A protocol defect fails the run, except in the ground step, which reads documents that differ by arm.
    ground = _CALLS[step][at].step == "ground"
    assert ran.failure[1:] == ("protocol_defect", None) if ground else ran.failure[0] == "CompletionProtocolDefect"


def test_each_steps_definition_and_the_criterions_fingerprint_are_the_ones_pinned() -> None:
    client = cast(CompletionClient, _FakeRecordingClient([]))

    def pinned(criterion: ClaimCriterion) -> dict[str, str | None]:
        extractor, verifier = criterion_steps(criterion, client)
        web = web_checker(criterion, client)
        return {
            "extraction": extractor.definition,
            "verification": verifier.definition,
            "web": None if web is None else web.definition,
            "fingerprint": criterion_fingerprint(criterion, extractor, verifier),
        }

    assert pinned(_CRITERION) == {
        "extraction": "81649fc5fda1e83a5a06ddb0bec91f9916dfc6feff5843b198e1f35a0f930090",
        "verification": "9ab87a482e7f72b5661c9fddc7983e455b9c4c84ceca220d646309c370fe7d30",
        "web": "5dbd6ea2eb3e1761e50fdaf7abcc11ebd31a921546e6a8b2ca26a4273651e78e",
        "fingerprint": "d42224741923787e58dcefc6ea0887a9cc0fd5c643ecece9ad912174d53ce8aa",
    }
    assert pinned(_PLAIN) == {
        "extraction": "da9c599d47c894e60a4647a1d196201cb48e899e8af6696001a2ee80cad9b047",
        "verification": "72ca69c356822b37f1917b45298aa031ac55f5465780c710013a4cb4f35b89b3",
        "web": None,
        "fingerprint": "d0e7b71bb1af4f92b6c6d66ce8138e288892243d1f866904240b27f3ed1cf169",
    }


def test_each_step_prices_its_calls_as_pinned() -> None:
    """Priced at a dollar for each token a prompt could be, so a ceiling moves with every byte of what it prices."""
    client = cast(CompletionClient, _FakeRecordingClient([]))
    extractor, verifier = criterion_steps(_CRITERION, client)
    web = web_checker(_CRITERION, client)
    assert web is not None
    window = WebWindow(url=_PAGES[0].url, title=_PAGES[0].title, text=_PAGES[0].text)
    stored = StoredCheck(
        place=(2, _CLAIMS[1].start, _CLAIMS[1].end),
        claim=_MILL,
        record=WebCheckRecord(
            claim=1, queries=("mill fire",), urls=(window.url,), windows=(window,), outcome="inconclusive"
        ),
        replayed=False,
    )

    ceilings = {
        "extract": extractor.price_ceiling(_CELL),
        "verify": verifier.price_ceiling(_CELL, key=_KEY, documents=_DOCUMENTS),
        "web": web.price_ceiling(_CELL, query_usd=0.0),
        "web over stored windows": web.stored_ceiling(_CELL, [stored]),
    }
    assert ceilings == {
        "extract": 246957.0,
        "verify": 755155.0,
        "web": 421478.0,
        "web over stored windows": 180601.0,
    }
