"""Checking a nominated claim on the web: the web check of claims grading, part of its truth step.

The truth step decides a world claim against the case's evidence alone (:mod:`~threetears.evals.kernel.claims.verification`).
A claim no case evidence bears on that the judge doubts is *nominated*, by the judge's suspicion: the documents the
candidate was given or fetched never nominate a claim and are never shown here. A criterion whose budget nominates
``uncited`` claims (``WebBudget.nominate``) nominates every other claim no case evidence bears on too, the judge's doubt
or not (``nominated_by`` ``criterion``), and spends its budget on the judge's nominations first. A criterion with a web
budget (:class:`~threetears.evals.schema.models.WebBudget`) checks its nominated claims on the web, and only those, so
the web never overrules case evidence: a claim case evidence supports or contradicts is never searched.

**One check per nominated claim, spread across the cell's units, up to the cell's budget** (:func:`web_order`). For
each, one call writes at most
``max_queries_per_claim`` searches from the claim and its excerpt alone; each search goes to the host's port
(:class:`~threetears.evals.schema.WebSearch`), and the first ``results_per_query`` results of each are read, a page
read once however many searches return it. Code cuts windows from each page, as the verify step cuts passages from a
document (:func:`~threetears.evals.kernel.claims.verification.select_spans`): tiles of ``window_chars``, ranked by the
claim's anchors, at most ``page_chars`` of each page. One more call reads the numbered windows and answers ``true``,
``false`` or ``inconclusive``. A claim past the cell's budget is not checked (``skipped_cap``), and neither is one the
run's cost cap or the cell's deadline leaves unchecked: what was not checked reads ``unverifiable``, never false.

**A decisive answer cites a window it was shown by ids**, under the rule every claim's citation follows
(:func:`~threetears.evals.kernel.claims.verification.check_ids`): each window is shown with its sentences or rows
numbered (``W2.1``, ``W2.2``), and the answer names the ids of every sentence of one window it relies on, as many as it
needs, each written bare or in its brackets as shown (``[W2.1]``). Code checks provenance only: that each id is one of
the windows read for this claim, and that they are of the one window the record keeps as deciding the check. Whether
they state the claim true or false is the grader's judgement, and the words it says it relied on are stored as it gave them, never
checked. What is stored is the ids, each id's span (code-point offsets into the window's text), the window's own text
of them, and the first :data:`~threetears.evals.schema.models.CLAIM_QUOTE_CHARS` characters of that text as the
record's quote, its value span the whole of it, so a build that reads no ids still reads what decided the check. An
answer that fails is asked again alone, naming why, within the step's own repair budget, as each verify step's is. The
prompt asks for the windows and nothing else: what the model remembers never decides a claim.

**What is read is stored, and never searched again.** Each check's searches, every result's address, the windows read
and the deciding quote are one :class:`~threetears.evals.schema.models.WebCheckRecord` on the grade. A grade made
again under today's claim definition from what its cell stored searches nothing either
(:meth:`WebChecker.recheck`): each claim it nominates is read over the windows of the stored check made of a claim
said at the same place, and one with no such check reads ``skipped_cap`` with ``web_unstored``, never searched.
Every call is recorded as a :class:`~threetears.evals.schema.models.ClaimCall` (``web`` for a search's writing and
its reading, ``repair`` for an answer asked again) and folded into the cell's ``judge`` ledger; the searches are billed
by the caller's port.

**Failures are the web step's own, never the criterion's**, as the ground step's are: how many claims the judge
doubts differs by arm, so a failure here must never cost a cell the verdicts case evidence already decided. A reply
cut short, unreadable after its attempts, or past its repairs, the port failing a search (``port_error``) and the
provider failing a call (``provider_error``) stop the step: the claim it struck and every later one within the cell's
budget read ``lost`` and unverifiable, the claims past the budget, which it would never have checked, read
``skipped_cap`` as they do in a step that does not fail, the checks already decided stand, and the loss is the grade's
``web_loss``. "Later" is the step's own order (:func:`web_order`); the grade keeps its records in claim order. A cost-cap refusal of a call
or a search stops it too, as no loss, and so does the criterion's own hold refusing one (``hold_exceeded``): those
claims read ``skipped_cap``, and, within the cell's budget, are stored as cut (``GradedClaim.web_cut``), since a step
that is not cut reaches them where it never reaches one past the budget. A replay's miss and a completion breaking
the protocol fail the run.

Engine-internal: the claims grading of the judge phase builds and calls it, and nothing here is exported.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, Literal

from pydantic import Field

from threetears.evals.kernel.authored import strict_response_format
from threetears.evals.kernel.capped_completion import call_ceiling
from threetears.evals.kernel.claims.call_sink import ClaimCallSink
from threetears.evals.kernel.claims.calls import SHAPE_FAULT, guided, recorded_reply, unreadable_reason
from threetears.evals.kernel.claims.extraction import ExtractedClaim, echo_chars, filler
from threetears.evals.kernel.claims.failures import ClaimGradingFailed
from threetears.evals.kernel.host.apparatus import ApparatusError
from threetears.evals.kernel.claims.verification import (
    CheckedIds,
    Nominator,
    WebGraded,
    anchors_of,
    check_ids,
    cited_words,
    ids_check_definition,
    number_sentences,
    numbered_text,
    select_spans,
)
from threetears.evals.kernel.provider import extract_json
from threetears.evals.kernel.spend import reported_price_source
from threetears.evals.kernel.usage_capture import ExternalRateTable, RoleUsageLedger
from threetears.evals.schema.base import EvalBaseModel, VerbatimText
from threetears.evals.schema.claims import Segment
from threetears.evals.schema.completion import CompletionClient, CompletionProtocolDefect
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.models import (
    CLAIM_QUOTE_CHARS,
    ClaimCall,
    ClaimGrade,
    KnownClaimLoss,
    PageBudget,
    RepairBudget,
    TextSpan,
    WebBudget,
    WebCheckRecord,
    WebWindow,
)
from threetears.evals.schema.web_search import WebPage, WebSearch, WebSearchResult

log = get_logger(__name__)

#: The refusals that stop the web step as a budget does, never as a loss: the run's cost cap, and the criterion's own
#: hold (a call or search that would spend past the ceiling it was priced at). Each leaves its claims ``skipped_cap``.
_BUDGET_STOPS: Final = frozenset({"cost_cap", "hold_exceeded"})

#: How many times one call is asked in full: the first and two more when a finished reply will not parse.
_ATTEMPTS: Final = 3

#: The ledger every web call is billed to: it grades the candidate's output, as a judge does.
_ROLE: Final = "judge"

#: The most characters of a page's title a reading call is shown and the grade stores: what bounds a call's price
#: before the page exists.
_TITLE_CHARS: Final = 200

#: A ref as wide as any a reading call numbers: what a priced prompt prints where a window's ref will stand.
_WIDEST_REF: Final = 999_999_999

_QUERY_SYSTEM: Final = (
    "You write web searches that would find a page stating whether a factual claim is true. You are given the claim "
    "and the words it is said in.\n"
    "- Write at most {most} searches, each a short query a search engine reads, naming the claim's subject and what "
    "it says of it.\n"
    "- Write each search once.\n\n"
    "Answer with JSON only, in the shape the response format states."
)

_VERDICT_RULES: Final = (
    # one line: no placeholder; every rule's line is written here in full
    "Read the claim against the numbered windows of web pages given, and nothing else: not what you remember.\n"
    "- outcome true: a window states this same fact about this same subject.\n"
    "- outcome false: a window states a different value for this same subject and relation.\n"
    "- outcome inconclusive: no window states it, or the windows disagree. Give ids, subject and value as null.\n"
    "- Bind the value to its subject. A window that states a value for a neighbouring subject (another item, edition, "
    "date, person or place) bears on nothing here, even when its value matches the claim's.\n"
    "- An omission contradicts nothing: a window that does not state the claim's fact is no answer.\n"
    "- For true or false, give ids: each sentence or table row of a window is shown on its own line under an id "
    "([W2.1], [W2.2], ...), and its page's title under its .0 id ([W2.0]); give the id of every sentence, row or title "
    "of the one window you rely on, as many as you need, including the one a reference points back to (the sentence "
    'that names who "he", "she" or "the band" is, or the year "that same year" counts from).\n'
    "- Give value: the words of those sentences you relied on for the value at issue; and subject: the words you "
    "relied on for the claim's subject, or null. They are kept as a record of your reading, as you write them.\n"
    "- You decide whether the window states the claim true or false, however it writes the subject or the value "
    "(another language, another date or number format, a nickname, a reference, a value stated relative to another): "
    "no code checks your reading."
)

_VERDICT_SYSTEM: Final = (
    "You check one factual claim against numbered windows cut from web pages.\n\n"
    + _VERDICT_RULES
    + "\n\nAnswer with JSON only, in the shape the response format states."
)

_REPAIR_SYSTEM: Final = (
    "You correct your answer for one claim checked against numbered windows of web pages. You are given the windows, "
    "the claim, your answer and what is wrong with it. Answer again with that fixed.\n\n"
    + _VERDICT_RULES
    + "\n\nAnswer with JSON only, in the shape the response format states."
)

_GUIDANCE_HEADING: Final = "\n\n# Notes on reading claims here\n\n"

_CLAIM_TEMPLATE: Final = 'The claim: {claim}\nIt is said as: "{excerpt}"'

_QUERY_USER_TEMPLATE: Final = "# The claim\n\n{claim}"

#: A window as a call is shown it: its ref, then its page's title under the ``.0`` id and its sentences, each under its id.
_WINDOW_TEMPLATE: Final = "{ref}. A window of a web page{snippet}, its title first:\n{text}"

_SNIPPET_NOTE: Final = " (the search result's snippet only)"

_VERDICT_USER_TEMPLATE: Final = "# Windows\n\n{windows}\n\n# The claim\n\n{claim}"

_AGAIN_TEMPLATE: Final = "{user}\n\n# Your last reply\n\nIt could not be used: {failure}. Answer again, in full."

_REPAIR_TEMPLATE: Final = (
    "# Windows\n\n{windows}\n\n# The claim\n\n{claim}\n\n# Your answer\n\n{answer}\n\n# What is wrong\n\n{failure}"
)

#: Every failure a web call is told, as the templates it is written from: what the judge is shown, so part of the
#: identity. A citation's own failures are :func:`~threetears.evals.kernel.claims.verification.check_ids`'s.
_FAULTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "shape": SHAPE_FAULT,
        "no_queries": "it writes no search; write at least one",
        "too_many": "it writes {count} searches; write at most {most}",
        "blank": "search {place} is blank; each search names what it looks for",
        "twice": "it writes {query!r} more than once; write each search once",
        "no_ref": (
            "its answer {outcome} names no id; a true or false answer cites the ids of the window's sentences it "
            "relies on"
        ),
        "windows": (
            "its answer names ids of more than one window ({refs}); a true or false answer cites the one window that "
            "decides it"
        ),
        "correction": "{failure}; and the last correction could not be used: {why}",
    }
)

_NULLABLE_STRING: Final[dict[str, Any]] = {"anyOf": [{"type": "string"}, {"type": "null"}]}

_VERDICT_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string", "enum": ["true", "false", "inconclusive"]},
        "ids": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
        "subject": _NULLABLE_STRING,
        "value": _NULLABLE_STRING,
    },
}

#: How a cell's web budget is spent across its nominated claims, as the web step's definition states it: what
#: :func:`web_order` does. A change to it is a change to every web criterion's definition.
_ORDER_RULE: Final = (
    "round-robin by unit: each unit (claims outside every unit one group) takes one check per round, its own claims "
    "in claim order, before any takes another; within a round the units go in an order drawn from the cell's claims "
    "as listed; claims already checked count as their unit's turns"
)

#: The second tier of a budget that nominates ``uncited`` claims (``WebBudget.nominate``), as the web step's definition
#: states it beside :data:`_ORDER_RULE`: in a definition only where a criterion opts in, so every other criterion's
#: definition, and fingerprint, stays as it was.
_UNCITED_ORDER_RULE: Final = (
    "the claims the judge doubts take the budget first, in that order; then the claims no case evidence cites that "
    "the judge does not doubt, in that order, every claim the judge doubts counting as its unit's turn"
)


def web_order(
    claims: Sequence[ExtractedClaim],
    candidates: Sequence[int],
    *,
    checked: Sequence[int] = (),
    later: Sequence[int] = (),
) -> list[int]:
    """The order a cell's web budget is spent in: ``candidates`` spread across the cell's units, then ``later``.

    Spending the budget in claim order under-checks a long cell's later units, whose doubted claims then read
    ``skipped_cap``, and so unverifiable, by their place in the output: a per-unit reading would read a floor set by
    how early each arm states its claims. So the budget goes round-robin by unit: every unit holding a candidate takes
    one check before any takes a second, each its own claims in claim order, and claims in segments outside every unit
    are one group of their own that takes its turn as a unit does. Within a round, the units go in an order drawn from
    a digest of the cell's claims as listed (each one's segment, offsets and proposition): when a round cannot reach
    every unit, which ones miss is not their place in the output, and the grade alone reproduces the order, with no
    seed to keep. A cell whose candidates are all in one group (no units, or one) is checked in claim order.

    A budget nominating ``uncited`` claims spends in two tiers: the claims the judge doubts (``candidates``) first,
    then the claims the criterion nominated (``later``), spread the same way, each candidate counting as a turn its
    unit has taken, so the second tier goes first to the units the first reached least.

    :param claims: The cell's claims, as listed.
    :param candidates: The positions of the claims to order, each a claim of ``claims``.
    :param checked: Positions of the cell's claims already checked (a lost step being finished): each counts as a
        turn its unit has taken, so the step goes on spreading where it stopped.
    :param later: Positions of claims to order after every candidate, spread with ``checked`` and ``candidates``
        counted as their units' turns; one that is also a candidate is ordered once, as a candidate.
    :return: ``candidates``, then ``later``, each once, in the order the budget reaches them.
    """
    listed = canonical_digest([[claim.segment, claim.start, claim.end, claim.claim] for claim in claims])

    def turn(unit: int | None) -> str:
        return hashlib.sha256(f"{listed}|{unit}".encode()).hexdigest()

    def spread(positions: Sequence[int], taken: Counter[int | None]) -> list[int]:
        ranked: list[tuple[int, str, int]] = []
        for position in sorted(dict.fromkeys(positions)):
            unit = claims[position].unit
            ranked.append((taken[unit], turn(unit), position))
            taken[unit] += 1
        return [position for _, _, position in sorted(ranked)]

    first = set(candidates)
    taken = Counter(claims[position].unit for position in checked)
    return [*spread(candidates, taken), *spread([position for position in later if position not in first], taken)]


#: A host's search, as the web step calls it: one query in, its results out, billed and bounded by the caller.
type Search = Callable[[str], Awaitable[WebSearchResult]]

#: The unit a search is billed in, as a ``judge`` row of a cell's spend names it (``provider_unit``).
QUERY_UNIT: Final = "query"

#: The price source an answer a port served without a search, reporting no cost, is billed under: nothing, because
#: a query is priced per search sent (``<identity>:not_searched``).
NOT_SEARCHED: Final = "not_searched"


@dataclass(frozen=True)
class SearchBill:
    """One search a claims grade sent to a host's port, as the cell's ``judge`` spend counts it: a call of the port,
    one ``query`` unit when the port searched (none when it answered without a search,
    :attr:`~threetears.evals.schema.WebSearchResult.searched`), and no tokens.

    :ivar provider: The port's identity.
    :ivar cost_usd: What it cost; None when nothing priced it.
    :ivar price_source: Where ``cost_usd`` came from; None with it.
    :ivar searched: Whether the port sent a search to a search engine; True for one that failed or answered nothing,
        which was sent and may have been billed.
    """

    provider: str
    cost_usd: float | None
    price_source: str | None
    searched: bool = True


def query_price(web: WebSearch, rates: ExternalRateTable | None) -> tuple[float | None, str | None]:
    """What one search on ``web`` is admitted at, and billed at when its result reports no cost of its own.

    A rate the run declares for ``(identity, "query")`` wins: it is the operator's, and the spend names it
    configured. Else the port's own ``price_ceiling``, the most a query can cost, named as the port's ceiling, so a
    reader can tell a bound from an observation. Else unpriced: counted, its dollars unknown. What a search's result
    reports it cost wins over both when it is billed (:func:`search_bill`).

    :param web: The web search.
    :param rates: The run's rate table, or ``None``.
    :return: The dollars, or None; and the price source, or None with it.
    :raises ValueError: The port's ceiling is negative or not a finite number.
    """
    identity = web.identity
    rate = None if rates is None else rates.rates.get((identity, QUERY_UNIT))
    if rate is not None:
        return float(rate), reported_price_source(identity, from_rate_table=True)
    ceiling = web.price_ceiling()
    if ceiling is None:
        return None, None
    if isinstance(ceiling, bool) or not isinstance(ceiling, int | float) or not math.isfinite(ceiling) or ceiling < 0:
        raise ValueError(
            f"web search {identity!r} priced a query at {ceiling!r}; a ceiling is a finite amount, 0 or more"
        )
    return float(ceiling), f"{identity}:price_ceiling"


def search_bill(
    web: WebSearch, reported: float | None, price: tuple[float | None, str | None], *, searched: bool
) -> SearchBill:
    """One search as the cell's spend bills it: at what its result reported it cost, else at ``price``; an answer
    the port served without a search reporting no cost is billed nothing, as ``<identity>:not_searched``.

    A query is priced per search sent, so a declared rate or the port's ceiling never prices an answer no search
    stands behind.

    :param web: The web search.
    :param reported: What the result reported the search cost; None when it reported nothing, or none came back.
    :param price: The search's admitted price and its source (:func:`query_price`).
    :param searched: Whether the port sent a search (:attr:`~threetears.evals.schema.WebSearchResult.searched`);
        True for one that failed or answered nothing. Required, so no caller bills an answer with no search as a
        query by leaving it out.
    :return: The bill.
    """
    if reported is not None:
        return SearchBill(
            provider=web.identity,
            cost_usd=reported,
            price_source=reported_price_source(web.identity, from_rate_table=False),
            searched=searched,
        )
    if not searched:
        return SearchBill(
            provider=web.identity, cost_usd=0.0, price_source=f"{web.identity}:{NOT_SEARCHED}", searched=False
        )
    return SearchBill(provider=web.identity, cost_usd=price[0], price_source=price[1])


async def send_search(
    web: WebSearch, query: str, *, criterion: str, bill: Callable[[float | None, bool], None]
) -> WebSearchResult:
    """Send one search to ``web`` once, and bill it, answered or not: a query is priced per query sent.

    The port is never asked twice for one search: a port that retries does so inside its own ``search``.

    :param web: The web search.
    :param query: The search, as the judge wrote it.
    :param criterion: The criterion searching, for a failure's message.
    :param bill: Told, once, what the search reported it cost (None when nothing came back, or it reported nothing)
        and whether the port searched (:attr:`~threetears.evals.schema.WebSearchResult.searched`; True when
        nothing came back, since the search was sent).
    :return: Its result.
    :raises ClaimGradingFailed: The port failed it, or answered with something other than a
        :class:`~threetears.evals.schema.WebSearchResult` (``port_error``): the web step's loss alone.
    :raises ApparatusError: The port could not serve it from its recording (a replay's miss); nothing is billed.
    """
    try:
        result = await web.search(query)
    except ApparatusError:
        raise
    except (
        Exception
    ) as failure:  # prawduct:ok-broad-except — web port boundary; a failed search is the web step's loss alone
        bill(None, True)
        raise ClaimGradingFailed(
            f"the web port {web.identity!r} failed a search for claim criterion {criterion!r}: "
            f"{type(failure).__name__}: {failure}",
            loss="port_error",
        ) from failure
    if not isinstance(result, WebSearchResult):
        bill(None, True)
        raise ClaimGradingFailed(
            f"the web port {web.identity!r} answered a search with {type(result).__name__}, not a WebSearchResult",
            loss="port_error",
        )
    bill(result.usd, bool(result.searched))
    return result


class _Queries(EvalBaseModel):
    queries: list[str]


class _Verdict(EvalBaseModel):
    outcome: Literal["true", "false", "inconclusive"]
    ids: list[str] | None = Field(default=None)
    subject: VerbatimText | None = Field(default=None)
    value: VerbatimText | None = Field(default=None)


@dataclass(frozen=True)
class StoredCheck:
    """One web check a cell's trace stores, with where the claim it checked was said: what a grade made again under
    today's claim definition reads in place of a search (:meth:`WebChecker.recheck`).

    :ivar place: The checked claim's segment and its excerpt's start and end: where the candidate said it.
    :ivar claim: The checked claim's proposition, as listed then.
    :ivar record: The check, with the windows it read.
    :ivar replayed: Whether a recording served the searches its grade read (the grade's ``web_replayed``).
    """

    place: tuple[int, int, int]
    claim: str
    record: WebCheckRecord
    replayed: bool


def stored_checks(grades: Sequence[ClaimGrade]) -> tuple[StoredCheck, ...]:
    """Every web check ``grades`` store, each once: a check of a claim said at one place and stated alike in two grades
    (a grade and the one it replaced) is taken from the first given.

    :param grades: One criterion's stored grades of one cell, newest first, each of the claim evidence the trace
        stores (the caller holds that).
    :return: The checks, in the order given.
    """
    seen: set[tuple[tuple[int, int, int], str]] = set()
    checks: list[StoredCheck] = []
    for grade in grades:
        for record in grade.web:
            checked = grade.claims[record.claim]
            place = (checked.segment, checked.start, checked.end)
            if (place, checked.claim) in seen:
                continue
            seen.add((place, checked.claim))
            checks.append(StoredCheck(place=place, claim=checked.claim, record=record, replayed=grade.web_replayed))
    return tuple(checks)


def _paired(
    claims: Sequence[ExtractedClaim], nominated: Sequence[int], stored: Sequence[StoredCheck]
) -> dict[int, StoredCheck]:
    """Each nominated claim's stored check: one made of a claim said at the same place (its segment, start and end),
    each check read for one claim at most. A check of the same proposition pairs first; the rest pair in claim order.

    :return: claim position -> its stored check, for each nominated claim that has one.
    """
    free = list(stored)
    paired: dict[int, StoredCheck] = {}
    for same_claim in (True, False):
        for position in nominated:
            if position in paired:
                continue
            claim = claims[position]
            place = (claim.segment, claim.start, claim.end)
            match = next(
                (check for check in free if check.place == place and (not same_claim or check.claim == claim.claim)),
                None,
            )
            if match is not None:
                paired[position] = match
                free.remove(match)
    return paired


@dataclass(frozen=True)
class WebCheck:
    """What the web step left for one cell.

    :ivar calls: Every call it made, in order, after the calls before it in the grade.
    :ivar records: One record per claim it checked, in claim order.
    :ivar outcomes: What each nominated claim's check left, by its position, with each deciding call's place in the
        grade's calls: what :func:`~threetears.evals.kernel.claims.verification.graded_claims` reads.
    :ivar loss: Why the step failed, when it did: the claims within the cell's budget it had not decided read
        ``lost``. None when it did not.
    :ivar failure: What failed, named, beside :attr:`loss`; None with it.
    :ivar replayed: Whether a search it read answered from a recording.
    :ivar made: The claims it set out to check, in the order it checked them (:func:`web_order`'s spread): what a
        caller dropping checks after the step drops last-made first, so no unit loses its checks by its place. Empty
        where the step made none in an order of its own, and a record's place in it is then its claim's.
    """

    calls: tuple[ClaimCall, ...]
    records: tuple[WebCheckRecord, ...]
    outcomes: Mapping[int, WebGraded]
    loss: KnownClaimLoss | None = None
    failure: str | None = None
    replayed: bool = False
    made: tuple[int, ...] = ()


def web_definition(budget: WebBudget, repairs: RepairBudget, guidance: str) -> str:
    """A digest of everything that shapes a web check's verdict: the prompts with the host's guidance, the reply
    schemas, the templates, the failures it names, the citation rule, the quote cap, the budget, the repair budget, the
    attempts, the title cap, and the order the budget is spent in (:func:`web_order`), with its second tier only where
    the budget nominates ``uncited`` claims. No client is read, so a criterion's fingerprint states it from the
    criterion alone.

    :param budget: The criterion's web budget.
    :param repairs: Its repair budget, which the web step holds on its own.
    :param guidance: The host's notes, appended to every prompt.
    :return: A sha256 hex digest.
    """
    checker = _Prompts(budget=budget, guidance=guidance)
    return canonical_digest(
        {
            "query_system": checker.query_system,
            "verdict_system": checker.verdict_system,
            "repair_system": checker.repair_system,
            "templates": [
                _CLAIM_TEMPLATE,
                _QUERY_USER_TEMPLATE,
                _WINDOW_TEMPLATE,
                _SNIPPET_NOTE,
                _VERDICT_USER_TEMPLATE,
                _AGAIN_TEMPLATE,
                _REPAIR_TEMPLATE,
            ],
            "schemas": [_query_format(), _verdict_format(), _repair_format()],
            "faults": dict(_FAULTS),
            "citations": ids_check_definition(),
            "quote_chars": CLAIM_QUOTE_CHARS,
            "budget": budget.model_dump(mode="json"),
            "repairs": repairs.model_dump(mode="json"),
            "attempts": _ATTEMPTS,
            "title_chars": _TITLE_CHARS,
            "order": _ORDER_RULE if budget.nominate == "doubted" else f"{_ORDER_RULE}; {_UNCITED_ORDER_RULE}",
        }
    )


@dataclass(frozen=True)
class _Prompts:
    """The system prompts one criterion's web step sends, its guidance appended."""

    budget: WebBudget
    guidance: str

    def _with_guidance(self, prompt: str) -> str:
        return guided(prompt, heading=_GUIDANCE_HEADING, guidance=self.guidance)

    @property
    def query_system(self) -> str:
        return self._with_guidance(_QUERY_SYSTEM.format(most=self.budget.max_queries_per_claim))

    @property
    def verdict_system(self) -> str:
        return self._with_guidance(_VERDICT_SYSTEM)

    @property
    def repair_system(self) -> str:
        return self._with_guidance(_REPAIR_SYSTEM)


def _query_format() -> dict[str, Any]:
    schema = {"type": "object", "properties": {"queries": {"type": "array", "items": {"type": "string"}}}}
    return strict_response_format("claim_web_queries", schema)


def _verdict_format() -> dict[str, Any]:
    return strict_response_format("claim_web_verdict", _VERDICT_SCHEMA)


def _repair_format() -> dict[str, Any]:
    return strict_response_format("claim_web_repair", _VERDICT_SCHEMA)


@dataclass
class _Budget:
    """The web step's repair budget as one cell spends it, and whether a search it read was replayed."""

    left: int
    replayed: bool = False


@dataclass(frozen=True)
class _Stopped:
    """What stopped a web step: the claims it left, each ``skipped_cap`` or ``lost``, and the failure that lost them."""

    outcomes: Mapping[int, WebGraded]
    failed: ClaimGradingFailed | None = None


@dataclass(frozen=True)
class WebChecker:
    """The web step of one criterion: it checks the claims the judge nominated, on the web, within the cell's budget.

    :ivar client: The judge's completion client, which names its model.
    :ivar budget: The criterion's web budget.
    :ivar repairs: Its repair budget, held by this step on its own.
    :ivar guidance: The host's notes on reading claims in its domain, appended to every prompt.
    :ivar sink: Where each call is also written as it returns, with the failure it named to the model, for a caller
        that keeps the calls of a step that failed (:class:`~threetears.evals.kernel.claims.call_sink.ClaimCallSink`);
        None writes none.
    """

    client: CompletionClient
    budget: WebBudget
    repairs: RepairBudget
    guidance: str = ""
    sink: ClaimCallSink | None = field(default=None, compare=False, repr=False)
    _prompts: _Prompts = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_prompts", _Prompts(budget=self.budget, guidance=self.guidance))

    @property
    def definition(self) -> str:
        """:func:`web_definition` of this step's budget, repairs and guidance."""
        return web_definition(self.budget, self.repairs, self.guidance)

    def price_ceiling(self, segments: Sequence[Segment], *, query_usd: float | None) -> float | None:
        """The most the web step can cost a cell whose text is ``segments``, before any claim is listed.

        Per claim checked, up to ``max_checked_per_cell``: the call writing its searches, each asked up to its
        attempts; ``max_queries_per_claim`` searches at ``query_usd``; and the reading call, up to its attempts, over
        the most windows the budget lets it read with their headings and each sentence's id. Then the most answers the repair budget lets
        the step ask again, each over the same windows. A claim's text is bounded by the echo allowance of the
        longest segment (:func:`~threetears.evals.kernel.claims.extraction.echo_chars`).

        The pages are not fetched yet, so their text is priced at four bytes a character, the most UTF-8 takes. Text a
        normalising tokenizer reads wider than that (U+FDFA is 33 bytes once normalised) can come to more than this
        ceiling. It is never spent past: the call that would pass the hold set at it is refused (``hold_exceeded``),
        which stops the step as a budget does, leaving the claim it struck and every later one ``skipped_cap``. Pricing
        every page at the widest character there is would refuse ordinary pages' cells for room they never use.

        :param segments: The cell's segments.
        :param query_usd: What one search costs, at most; None when it cannot be said.
        :return: The ceiling in dollars, or None when a search or a call cannot be priced.
        """
        if query_usd is None:
            return None
        budget = self.budget
        longest = max((segment.text for segment in segments), key=len, default="")
        claim = filler(echo_chars(longest))
        echo = filler(echo_chars())
        pages = budget.max_queries_per_claim * budget.results_per_query
        per_page = budget.page_chars // budget.window_chars + 1
        heading = _WINDOW_TEMPLATE.format(
            ref=f"W{_WIDEST_REF}",
            snippet=_SNIPPET_NOTE,
            text=numbered_text(f"W{_WIDEST_REF}", "", title=filler(_TITLE_CHARS)),
        )
        # Each sentence or row of a window takes a line under its id. A sentence holds at least one character and,
        # but for a window's last, the break after it, so a page's windows hold at most one per two characters read
        # and one more per window. Each line's id is no wider than the last window's ref and the last place a page
        # can number, measured as numbered_text writes one (``[W12.1] .``: its place widened, its text and the
        # newline before the next line counted in its stead).
        places = budget.page_chars // 2 + per_page
        line = numbered_text(f"W{pages * per_page}", ".")
        prefix = len(line.encode("utf-8")) - len("1.") + len(str(places)) + 1
        numbering = places * prefix
        windows = "x" * (pages * (4 * budget.page_chars + per_page * (len(heading.encode("utf-8")) + 2) + numbering))
        query = call_ceiling(
            self.client,
            system=self._prompts.query_system,
            user=_AGAIN_TEMPLATE.format(user=_QUERY_USER_TEMPLATE.format(claim=claim), failure=echo),
            response_format=_query_format(),
            attempts=_ATTEMPTS,
        )
        verdict = call_ceiling(
            self.client,
            system=self._prompts.verdict_system,
            user=_AGAIN_TEMPLATE.format(user=_VERDICT_USER_TEMPLATE.format(windows=windows, claim=claim), failure=echo),
            response_format=_verdict_format(),
            attempts=_ATTEMPTS,
        )
        repair = call_ceiling(
            self.client,
            system=self._prompts.repair_system,
            user=_REPAIR_TEMPLATE.format(windows=windows, claim=claim, answer=echo, failure=echo),
            response_format=_repair_format(),
        )
        if query is None or verdict is None or repair is None:
            return None
        per_claim = query + budget.max_queries_per_claim * query_usd + verdict
        return budget.max_checked_per_cell * per_claim + self.repairs.max_items_per_cell * repair

    def stored_ceiling(self, segments: Sequence[Segment], stored: Sequence[StoredCheck]) -> float | None:
        """The most :meth:`recheck` can cost a cell whose text is ``segments``, over its ``stored`` checks, priced on
        the windows they stored: no search and no call writing one is made.

        Each stored check is read at most once, and no more than ``max_checked_per_cell`` are, so the reading calls
        are at most that many of the dearest, each over its own check's windows numbered exactly as a call is shown
        them, up to its attempts; then the most answers the repair budget lets the step ask again, each at the
        dearest repair over any check's windows. A check that read no window costs nothing. A claim's text is
        bounded as :meth:`price_ceiling` bounds it.

        :param segments: The cell's segments.
        :param stored: The checks its trace stores (:func:`stored_checks`).
        :return: The ceiling in dollars (0 when no stored check read a window), or None when a call cannot be priced.
        """
        read = [check.record.windows for check in stored if check.record.windows]
        if not read:
            return 0.0
        longest = max((segment.text for segment in segments), key=len, default="")
        claim = filler(echo_chars(longest))
        echo = filler(echo_chars())
        verdicts: list[float] = []
        repairs: list[float] = []
        for windows in read:
            numbered = _numbered(_shown(windows))
            verdict = call_ceiling(
                self.client,
                system=self._prompts.verdict_system,
                user=_AGAIN_TEMPLATE.format(
                    user=_VERDICT_USER_TEMPLATE.format(windows=numbered, claim=claim), failure=echo
                ),
                response_format=_verdict_format(),
                attempts=_ATTEMPTS,
            )
            repair = call_ceiling(
                self.client,
                system=self._prompts.repair_system,
                user=_REPAIR_TEMPLATE.format(windows=numbered, claim=claim, answer=echo, failure=echo),
                response_format=_repair_format(),
            )
            if verdict is None or repair is None:
                return None
            verdicts.append(verdict)
            repairs.append(repair)
        dearest = sorted(verdicts, reverse=True)[: self.budget.max_checked_per_cell]
        return math.fsum(dearest) + self.repairs.max_items_per_cell * max(repairs)

    def _tiers(self, nominated: Mapping[int, Nominator]) -> tuple[list[int], list[int]]:
        """The judge's nominations and the criterion's, each in claim order.

        :raises ValueError: The criterion nominates a claim, and the budget nominates only doubted claims.
        """
        criterion = sorted(position for position, by in nominated.items() if by == "criterion")
        if criterion and self.budget.nominate != "uncited":
            raise ValueError(
                f"claims {criterion} are named as the criterion's nominations, and its web budget nominates "
                "only claims the judge doubts"
            )
        return sorted(position for position, by in nominated.items() if by == "judge"), criterion

    def unreached(self, claims: Sequence[ExtractedClaim], nominated: Mapping[int, Nominator]) -> dict[int, WebGraded]:
        """What a web step that never ran leaves each nominated claim, for a cell whose deadline strikes before or
        during it: every one ``skipped_cap``, those :meth:`check` would have reached within the cell's budget cut
        (:attr:`WebGraded.cut`) and the rest past it.

        :param claims: The cell's claims, as listed.
        :param nominated: The claims nominated, by position, with who nominated each, as :meth:`check` reads them.
        :return: Each nominated claim's outcome.
        """
        doubted, uncited = self._tiers(nominated)
        budgeted = set(web_order(tuple(claims), doubted, later=uncited)[: self.budget.max_checked_per_cell])
        return {position: WebGraded("skipped_cap", cut=position in budgeted) for position in nominated}

    async def check(
        self,
        claims: Sequence[ExtractedClaim],
        nominated: Mapping[int, Nominator],
        *,
        search: Search,
        ledger: RoleUsageLedger,
        calls_before: int,
        checked: Sequence[int] = (),
        repairs_spent: int = 0,
    ) -> WebCheck:
        """Check the nominated claims on the web within the cell's budget, spread across its units (:func:`web_order`):
        the judge's nominations first, then the criterion's.

        Up to ``max_checked_per_cell`` are checked, in the spread order; the rest read ``skipped_cap``. The checks are
        made in that order, so a budget refusing one mid-way still leaves those made spread; the records are returned
        in claim order. A web step a stored grade lost is finished by calling this again over the claims it left
        ``lost``, with what it had already spent of the cell's budgets, so the claims it checked are never searched
        again, the cell's bounds hold across both, and the spread goes on where it stopped.

        :param claims: The cell's claims, as listed.
        :param nominated: The claims nominated, each a world claim that restates nothing, by position, with who
            nominated it (:func:`~threetears.evals.kernel.claims.verification.nominations`): ``judge``, checked first,
            or ``criterion`` (a budget nominating ``uncited`` claims), checked after every claim the judge nominated,
            which count as their units' turns.
        :param search: The host's search, billed and bounded by the caller.
        :param ledger: The cell's ``judge`` ledger.
        :param calls_before: How many of the grade's calls precede this step's, so each deciding call is a place in
            the grade's calls.
        :param checked: The positions of the cell's claims already checked, which count against
            ``max_checked_per_cell`` and as their units' turns.
        :param repairs_spent: How many answers the step already asked again, which count against its repair budget.
        :return: The calls, the records and each nominated claim's outcome, with the step's loss if it failed.
            **Every way the step fails is its own loss, never the criterion's**, as the ground step's is: a reply cut
            short (``cut_short``), unreadable after its attempts (``unreadable``), an answer still failing within the
            repair budget (``repair_budget_spent``), the port failing a search (``port_error``, raised by ``search``)
            and the provider failing a call (``provider_error``). The claim it struck and every one after it in the
            step's order within the cell's budget read ``lost``, and the claims past the budget ``skipped_cap``, as
            they would had it not failed; the checks already decided stand, and so does every verdict case evidence decided, since how
            many claims the judge doubts differs by arm and must not decide whether a cell keeps its truth reading. A
            budget's refusal, the run's cost cap (``cost_cap``) or the criterion's own hold (``hold_exceeded``), is no
            loss: the claim it struck and every one after it within the cell's budget read ``skipped_cap`` and cut
            (:attr:`WebGraded.cut`), counted under ``web_skipped``.
        :raises ValueError: ``ledger`` is not the ``judge`` role's, a nominated position is no world claim that
            restates nothing, or the criterion nominates a claim under a budget that nominates only doubted claims.
        :raises ApparatusError: The rig could not serve a call or a search (a replay's miss), which fails the run.
        :raises CompletionProtocolDefect: A web call's completion breaks the protocol, which fails the run.
        """
        if ledger.role != _ROLE:
            raise ValueError(
                f"a web check's calls are billed to the {_ROLE!r} role, and the ledger is {ledger.role!r}'s"
            )
        cell = tuple(claims)
        # prose-canary: allow — `scope` is the closed Literal world/session the extractor checked, not free text
        stray = [p for p in nominated if p >= len(cell) or cell[p].scope != "world" or cell[p].restates is not None]
        if stray:
            raise ValueError(
                f"claims {stray} are nominated for the web check, and are no world claims that restate nothing"
            )
        calls: list[ClaimCall] = []
        if repairs_spent < 0:
            raise ValueError(f"a web step resumes after {repairs_spent} repairs, which is below 0")
        if stray := sorted(p for p in checked if p >= len(cell)):
            raise ValueError(f"claims {stray} are named as already checked, and the cell lists {len(cell)} claims")
        repairs = _Budget(left=max(self.repairs.max_items_per_cell - repairs_spent, 0))
        doubted, uncited = self._tiers(nominated)
        budgeted = web_order(cell, doubted, checked=checked, later=uncited)[
            : max(self.budget.max_checked_per_cell - len(checked), 0)
        ]

        async def one(position: int) -> tuple[WebCheckRecord, int | None]:
            return await self._check_one(position, cell[position], search, calls, ledger, repairs)

        records, decided, lost = await self._each(budgeted, one)
        outcomes = {
            position: WebGraded(record.outcome, None if call is None else calls_before + call)
            for position, (record, call) in decided.items()
        }
        # What stopped the step leaves the budgeted claims it had not decided (lost, or skipped by a budget's refusal);
        # a claim past the cell's budget is unchecked whether or not the step failed, as recheck reads it.
        outcomes.update(lost.outcomes)
        outcomes.update({position: WebGraded("skipped_cap") for position in nominated if position not in outcomes})
        return WebCheck(
            calls=tuple(calls),
            records=tuple(sorted(records, key=lambda record: record.claim)),
            outcomes=outcomes,
            loss=None if lost.failed is None else lost.failed.loss,
            failure=None if lost.failed is None else str(lost.failed),
            replayed=repairs.replayed,
            made=tuple(budgeted),
        )

    async def recheck(
        self,
        claims: Sequence[ExtractedClaim],
        nominated: Mapping[int, Nominator],
        stored: Sequence[StoredCheck],
        *,
        ledger: RoleUsageLedger,
        calls_before: int,
    ) -> WebCheck:
        """Check each nominated claim over the web evidence its cell stored, and search nothing: the web step of a
        grade made again under today's claim definition, from what the cell stored alone.

        Each nominated claim is paired with the stored check made of a claim said at its place (:func:`_paired`), and
        its verdict is asked over that check's windows, as :meth:`check` asks it over windows it read, under the
        step's own repair budget; the new record keeps the stored check's searches, addresses and windows, and, where
        the stored check was made of another proposition, names it (``searched_for``). Every verdict so rests on the
        original run's searches and windows, cut for the wording then: nothing is searched for today's. A stored
        check that read no window stands, inconclusive, with no call. Claims are read in the order the budget is spent in
        live (:func:`web_order`, the judge's nominations before the criterion's) up to ``max_checked_per_cell``; a
        paired claim past it reads ``skipped_cap``, as one past the budget does live. A
        nominated claim with no stored check at its place is never searched: it reads ``skipped_unstored`` (stored as
        ``skipped_cap`` with ``web_unstored``) and unverifiable, and costs no budget. Every failure is the step's own,
        as :meth:`check` reads it.

        :param claims: The cell's claims, as listed now.
        :param nominated: The claims nominated, by position, with who nominated each, as :meth:`check` reads them.
        :param stored: The web checks the cell's trace stores (:func:`stored_checks`).
        :param ledger: The cell's ``judge`` ledger.
        :param calls_before: How many of the grade's calls precede this step's.
        :return: The calls, the records and each nominated claim's outcome, with the step's loss if it failed;
            ``replayed`` where a check it read was served by a recording.
        :raises ValueError: ``ledger`` is not the ``judge`` role's, a nominated position is no world claim that
            restates nothing, or the criterion nominates a claim under a budget that nominates only doubted claims.
        :raises ApparatusError: The rig could not serve a call (a replay's miss).
        :raises CompletionProtocolDefect: A web call's completion breaks the protocol.
        """
        if ledger.role != _ROLE:
            raise ValueError(
                f"a web check's calls are billed to the {_ROLE!r} role, and the ledger is {ledger.role!r}'s"
            )
        cell = tuple(claims)
        # prose-canary: allow — `scope` is the closed Literal world/session the extractor checked, not free text
        stray = [p for p in nominated if p >= len(cell) or cell[p].scope != "world" or cell[p].restates is not None]
        if stray:
            raise ValueError(
                f"claims {stray} are nominated for the web check, and are no world claims that restate nothing"
            )
        paired = _paired(cell, sorted(nominated), stored)
        doubted, uncited = self._tiers(nominated)
        order = web_order(
            cell,
            [position for position in doubted if position in paired],
            later=[position for position in uncited if position in paired],
        )
        budgeted = order[: self.budget.max_checked_per_cell]
        calls: list[ClaimCall] = []
        repairs = _Budget(left=self.repairs.max_items_per_cell)

        async def one(position: int) -> tuple[WebCheckRecord, int | None]:
            check = paired[position]
            record = check.record
            # The stored check's searches were written for, and its windows cut by, the claim it was made of: where that
            # is another proposition, the new record names it, so it never reads as searched for this claim.
            other = None if check.claim == cell[position].claim else check.claim
            if not record.windows:
                return WebCheckRecord(
                    claim=position,
                    queries=record.queries,
                    urls=record.urls,
                    outcome="inconclusive",
                    searched_for=other,
                ), None
            stated = _CLAIM_TEMPLATE.format(claim=cell[position].claim, excerpt=cell[position].excerpt)
            decided, call = await self._decide(
                position, stated, record.queries, record.urls, record.windows, calls, ledger, repairs
            )
            return decided.model_copy(update={"searched_for": other}), call

        records, decided, lost = await self._each(budgeted, one)
        outcomes = {
            position: WebGraded(record.outcome, None if call is None else calls_before + call)
            for position, (record, call) in decided.items()
        }
        outcomes.update(lost.outcomes)
        outcomes.update({position: WebGraded("skipped_cap") for position in order[len(budgeted) :]})
        outcomes.update({position: WebGraded("skipped_unstored") for position in nominated if position not in paired})
        return WebCheck(
            calls=tuple(calls),
            records=tuple(sorted(records, key=lambda record: record.claim)),
            outcomes=outcomes,
            loss=None if lost.failed is None else lost.failed.loss,
            failure=None if lost.failed is None else str(lost.failed),
            replayed=any(paired[position].replayed for position in decided),
            made=tuple(budgeted),
        )

    async def reread(
        self,
        claims: Sequence[ExtractedClaim],
        records: Sequence[WebCheckRecord],
        *,
        ledger: RoleUsageLedger,
        calls_before: int,
    ) -> WebCheck:
        """Ask each stored check's verdict again over the windows it stored, and search nothing.

        What a repeat of a grade and a second judge read of the web step: the searches a check wrote and the pages
        they found are the first grade's, kept as its record, so only the reading of them is measured again. Each
        record is read again in claim order, under the step's own repair budget, held afresh as a new reading of
        the cell: a record whose search read no window stands as it is, inconclusive, with no call. Every failure is
        the step's own, as :meth:`check` reads it, and a budget's refusal leaves the claims it struck
        ``skipped_cap``. No record counts against ``max_checked_per_cell``: each is a check already made.

        :param claims: The cell's claims, as the grade stores them.
        :param records: The stored checks to read again, each of a claim that restates nothing.
        :param ledger: The repeat's ``judge`` ledger.
        :param calls_before: How many of the repeat's calls precede this step's.
        :return: The calls, one new record per stored one read (its searches, urls and windows the stored record's),
            and each claim's outcome. ``replayed`` is False: nothing was searched.
        :raises ValueError: ``ledger`` is not the ``judge`` role's, or a record is of no claim that restates nothing.
        :raises ApparatusError: The rig could not serve a call (a replay's miss).
        :raises CompletionProtocolDefect: A web call's completion breaks the protocol.
        """
        if ledger.role != _ROLE:
            raise ValueError(
                f"a web check's calls are billed to the {_ROLE!r} role, and the ledger is {ledger.role!r}'s"
            )
        cell = tuple(claims)
        stored = {record.claim: record for record in records}
        if stray := sorted(p for p in stored if p >= len(cell) or cell[p].restates is not None):
            raise ValueError(f"stored web checks of claims {stray} are of no claim that restates nothing")
        calls: list[ClaimCall] = []
        repairs = _Budget(left=self.repairs.max_items_per_cell)

        async def one(position: int) -> tuple[WebCheckRecord, int | None]:
            record = stored[position]
            if not record.windows:
                return record, None
            stated = _CLAIM_TEMPLATE.format(claim=cell[position].claim, excerpt=cell[position].excerpt)
            return await self._decide(
                position, stated, record.queries, record.urls, record.windows, calls, ledger, repairs
            )

        kept, decided, lost = await self._each(sorted(stored), one)
        outcomes = {
            position: WebGraded(record.outcome, None if call is None else calls_before + call)
            for position, (record, call) in decided.items()
        }
        outcomes.update(lost.outcomes)
        return WebCheck(
            calls=tuple(calls),
            records=tuple(kept),
            outcomes=outcomes,
            loss=None if lost.failed is None else lost.failed.loss,
            failure=None if lost.failed is None else str(lost.failed),
        )

    async def _each(
        self,
        order: Sequence[int],
        one: Callable[[int], Awaitable[tuple[WebCheckRecord, int | None]]],
    ) -> tuple[list[WebCheckRecord], dict[int, tuple[WebCheckRecord, int | None]], _Stopped]:
        """Check each claim of ``order`` in turn, stopping at the first failure or budget refusal.

        :return: The records made, each decided claim's record and deciding call (its place among the step's calls),
            and what stopped the step: the claims it left, each ``skipped_cap`` and cut (a budget's refusal) or ``lost``,
            with the failure where one was lost.
        """
        records: list[WebCheckRecord] = []
        decided: dict[int, tuple[WebCheckRecord, int | None]] = {}
        for at, position in enumerate(order):
            try:
                record, call = await one(position)
            except ClaimGradingFailed as failed:
                # Recorded, never swallowed: the claim it struck and every later one read what stopped the step.
                if failed.loss in _BUDGET_STOPS:
                    return records, decided, _Stopped(dict.fromkeys(order[at:], WebGraded("skipped_cap", cut=True)))
                lost = failed
            except ApparatusError:
                # A replay's miss is no grading outcome: it fails the run, naming the call or search.
                raise
            except CompletionProtocolDefect:
                # A completion breaking the protocol is the host's defect, which fails the run as a truth call's does.
                raise
            except Exception as failure:  # prawduct:ok-broad-except — provider boundary; a web call's failure is the web step's loss alone
                contain(failure, log=log, what="a claim criterion's web call failed", level="error")
                lost = ClaimGradingFailed(
                    f"a web call failed: {type(failure).__name__}: {failure}", loss="provider_error"
                )
            else:
                records.append(record)
                decided[position] = (record, call)
                continue
            return records, decided, _Stopped({later: WebGraded("lost") for later in order[at:]}, lost)
        return records, decided, _Stopped({})

    async def _check_one(
        self,
        position: int,
        claim: ExtractedClaim,
        search: Search,
        calls: list[ClaimCall],
        ledger: RoleUsageLedger,
        repairs: _Budget,
    ) -> tuple[WebCheckRecord, int | None]:
        """One claim's check: its searches, the windows read, and the answer that decided it with its call (None
        where no window was read, and nothing was asked)."""
        stated = _CLAIM_TEMPLATE.format(claim=claim.claim, excerpt=claim.excerpt)
        queries = await self._queries(stated, calls, ledger)
        urls: list[str] = []
        pages: list[WebPage] = []
        read: set[str] = set()
        for query in queries:
            result = await search(query)
            repairs.replayed = repairs.replayed or result.replayed
            for page in result.pages[: self.budget.results_per_query]:
                urls.append(page.url)
                if page.url not in read and page.text.strip():
                    read.add(page.url)
                    pages.append(page)
        windows = self._windows(pages, anchors_of([claim.claim, claim.excerpt]))
        if not windows:
            return WebCheckRecord(claim=position, queries=queries, urls=tuple(urls), outcome="inconclusive"), None
        return await self._decide(position, stated, queries, tuple(urls), windows, calls, ledger, repairs)

    async def _decide(
        self,
        position: int,
        stated: str,
        queries: tuple[str, ...],
        urls: tuple[str, ...],
        windows: tuple[WebWindow, ...],
        calls: list[ClaimCall],
        ledger: RoleUsageLedger,
        repairs: _Budget,
    ) -> tuple[WebCheckRecord, int]:
        """One claim's reading of its windows: the answer, repaired within the budget, its record and its call.

        :raises ClaimGradingFailed: A reply was cut short or unreadable, or the answer still failed past the budget.
        """
        shown = _shown(windows)
        numbered = _numbered(shown)
        answer, call = await self._verdict(numbered, stated, calls, ledger)
        decided, fault = _checked(answer, shown)
        for _round in range(self.repairs.rounds):
            if fault is None:
                break
            if repairs.left < 1:
                break
            repairs.left -= 1
            content, repaired = await self._complete(
                role="repair",
                system=self._prompts.repair_system,
                user=_REPAIR_TEMPLATE.format(
                    windows=numbered,
                    claim=stated,
                    answer=json.dumps(answer.model_dump(mode="json"), ensure_ascii=False),
                    failure=fault,
                ),
                response_format=_repair_format(),
                calls=calls,
                ledger=ledger,
                reason=fault,
            )
            try:
                again = _Verdict.model_validate(extract_json(content))
            except ValueError as refused:
                fault = _FAULTS["correction"].format(failure=fault, why=unreadable_reason(refused))
                continue
            answer, call = again, repaired
            decided, fault = _checked(answer, shown)
        if fault is not None:
            raise ClaimGradingFailed(
                f"the web check of claim {position} could not be repaired within the step's repair budget: {fault}",
                loss="repair_budget_spent",
            )
        assert decided is not None
        if decided.cited is None:
            return WebCheckRecord(
                claim=position, queries=queries, urls=urls, windows=windows, outcome=answer.outcome
            ), call
        cited = decided.cited
        # The quote a build that reads no ids reads: the cited text's first characters, its value span the whole of
        # it, since code places no word in it.
        quote = cited.text[:CLAIM_QUOTE_CHARS]
        record = WebCheckRecord(
            claim=position,
            queries=queries,
            urls=urls,
            windows=windows,
            outcome=answer.outcome,
            deciding_url=shown[cited.ref].url,
            quote=quote,
            value_span=TextSpan(start=0, end=len(quote)),
            **cited_words(cited, value=answer.value, subject=answer.subject),
        )
        return record, call

    def _windows(self, pages: Sequence[WebPage], anchors: frozenset[str]) -> tuple[WebWindow, ...]:
        """The windows read of ``pages``: at most ``page_chars`` of each, in tiles of ``window_chars`` ranked by the
        claim's anchors, adjacent tiles joined, in page order and, within a page, by offset."""
        budget = self.budget
        reading = PageBudget(
            per_document_chars=budget.page_chars, total_chars=budget.page_chars, window_chars=budget.window_chars
        )
        windows: list[WebWindow] = []
        for page in pages:
            (spans,) = select_spans([page.text], anchors, reading)
            windows.extend(
                WebWindow(
                    url=page.url,
                    title=page.title[:_TITLE_CHARS],
                    text=page.text[start:end],
                    snippet_only=page.snippet_only,
                )
                for start, end in spans
                if page.text[start:end].strip()
            )
        return tuple(windows)

    async def _complete(
        self,
        *,
        role: Literal["web", "repair"],
        system: str,
        user: str,
        response_format: dict[str, Any],
        calls: list[ClaimCall],
        ledger: RoleUsageLedger,
        reason: str | None = None,
    ) -> tuple[str, int]:
        """One billed and recorded call's finished reply, and its place among the step's calls.

        :param reason: The failure the call names to the model, for a call that asks again; None for a first ask.
        :raises ClaimGradingFailed: The reply was cut short.
        """
        return await recorded_reply(
            self.client,
            role=role,
            step="web",
            system=system,
            user=user,
            response_format=response_format,
            ledger=ledger,
            calls=calls,
            sink=self.sink,
            reason=reason,
            named=f"a web check's {role} reply",
            # A web step's failure is its own, never the criterion's.
            failure_step=None,
        )

    async def _queries(self, stated: str, calls: list[ClaimCall], ledger: RoleUsageLedger) -> tuple[str, ...]:
        """The searches written for one claim, asked again in full, naming why, while a reply is not usable.

        :raises ClaimGradingFailed: A reply was cut short, or none of the attempts' replies could be used.
        """
        first = _QUERY_USER_TEMPLATE.format(claim=stated)
        user = first
        refused: ValueError | None = None
        for _attempt in range(_ATTEMPTS):
            content, _ = await self._complete(
                role="web",
                system=self._prompts.query_system,
                user=user,
                response_format=_query_format(),
                calls=calls,
                ledger=ledger,
                reason=None if refused is None else unreadable_reason(refused),
            )
            try:
                return self._read_queries(content)
            except ValueError as unusable:
                refused = unusable
                user = _AGAIN_TEMPLATE.format(user=first, failure=unreadable_reason(unusable))
        raise ClaimGradingFailed(
            f"a web check's searches could not be read in {_ATTEMPTS} attempts", loss="unreadable"
        ) from refused

    def _read_queries(self, content: str) -> tuple[str, ...]:
        """:raises ValueError: The reply is not the shape, or its searches are none, too many, blank or repeated."""
        queries = [query.strip() for query in _Queries.model_validate(extract_json(content)).queries]
        most = self.budget.max_queries_per_claim
        if not queries:
            raise ValueError(_FAULTS["no_queries"])
        if len(queries) > most:
            raise ValueError(_FAULTS["too_many"].format(count=len(queries), most=most))
        if blank := [place for place, query in enumerate(queries) if not query]:
            raise ValueError(_FAULTS["blank"].format(place=blank[0]))
        if twice := [query for query in queries if queries.count(query) > 1]:
            raise ValueError(_FAULTS["twice"].format(query=twice[0]))
        return tuple(queries)

    async def _verdict(
        self, numbered: str, stated: str, calls: list[ClaimCall], ledger: RoleUsageLedger
    ) -> tuple[_Verdict, int]:
        """The reading call's answer and its place, asked again in full while a reply will not parse.

        :raises ClaimGradingFailed: A reply was cut short, or none of the attempts' replies parsed.
        """
        first = _VERDICT_USER_TEMPLATE.format(windows=numbered, claim=stated)
        user = first
        refused: ValueError | None = None
        for _attempt in range(_ATTEMPTS):
            content, call = await self._complete(
                role="web",
                system=self._prompts.verdict_system,
                user=user,
                response_format=_verdict_format(),
                calls=calls,
                ledger=ledger,
                reason=None if refused is None else unreadable_reason(refused),
            )
            try:
                return _Verdict.model_validate(extract_json(content)), call
            except ValueError as unusable:
                refused = unusable
                user = _AGAIN_TEMPLATE.format(user=first, failure=unreadable_reason(unusable))
        raise ClaimGradingFailed(
            f"a web check's reading could not be read in {_ATTEMPTS} attempts", loss="unreadable"
        ) from refused


def _shown(windows: Sequence[WebWindow]) -> dict[str, WebWindow]:
    """One check's windows under the refs a reading call shows them by: ``W1``, ``W2``, ..."""
    return {f"W{at}": window for at, window in enumerate(windows, start=1)}


def _numbered(shown: Mapping[str, WebWindow]) -> str:
    """One check's windows as a reading call is shown them: each under its ref, its title first, every sentence or
    row on its own line under its id."""
    return "\n\n".join(
        _WINDOW_TEMPLATE.format(
            ref=ref,
            snippet=_SNIPPET_NOTE if window.snippet_only else "",
            text=numbered_text(ref, window.text, title=window.title or window.url),
        )
        for ref, window in shown.items()
    )


@dataclass(frozen=True)
class _Decided:
    """An answer that passed its checks: its citation, None for an inconclusive one."""

    cited: CheckedIds | None


def _checked(answer: _Verdict, shown: Mapping[str, WebWindow]) -> tuple[_Decided | None, str | None]:
    """An answer checked: an inconclusive one as it stands, a decisive one by its ids of one window it was shown.

    :return: What it decided, or the failure named.
    """
    if answer.outcome == "inconclusive":
        return _Decided(cited=None), None
    if not answer.ids:
        return None, _FAULTS["no_ref"].format(outcome=answer.outcome)
    texts = {ref: window.text for ref, window in shown.items()}
    cited, fault = check_ids(
        answer.ids,
        sentences=number_sentences(texts, {ref: window.title or window.url for ref, window in shown.items()}),
        offset_of=lambda _ref: 0,
    )
    if cited is None:
        return None, fault
    if len(cited) > 1:
        # A check's record keeps the one window that decided it.
        return None, _FAULTS["windows"].format(refs=", ".join(piece.ref for piece in cited))
    return _Decided(cited=cited[0]), None


__all__: list[str] = []
