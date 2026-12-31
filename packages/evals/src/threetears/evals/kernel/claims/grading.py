"""One claim criterion's grade of one cell: its steps run in order, its fingerprint, its price, and its tally.

The judge phase calls :func:`grade_criterion` once per criterion the template declares, after the rubric dimensions,
each under its own hold against the run's cost cap. A criterion lists the claims the cell's segments state
(:class:`~threetears.evals.kernel.claims.extraction.ClaimExtractor`), checks each against the case's evidence and,
where it names ``grounded_in``, against the documents the candidate itself was given
(:class:`~threetears.evals.kernel.claims.verification.ClaimVerifier`), and keeps what it found as a
:class:`~threetears.evals.schema.models.ClaimGrade` with the counts derived from it
(:func:`~threetears.evals.kernel.claims.readings.claim_tally`).

**Every way a criterion fails is its own loss**, raised as
:class:`~threetears.evals.kernel.claims.failures.ClaimGradingFailed` with the loss the cell records: a step's reply
cut short or unreadable, an extraction that dropped more items than its ceiling, a truth answer past its repairs, and
a grade whose payload would not fit the trace even with no web check in it (``evidence_over_cap``).
:func:`grade_or_loss` turns each, and a provider's failure, into the loss the cell records with the claim step that
raised it (``extract`` or ``truth``, none for a loss no claim step raised), for the judge phase and a re-judge
alike. An item the extraction dropped within its ceiling is no failure: the grade keeps it apart
(:attr:`~threetears.evals.schema.models.ClaimGrade.dropped`), and the tally counts it. A lost ground step is not a failure here: it rides on the
grade and its tally (``ground_loss``), and truth stands, so a tally recomputed from a stored grade
(:func:`grade_tally`) reads a lost groundedness as exactly that.

**The web check** runs last, for a criterion with a web budget, over the claims the truth step nominated
(:class:`~threetears.evals.kernel.claims.web.WebChecker`), on the caller's search. A claim it did not check (past the
cell's budget, refused by the cost cap, or cut by the cell's deadline) reads ``skipped_cap`` and ``unverifiable``, and
stores which of the two it was (``GradedClaim.web_cut``): past the budget, or cut before it was reached. A
web step that fails is its own loss (``web_loss``), as a ground step's is: the claims within the cell's budget it left
undecided read ``lost`` and ``unverifiable`` (those past the budget ``skipped_cap``), and truth stands; so is a web
step whose stored windows would outgrow the trace (:func:`within_the_trace`). A criterion with no web budget checks nothing, and a nominated claim reads
``unverifiable`` with no web state. A re-judge finishes a web step a stored grade lost, and only that step
(:func:`finish_web_step`). A grade made again under today's claim definition from what its cell stored searches
nothing: its web step reads the cell's stored checks (``stored_web``,
:meth:`~threetears.evals.kernel.claims.web.WebChecker.recheck`), and is priced on their windows.

Engine-internal: the judge phase calls it, and nothing here is exported.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal

from threetears.evals.kernel.claims.call_sink import ClaimCallSink
from threetears.evals.kernel.claims.cuts import counted_evidence
from threetears.evals.kernel.claims.derived import ClaimDerivation, derive_claim_readings
from threetears.evals.kernel.host.measures import ClaimReaderDefect
from threetears.evals.kernel.claims.extraction import ClaimExtractor, ExtractedClaim
from threetears.evals.kernel.claims.failures import ClaimGradingFailed
from threetears.evals.kernel.claims.readings import claim_tally
from threetears.evals.kernel.claims.verification import (
    ClaimVerifier,
    Nominator,
    Verification,
    WebGraded,
    graded_claims,
    nominations,
    redecided_claims,
    text_sha256,
)
from threetears.evals.kernel.claims.web import (
    QUERY_UNIT,
    Search,
    StoredCheck,
    WebCheck,
    WebChecker,
    query_price,
    web_definition,
)
from threetears.evals.kernel.usage_capture import ExternalRateTable
from threetears.evals.schema.web_search import WebSearch
from threetears.evals.kernel.host.apparatus import ApparatusError
from threetears.evals.kernel.usage_capture import RoleUsageLedger
from threetears.evals.schema.completion import CompletionClient, CompletionProtocolDefect
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.models import (
    ClaimCut,
    CLAIM_READER_DEFECT_CHARS,
    CLAIM_TRACE_BYTES,
    ClaimCall,
    ClaimCriterion,
    ClaimEvidence,
    ClaimGrade,
    ClaimTally,
    EvalTemplate,
    KnownClaimFailureStep,
    KnownClaimLoss,
    WebCheckRecord,
)
from threetears.evals.schema.reference import ReferenceKey

log = get_logger(__name__)

#: The revision of how a criterion grades, in its fingerprint: raised with any change to the order of the steps, to
#: what each is handed, or to how a grade and its tally are built from them.
CLAIM_GRADE_REVISION: Final = "claim grade v1"


@dataclass(frozen=True)
class GradedCriterion:
    """What one criterion found in one cell: the grade the trace stores, and the tally the result stores.

    :ivar grade: The grade.
    :ivar tally: Its counts, with a lost ground step recorded on them.
    :ivar ground_failure: What failed in the ground step when it was lost, named; None when it was not.
    :ivar web_failure: What failed in the web step when it failed (its loss is the grade's ``web_loss``), named; None
        when it did not.
    """

    grade: ClaimGrade
    tally: ClaimTally
    ground_failure: str | None = None
    web_failure: str | None = None


@dataclass(frozen=True)
class CriterionLoss:
    """Why one criterion lost one cell, as the cell records it.

    :ivar loss: The loss (``EvalResult.claim_failures``).
    :ivar step: The claim step that raised it (``EvalResult.claim_failure_steps``): ``extract`` or ``truth``; None
        where no claim step raised it (the cost cap, a hold, the trace's cap, a provider's failure).
    """

    loss: KnownClaimLoss
    step: KnownClaimFailureStep | None = None


def criterion_steps(
    criterion: ClaimCriterion, client: CompletionClient, *, sink: ClaimCallSink | None = None
) -> tuple[ClaimExtractor, ClaimVerifier]:
    """The extraction and the verify step a criterion runs, on ``client``.

    :param criterion: The criterion.
    :param client: The judge's client, which names its model.
    :param sink: Where both steps also write each call as it returns; None writes none.
    :return: Its extractor and its verifier.
    :raises ValueError: The client names no model.
    """
    extractor = ClaimExtractor(client, guidance=criterion.guidance, repairs=criterion.repairs, sink=sink)
    verifier = ClaimVerifier(
        client,
        pages=criterion.pages,
        repairs=criterion.repairs,
        grounded_in=criterion.grounded_in,
        guidance=criterion.guidance,
        nominate="doubted" if criterion.web is None else criterion.web.nominate,
        sink=sink,
    )
    return extractor, verifier


def criterion_fingerprint(criterion: ClaimCriterion, extractor: ClaimExtractor, verifier: ClaimVerifier) -> str:
    """What a criterion grades under: every field it declares, and every prompt, schema and rule its steps follow.

    The model is not in it: which model answered is recorded on each of the grade's calls, as a rubric dimension's
    built-in identity leaves it out. Two grades of one fingerprint were asked the same questions in the same way.

    :param criterion: The criterion.
    :param extractor: Its extractor (:func:`criterion_steps`).
    :param verifier: Its verifier.
    :return: A sha256 hex digest.
    """
    definition: dict[str, object] = {
        "revision": CLAIM_GRADE_REVISION,
        "criterion": criterion.model_dump(mode="json"),
        "extraction": extractor.definition,
        "verification": verifier.definition,
    }
    if criterion.web is not None:
        # Only where it is asked, so a criterion with no web budget keeps the fingerprint it had before the web check.
        definition["web"] = web_definition(criterion.web, criterion.repairs, criterion.guidance)
    return canonical_digest(definition)


def web_checker(
    criterion: ClaimCriterion, client: CompletionClient, *, sink: ClaimCallSink | None = None
) -> WebChecker | None:
    """The web step a criterion runs, on ``client``; None for a criterion with no web budget.

    :param criterion: The criterion.
    :param client: The judge's client.
    :return: Its web checker, or None.
    """
    if criterion.web is None:
        return None
    return WebChecker(client, budget=criterion.web, repairs=criterion.repairs, guidance=criterion.guidance, sink=sink)


def criterion_fingerprints(template: EvalTemplate, client: CompletionClient) -> dict[str, str]:
    """Each claim criterion's fingerprint (:func:`criterion_fingerprint`), by name, in the template's order.

    What a cell records for every criterion its claims phase is due (``EvalResult.claim_fingerprints``), graded or
    lost, so a re-judge of a lost one can tell whether it would still grade under the same definition.

    :param template: The template.
    :param client: The judge's client, which names its model; the fingerprint does not read it.
    :return: criterion -> fingerprint.
    :raises ValueError: The client names no model.
    """
    return {
        criterion.name: criterion_fingerprint(criterion, *criterion_steps(criterion, client))
        for criterion in template.claim_criteria
    }


def grade_tally(
    grade: ClaimGrade,
    evidence: ClaimEvidence,
    criterion: ClaimCriterion,
    *,
    derivation: ClaimDerivation | None,
    cut: ClaimCut | None,
) -> ClaimTally:
    """The tally a stored grade gives, recomputed from it alone: what the cell's result stores for the criterion.

    Counted under the cut the cell's result records (:func:`~threetears.evals.kernel.claims.cuts.counted_evidence`):
    where a re-measure re-cut the cell, each claim counts toward the unit the new cut gives its segment, never the unit
    stored on the grade, and the host's readings read the same evidence, so the engine's counts and the host's move
    together. The grade is checked against the evidence as stored, which it graded.

    The grade records its ground step's loss (:attr:`ClaimGrade.ground_loss`), so a recomputed tally loses
    groundedness exactly where the grading did, and never truth. The host's readings of the grade
    (:mod:`~threetears.evals.kernel.claims.derived`) are made here too, so no tally is ever built without them; where
    the host's reader fails, the tally keeps its counts and records the defect (``ClaimTally.derived_unread``).

    :param grade: The criterion's grade of the cell, as the trace stores it.
    :param evidence: The claim evidence it graded, as the trace stores it.
    :param criterion: The criterion, whose ``grounded_in`` the counts read.
    :param derivation: The host's readings of the criterion (its reader and measures), or None for a criterion no
        measure derives from. Required, so every caller says which.
    :param cut: The cut the cell's result records (``EvalResult.claim_cut``), or None for a cell graded now, or stored
        before cuts were, which counts under ``evidence`` as it is. Required, so every caller says which.
    :return: The tally.
    :raises ValueError: The grade does not grade ``evidence`` (another digest), its claims do not give a tally
        (:func:`~threetears.evals.kernel.claims.readings.claim_tally`), ``derivation`` is another criterion's, or
        ``cut`` does not place ``evidence``'s segments.
    """
    if derivation is not None and derivation.criterion != criterion.name:
        raise ValueError(
            f"claim criterion {criterion.name!r} is tallied with the readings derived from {derivation.criterion!r}"
        )
    if grade.claim_evidence_digest != claim_evidence_digest(evidence):
        raise ValueError(
            f"claim criterion {criterion.name!r}'s grade names claim evidence {grade.claim_evidence_digest[:12]}, "
            f"and the trace stores {claim_evidence_digest(evidence)[:12]}"
        )
    counted = counted_evidence(cut, evidence)
    if counted is not evidence:
        # Each claim counts toward the unit its segment holds under the cut; the number on the grade is the graded cut's.
        grade = grade.model_copy(
            update={
                "claims": tuple(
                    claim.model_copy(update={"unit": counted.segments[claim.segment].unit}) for claim in grade.claims
                )
            }
        )
    tally = claim_tally(grade, counted, grounded_in=criterion.grounded_in, ground_loss=grade.ground_loss)
    if derivation is None or tally.silent:
        # A silent cell has nothing for a reader to read: it carries no reading of the criterion, derived ones included.
        return tally
    try:
        derived = derive_claim_readings(derivation, grade, counted)
    except ClaimReaderDefect as defect:
        # The host's code failed on a cell whose grade is paid for: the cell keeps its grade and its counts, its derived
        # readings are marked unread with the defect, and the operator sees it here; a re-measure with a fixed reader
        # reads them from the stored grade.
        contain(
            defect,
            log=log,
            what=f"The host's claim reader for criterion {criterion.name!r} could not read a cell; its derived "
            "readings are marked unread until a re-measure with a fixed reader reads them",
            level="error",
        )
        return tally.model_copy(update={"derived_unread": str(defect)[:CLAIM_READER_DEFECT_CHARS]})
    return tally.model_copy(update={"derived": derived})


def claim_evidence_digest(evidence: ClaimEvidence) -> str:
    """The digest a grade names the evidence it graded by.

    :param evidence: The cell's claim evidence.
    :return: A sha256 hex digest of every field of it but its provenance
        (:meth:`~threetears.evals.schema.models.ClaimEvidence.provenance_free`: each document's text map and the record
        of their drop), which decides nothing, so a host adding or fixing a map, or the engine dropping the maps at the
        trace's cap, moves no grade's digest; and but its unit material, which no claims call reads.
    """
    return canonical_digest(evidence.provenance_free())


def claim_payload_bytes(
    evidence: ClaimEvidence,
    grades: Mapping[str, ClaimGrade],
    replaced: Mapping[str, Sequence[ClaimGrade]] | None = None,
    *,
    maps: bool = False,
) -> int:
    """How many bytes a trace's claims payload takes, serialized as the trace's own cap counts it.

    :param evidence: The cell's claim evidence.
    :param grades: Every criterion's grade the trace would hold.
    :param replaced: Every grade a re-grade replaced that the trace would keep (``EvalTrace.claim_grades_replaced``),
        which the cap counts too; None keeps none.
    :param maps: Whether the evidence is counted as stored, its documents' text maps included. Every cap decision
        counts it as :meth:`~threetears.evals.schema.models.ClaimEvidence.measured` gives it (the default): without
        the maps, the record of their drop reserved, so a map never costs a grade, a web check or a re-grade its room,
        and the evidence stored with its maps dropped is never larger than it was decided at.
        :func:`stored_claim_evidence` counts it as stored, to tell whether the maps fit too.
    :return: The bytes, as UTF-8 JSON.
    """
    payload = {
        "claim_evidence": evidence.model_dump(mode="json", exclude_none=False) if maps else evidence.measured(),
        "claim_grades": {name: grade.model_dump(mode="json", exclude_none=False) for name, grade in grades.items()},
        "claim_grades_replaced": {
            name: [grade.model_dump(mode="json", exclude_none=False) for grade in kept]
            for name, kept in (replaced or {}).items()
        },
    }
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def stored_claim_evidence(
    evidence: ClaimEvidence,
    grades: Mapping[str, ClaimGrade],
    replaced: Mapping[str, Sequence[ClaimGrade]] | None = None,
) -> ClaimEvidence:
    """The claim evidence a trace stores beside ``grades``: as given where its documents' text maps fit within
    :data:`~threetears.evals.schema.models.CLAIM_TRACE_BYTES` too, or else with every map in the cell dropped and the
    drop recorded (:meth:`~threetears.evals.schema.models.ClaimEvidence.without_maps`). Every cap decision was made
    without the maps, so dropping them changes nothing that was graded; the cell's tallies carry the drop with it
    (:func:`stored_claim_tallies`).

    :param evidence: The cell's claim evidence, as graded.
    :param grades: Every criterion's grade the trace will hold.
    :param replaced: Every grade a re-grade replaced that the trace will keep; None keeps none.
    :return: The evidence to store.
    """
    if claim_payload_bytes(evidence, grades, replaced, maps=True) <= CLAIM_TRACE_BYTES:
        return evidence
    return evidence.without_maps()


def stored_claim_tallies(tallies: Mapping[str, ClaimTally], evidence: ClaimEvidence) -> dict[str, ClaimTally]:
    """A cell's tallies as stored beside ``evidence``: each carrying whether its maps were dropped
    (``ClaimTally.maps_dropped``), as :func:`grade_tally` reads it off the evidence.

    :param tallies: criterion -> its tally, as graded.
    :param evidence: The evidence the trace stores (:func:`stored_claim_evidence`).
    :return: criterion -> its tally.
    """
    dropped = evidence.maps_dropped
    return {
        name: tally if tally.maps_dropped == dropped else tally.model_copy(update={"maps_dropped": dropped})
        for name, tally in tallies.items()
    }


def refuse_web_without_search(
    criteria: Sequence[ClaimCriterion],
    *,
    template: str,
    web: WebSearch | None,
    rates: ExternalRateTable | None = None,
    enforced: bool = False,
) -> None:
    """Refuse grading ``criteria`` where one with a web budget could not search as declared, before any call.

    Run without a web search, such a criterion would grade every nominated claim ``unverifiable`` under a fingerprint
    that says the web was asked. Under an enforcing cost cap its searches must be priced, by a rate the run declares
    for ``(identity, "query")`` or by the port's own ``price_ceiling``: an unpriced search could spend past what the
    cap set aside. The run's launch, a witnessed cell's judging, a re-judge and a take-up refuse by this one rule.

    :param criteria: The criteria about to be graded.
    :param template: The template's name, for the refusal.
    :param web: The web search, or ``None``.
    :param rates: The run's rate table, or ``None``.
    :param enforced: Whether an enforcing cost cap bounds the grading.
    :raises ValueError: A criterion with a web budget meets no web search, or one with no identity; the port's ceiling
        is no amount; or the search is unpriced under an enforcing cap.
    """
    webbed = [criterion.name for criterion in criteria if criterion.web is not None]
    if not webbed:
        return
    named = ", ".join(map(repr, webbed))
    if web is None:
        raise ValueError(
            f"claim criteria {named} of template {template!r} declare a web budget, and this run has no web search; "
            "hand one in (RunnerOptions.web_search, KindWiring.web_search at launch, web_search to "
            "record_witnessed_cell, or web_search to a re-judge), or declare web None to grade against the case's "
            "evidence alone"
        )
    identity = getattr(web, "identity", None)
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError(
            f"the web search ({type(web).__name__}) names no identity, which the spend records its searches under; "
            "give it a non-blank identity"
        )
    # Priced once here, whatever the cap, so a port whose ceiling is no amount is refused before anything is asked.
    if query_price(web, rates)[0] is None and enforced:
        raise ValueError(
            f"claim criteria {named} of template {template!r} check claims on the web search {identity!r}, which "
            "states no price_ceiling, and the run declares no rate for it (ExternalRateTable "
            f"{(identity, QUERY_UNIT)!r}); under an enforcing cost cap every search is priced before it is sent, so "
            "declare that rate, give the port a price_ceiling, or run without the cap"
        )


def criterion_ceiling(
    criterion: ClaimCriterion,
    evidence: ClaimEvidence,
    *,
    key: ReferenceKey | None,
    client: CompletionClient,
    query_usd: float | None = None,
    stored_web: Sequence[StoredCheck] | None = None,
) -> float | None:
    """The most grading one cell under ``criterion`` can cost, priced before any call is made.

    The extraction's, each verify step's and, for a criterion with a web budget, the web step's ceilings, each with
    its own repair budget (:meth:`ClaimExtractor.price_ceiling`, :meth:`ClaimVerifier.price_ceiling`,
    :meth:`~threetears.evals.kernel.claims.web.WebChecker.price_ceiling`). A grade whose web step reads the cell's
    stored checks (``stored_web``) prices that step on their windows, with no search
    (:meth:`~threetears.evals.kernel.claims.web.WebChecker.stored_ceiling`).

    :param criterion: The criterion.
    :param evidence: The cell's claim evidence.
    :param key: The case's reference key, or None.
    :param client: The judge's client, its prices brought up to date.
    :param query_usd: What one web search costs, at most; None when it cannot be said, or no search is asked.
    :param stored_web: The web checks the cell's trace stores, when its web step reads them and searches nothing (a
        grade made again under today's definition); None for a web step that searches.
    :return: The ceiling in dollars (0 for a cell whose candidate said nothing, which asks nothing), or None when the
        client cannot price a call, or a criterion with a web budget searching cannot price a search.
    """
    if not evidence.segments:
        return 0.0
    extractor, verifier = criterion_steps(criterion, client)
    extraction = extractor.price_ceiling(evidence.segments)
    verification = verifier.price_ceiling(evidence.segments, key=key, documents=evidence.documents)
    checker = web_checker(criterion, client)
    web: float | None = 0.0
    if checker is not None:
        web = (
            checker.price_ceiling(evidence.segments, query_usd=query_usd)
            if stored_web is None
            else checker.stored_ceiling(evidence.segments, stored_web)
        )
    if extraction is None or verification is None or web is None:
        return None
    return extraction + verification + web


def within_the_trace(
    criterion: str,
    build: Callable[[Mapping[int, WebGraded], tuple[WebCheckRecord, ...], KnownClaimLoss | None], ClaimGrade],
    web: WebCheck,
    *,
    size: Callable[[ClaimGrade], int],
    kept: tuple[WebCheckRecord, ...] = (),
) -> tuple[ClaimGrade, str | None]:
    """The grade ``build`` gives from what a web step left, with only the web checks the trace has room for.

    The windows a web check read are stored on the grade, so a cell whose checks read many pages can outgrow the
    trace's cap. That is the web step's loss alone (``evidence_over_cap`` on the grade's ``web_loss``), never the
    criterion's: the checks are kept in the order the step made them (:attr:`WebCheck.made`, spread across the cell's
    units) while the grade fits, and each check past that is not kept and its claim reads ``lost`` and unverifiable,
    so every verdict case evidence decided stands and no unit loses its checks by its place. The grade stores the
    checks kept in claim order, ``kept`` among them. A grade that outgrows the trace with no web check of its own is
    the criterion's loss.

    :param criterion: The criterion's name, for a loss's message.
    :param build: The grade from the web outcomes by claim, the web checks kept and the web step's loss.
    :param web: What the web step left.
    :param size: How many bytes the trace's claims payload takes with a grade in it
        (:func:`claim_payload_bytes`).
    :param kept: Web checks stored before this step ran, which are always kept: a web step finished again keeps every
        check its grade already holds.
    :return: The grade, and what failed in the web step, named (None when nothing did).
    :raises ClaimGradingFailed: The grade outgrows the trace with no check of this step's in it
        (``evidence_over_cap``).
    """
    outcomes = dict(web.outcomes)
    made = {claim: at for at, claim in enumerate(web.made)}
    # This step's checks, last made last: the first dropped.
    fresh = sorted(web.records, key=lambda record: (made.get(record.claim, len(made)), record.claim))

    def stored() -> tuple[WebCheckRecord, ...]:
        return tuple(sorted([*kept, *fresh], key=lambda record: record.claim))

    loss = web.loss
    grade = build(outcomes, stored(), loss)
    held = size(grade)
    dropped: list[int] = []
    while held > CLAIM_TRACE_BYTES and fresh:
        record = fresh.pop()
        outcomes[record.claim] = WebGraded("lost")
        dropped.append(record.claim)
        loss = "evidence_over_cap"
        grade = build(outcomes, stored(), loss)
        held = size(grade)
    if held > CLAIM_TRACE_BYTES:
        raise ClaimGradingFailed(
            f"claim criterion {criterion!r}'s grade would take the trace's claims payload to {held} bytes, "
            f"and CLAIM_TRACE_BYTES allows {CLAIM_TRACE_BYTES}",
            loss="evidence_over_cap",
        )
    if not dropped:
        return grade, web.failure
    over = (
        f"the windows read by the web checks of claims {sorted(dropped)} would take the trace's claims payload past "
        f"CLAIM_TRACE_BYTES ({CLAIM_TRACE_BYTES}), so those checks are not kept and their claims read lost"
    )
    return grade, over if web.failure is None else f"{over}; and {web.failure}"


def _truth_sourced(criterion: ClaimCriterion, evidence: ClaimEvidence, key: ReferenceKey | None) -> bool:
    """Whether anything could check a cell's claims for truth: a key fact, a case document, or a web search the
    criterion declares. Read off what the cell was given, never off what its calls were shown, so a cell that listed no
    claim records it too."""
    return (
        criterion.web is not None
        or (key is not None and any(entity.facts for entity in key.fact_entities))
        or any(document.provenance == "case" for document in evidence.documents or ())
    )


async def grade_criterion(
    criterion: ClaimCriterion,
    evidence: ClaimEvidence,
    *,
    key: ReferenceKey | None,
    client: CompletionClient,
    graded: Mapping[str, ClaimGrade],
    derivation: ClaimDerivation | None,
    cut: ClaimCut | None,
    truth_kept: Callable[[GradedCriterion], None] | None = None,
    search: Search | None = None,
    sink: ClaimCallSink | None = None,
    stored_web: Sequence[StoredCheck] | None = None,
    replaced: Mapping[str, Sequence[ClaimGrade]] | None = None,
) -> GradedCriterion:
    """Grade one cell under one criterion: list its claims, verify them, check the nominated ones on the web where it
    declares a budget, and keep the grade with its tally. A cell whose candidate said nothing (claim evidence with no
    segment) asks nothing: its grade makes no call and its tally is silent.

    What the client raises in the extraction or a truth call (a provider failure, a replay's miss, a completion that
    breaks the protocol) is not caught: it is the judge phase's to classify. The web step's failures are its own
    (:meth:`~threetears.evals.kernel.claims.web.WebChecker.check`): they ride on the grade's ``web_loss`` and the
    tally's, and truth stands; a replay's miss or a protocol defect there is raised too.

    :param criterion: The criterion.
    :param evidence: The cell's claim evidence.
    :param key: The case's reference key, whose facts are case evidence; None when the case has none.
    :param client: The judge's client.
    :param graded: The grades the cell's trace already holds from the criteria graded before this one, which the
        trace's cap counts beside this one.
    :param derivation: The host's readings of the criterion, made with every tally (:func:`grade_tally`), or None.
    :param cut: The cut the cell's tallies are counted under (:func:`grade_tally`): None for a cell graded now, the
        result's ``claim_cut`` for a stored one graded again.
    :param truth_kept: Told what the cell keeps if its deadline strikes in a later step: before a ground step starts,
        the grade and tally its truth step leaves, its ground step lost to the deadline (``ground_loss``
        ``deadline``), since the ground step's length grows with what the arm fetched; and before a web step starts,
        the grade and tally the verify step leaves, every nominated claim unchecked (``skipped_cap``). In both, every
        claim the criterion would check on the web reads ``skipped_cap``, those within the cell's web budget cut
        (:meth:`~threetears.evals.kernel.claims.web.WebChecker.unreached`). Not told when that grade would not fit the
        trace.
    :param search: The host's search, billed and bounded by the caller; required for a criterion with a web budget
        that nominates a claim. A grade that checked a claim on a result a recording served is marked
        (:attr:`~threetears.evals.schema.models.ClaimGrade.web_replayed`).
    :param sink: The caller's, where every step also writes each call as it returns, with its step and the failure it
        named to the model: what the caller still holds when a step raises past the grade. None writes none.
    :param stored_web: The web checks the cell's trace stores, for a grade made again from what the cell stored: its
        web step searches nothing and reads them instead
        (:meth:`~threetears.evals.kernel.claims.web.WebChecker.recheck`), and ``search`` is not asked for. None (the
        default) for a web step that searches.
    :param replaced: The grades a re-grade replaced that the trace will keep (``EvalTrace.claim_grades_replaced``),
        which its cap counts beside this one; None keeps none.
    :return: The grade and its tally.
    :raises ClaimGradingFailed: A step failed (``cut_short``, ``unreadable``, ``repair_budget_spent``, each with its
        step, or
        ``cost_cap`` or ``hold_exceeded`` from a client its hold refuses outside the web step), or the grade would
        take the trace past :data:`~threetears.evals.schema.models.CLAIM_TRACE_BYTES` with no web check in it
        (``evidence_over_cap``); web checks past the cap are the web step's loss alone (:func:`within_the_trace`).
    :raises ValueError: A criterion with a web budget nominated a claim, and neither a search nor stored checks were
        given.
    """
    extractor, verifier = criterion_steps(criterion, client, sink=sink)
    if not evidence.segments:
        # The candidate said nothing: there is no text to list claims from, so nothing is asked and nothing is spent.
        # The grade names the criterion and the evidence, lists no claim, and its tally is silent.
        grade = ClaimGrade(
            criterion_fingerprint=criterion_fingerprint(criterion, extractor, verifier),
            claim_evidence_digest=claim_evidence_digest(evidence),
            calls=(),
        )
        return GradedCriterion(
            grade=grade, tally=grade_tally(grade, evidence, criterion, derivation=derivation, cut=cut)
        )
    checker = web_checker(criterion, client, sink=sink)
    # Each step folds its completions into a ledger it requires; the judge phase bills the calls from the client.
    ledger = RoleUsageLedger(role="judge")
    calls: list[ClaimCall] = []
    extraction = await extractor.extract(evidence.segments, ledger=ledger, calls=calls)
    claims = extraction.claims
    fingerprint = criterion_fingerprint(criterion, extractor, verifier)

    nominate: Literal["doubted", "uncited"] = "doubted" if criterion.web is None else criterion.web.nominate

    def nominated(verification: Verification) -> dict[int, Nominator]:
        """The claims the truth step nominated for the web check, each one that restates nothing, in claim order, with
        who nominated it."""
        if checker is None:
            return {}
        return nominations(claims, verification, nominate=nominate)

    def unchecked(verification: Verification) -> WebCheck:
        """The web step as a cell keeps it when it never ran: every nominated claim unchecked."""
        outcomes = {} if checker is None else checker.unreached(claims, nominated(verification))
        return WebCheck(calls=(), records=(), outcomes=outcomes)

    def kept(verification: Verification, web: WebCheck) -> GradedCriterion:
        def built(
            outcomes: Mapping[int, WebGraded], records: tuple[WebCheckRecord, ...], loss: KnownClaimLoss | None
        ) -> ClaimGrade:
            return ClaimGrade(
                criterion_fingerprint=fingerprint,
                claim_evidence_digest=claim_evidence_digest(evidence),
                calls=(*calls, *verification.calls, *web.calls),
                evidence=verification.evidence,
                documents=verification.documents,
                segment_sha256=tuple(text_sha256(segment.text) for segment in evidence.segments),
                documents_truncated=verification.documents_truncated,
                claims=graded_claims(claims, verification, calls_before=len(calls), web=outcomes, nominate=nominate),
                dropped=extraction.dropped,
                web=records,
                ground_loss=verification.ground_loss,
                web_loss=loss,
                web_replayed=web.replayed and bool(records),
                web_stored=stored_web is not None,
                truth_sourced=_truth_sourced(criterion, evidence, key),
            )

        grade, failure = within_the_trace(
            criterion.name,
            built,
            web,
            size=lambda grade: claim_payload_bytes(evidence, {**graded, criterion.name: grade}, replaced),
        )
        tally = grade_tally(grade, evidence, criterion, derivation=derivation, cut=cut)
        return GradedCriterion(
            grade=grade, tally=tally, ground_failure=verification.ground_failure, web_failure=failure
        )

    def fallback(verification: Verification) -> None:
        """Tell ``truth_kept`` what the cell keeps if its deadline strikes in the next step."""
        if truth_kept is None:
            return
        try:
            truth_kept(kept(verification, unchecked(verification)))
        except ClaimGradingFailed:
            # NOSILENT: a fallback grade that outgrows the trace is no fallback for a deadline, so none is kept. The
            # criterion is recorded all the same: evidence_over_cap once the full grade meets the same cap, or deadline
            # when the deadline strikes in a later step first.
            return

    def truth_done(truth: Verification) -> None:
        fallback(
            replace(truth, ground_loss="deadline", ground_failure="the cell's deadline struck during the ground step")
        )

    verification = await verifier.verify(
        claims, key=key, documents=evidence.documents, ledger=ledger, truth_done=truth_done
    )
    to_check = nominated(verification)
    if checker is None or not to_check:
        return kept(verification, unchecked(verification))
    if stored_web is not None:
        fallback(verification)
        web = await checker.recheck(
            claims, to_check, stored_web, ledger=ledger, calls_before=len(calls) + len(verification.calls)
        )
        return kept(verification, web)
    if search is None:
        raise ValueError(
            f"claim criterion {criterion.name!r} declares a web budget and nominated claims {sorted(to_check)}, and no "
            "web search was given to check them"
        )
    fallback(verification)
    web = await checker.check(
        claims,
        to_check,
        search=search,
        ledger=ledger,
        calls_before=len(calls) + len(verification.calls),
    )
    return kept(verification, web)


async def grade_or_loss(
    criterion: ClaimCriterion,
    evidence: ClaimEvidence,
    *,
    key: ReferenceKey | None,
    client: CompletionClient,
    graded: Mapping[str, ClaimGrade],
    what: str,
    derivation: ClaimDerivation | None,
    cut: ClaimCut | None,
    truth_kept: Callable[[GradedCriterion], None] | None = None,
    search: Search | None = None,
    sink: ClaimCallSink | None = None,
    stored_web: Sequence[StoredCheck] | None = None,
    replaced: Mapping[str, Sequence[ClaimGrade]] | None = None,
) -> GradedCriterion | CriterionLoss:
    """Grade one cell under one criterion (:func:`grade_criterion`), or name the loss the cell records instead.

    Every way the criterion fails is its own loss, logged: a step's (:class:`ClaimGradingFailed`, with the claim step
    that raised it, where one did), and the provider failing a call (``provider_error``, with none). Raised instead, failing what asked, since neither is an outcome of the cell:
    a completion that breaks the protocol in the extraction or a truth call, and a call the rig could not serve (a
    replay's miss). The host's claim reader failing is neither a loss nor raised: the tally records it
    (:func:`grade_tally`).

    :param criterion: The criterion.
    :param evidence: The cell's claim evidence.
    :param key: The case's reference key, or None.
    :param client: The judge's client.
    :param graded: The grades the cell's trace already holds from criteria graded before this one.
    :param what: What is graded, for the log line a loss writes ("Eval run r: claim criterion c for case=k").
    :param derivation: See :func:`grade_criterion`.
    :param cut: See :func:`grade_criterion`.
    :param truth_kept: See :func:`grade_criterion`.
    :param search: The host's search, for a criterion with a web budget (:func:`grade_criterion`). A caller refuses
        such a criterion with no search before it asks anything (the run's launch refusal), so a missing one never
        reaches here as a loss.
    :param sink: See :func:`grade_criterion`: the calls a lost criterion made are read from it, never from the loss.
        It is also told the failure that lost the criterion, or its ground or web step, as the engine named it; a
        provider's or a search port's failure is not, since its message is the provider's.
    :param stored_web: See :func:`grade_criterion`.
    :param replaced: See :func:`grade_criterion`.
    :return: The grade and its tally, or the loss and the claim step that raised it.
    :raises CompletionProtocolDefect: A completion in the extraction or a truth call breaks the protocol.
    :raises ApparatusError: The rig could not serve a call.
    """
    try:
        outcome = await grade_criterion(
            criterion,
            evidence,
            key=key,
            client=client,
            graded=graded,
            derivation=derivation,
            cut=cut,
            truth_kept=truth_kept,
            search=search,
            sink=sink,
            stored_web=stored_web,
            replaced=replaced,
        )
    except ClaimGradingFailed as failed:
        # Recorded, never swallowed: the loss is the criterion's on the cell, which keeps every other reading.
        log.warning("%s lost (%s, %s step): %s", what, failed.loss, failed.step or "no claim", failed)
        if sink is not None:
            sink.failed(str(failed))
        return CriterionLoss(failed.loss, failed.step)
    except CompletionProtocolDefect, ApparatusError:
        raise
    except (
        Exception
    ) as e:  # prawduct:ok-broad-except — judge boundary; a provider's failure is this criterion's loss alone
        # NOSILENT: returned as provider_error, which the cell records as the criterion's loss.
        contain(e, log=log, what=f"{what} failed", level="error")
        return CriterionLoss("provider_error")
    if sink is not None and (failure := _step_failures(outcome)) is not None:
        sink.failed(failure)
    return outcome


#: The step losses whose failure names the provider's or the port's own message, which a loss record never stores.
_PROVIDERS_LOSSES: Final = frozenset({"provider_error", "port_error"})


def _step_failures(outcome: GradedCriterion) -> str | None:
    """The failure of each step a graded criterion lost, as the engine named it, or None when it lost none or only
    a provider's or a port's."""
    grade = outcome.grade
    parts = [
        f"{step} step: {failure}"
        for step, failure, loss in (
            ("ground", outcome.ground_failure, grade.ground_loss),
            ("web", outcome.web_failure, grade.web_loss),
        )
        if failure is not None and loss not in _PROVIDERS_LOSSES
    ]
    return "; ".join(parts) or None


def _web_repairs(calls: Sequence[ClaimCall]) -> int:
    """How many answers a grade's web step asked again: the repairs among its calls from the web step's first on,
    since the web step runs last and starts with a web call."""
    first = next((at for at, call in enumerate(calls) if call.role == "web"), len(calls))
    return sum(1 for call in calls[first:] if call.role == "repair")


async def finish_web_step(
    criterion: ClaimCriterion,
    evidence: ClaimEvidence,
    grade: ClaimGrade,
    *,
    client: CompletionClient,
    graded: Mapping[str, ClaimGrade],
    search: Search,
    derivation: ClaimDerivation | None,
    cut: ClaimCut | None,
    replaced: Mapping[str, Sequence[ClaimGrade]] | None = None,
) -> GradedCriterion:
    """Finish the web step a stored grade lost (its ``web_loss``), and only that step.

    The claims it left ``lost`` are checked again on ``search``, as the web step would have gone on to check them:
    within what is left of the cell's budgets, the checks already made counting against ``max_checked_per_cell`` and as
    their units' turns (:func:`~threetears.evals.kernel.claims.web.web_order`), and the answers already asked again
    against the step's repair budget. Every claim it
    already checked stands and is never searched again, and the extraction, the truth step and the ground step stand
    as stored, so truth and groundedness are exactly what they were. The new calls follow the grade's own. A web step
    that fails again is its own loss again, and truth still stands (:meth:`WebChecker.check`); checks whose windows
    would outgrow the trace are not kept (:func:`within_the_trace`).

    :param criterion: The criterion, as the template declares it.
    :param evidence: The cell's claim evidence, as the trace stores it.
    :param grade: The criterion's stored grade, which carries a ``web_loss``.
    :param client: The judge's client.
    :param graded: The trace's other criteria's grades, which its cap counts beside this one.
    :param search: The host's search, billed by the caller.
    :param derivation: The host's readings of the criterion, made with the finished grade's tally, or None.
    :param cut: The cut the result's tallies are counted under (``EvalResult.claim_cut``): :func:`grade_tally`.
    :param replaced: The grades a re-grade replaced that the trace keeps, which its cap counts too; None keeps none.
    :return: The grade with its web step finished, and its tally.
    :raises ValueError: The grade lost no web step, the criterion declares no web budget, it would grade under another
        fingerprint than the grade's, or the grade does not grade ``evidence``.
    :raises ApparatusError: The rig could not serve a call or a search (a replay's miss).
    :raises CompletionProtocolDefect: A web call's completion breaks the protocol.
    """
    checker = web_checker(criterion, client)
    if grade.web_loss is None or checker is None:
        raise ValueError(
            f"claim criterion {criterion.name!r}'s grade lost no web step, or the criterion declares no web budget: "
            "there is no web step to finish"
        )
    fingerprint = criterion_fingerprint(criterion, *criterion_steps(criterion, client))
    if fingerprint != grade.criterion_fingerprint:
        raise ValueError(
            f"claim criterion {criterion.name!r} grades under fingerprint {fingerprint[:12]}, and its grade was made "
            f"under {grade.criterion_fingerprint[:12]}"
        )
    if grade.claim_evidence_digest != claim_evidence_digest(evidence):
        raise ValueError(
            f"claim criterion {criterion.name!r}'s grade names claim evidence {grade.claim_evidence_digest[:12]}, and "
            f"the trace stores {claim_evidence_digest(evidence)[:12]}"
        )
    fields = set(ExtractedClaim.model_fields)
    claims = tuple(ExtractedClaim.model_validate(claim.model_dump(include=fields)) for claim in grade.claims)
    # The judge's lost nominations go on first, then the criterion's, as the step that lost them ordered them.
    lost: dict[int, Nominator] = {
        position: claim.nominated_by
        for position, claim in enumerate(grade.claims)
        if claim.web == "lost" and claim.restates is None and claim.nominated_by is not None
    }
    web = await checker.check(
        claims,
        lost,
        search=search,
        ledger=RoleUsageLedger(role="judge"),
        calls_before=len(grade.calls),
        checked=tuple(record.claim for record in grade.web),
        repairs_spent=_web_repairs(grade.calls),
    )

    def built(
        outcomes: Mapping[int, WebGraded], records: tuple[WebCheckRecord, ...], loss: KnownClaimLoss | None
    ) -> ClaimGrade:
        stored = {name: getattr(grade, name) for name in ClaimGrade.model_fields}
        return ClaimGrade(
            **{
                **stored,
                "calls": (*grade.calls, *web.calls),
                "claims": redecided_claims(grade.claims, outcomes, nominate=checker.budget.nominate),
                "web": records,
                "web_loss": loss,
                "web_replayed": grade.web_replayed or (web.replayed and len(records) > len(grade.web)),
            }
        )

    finished, failure = within_the_trace(
        criterion.name,
        built,
        web,
        size=lambda candidate: claim_payload_bytes(evidence, {**graded, criterion.name: candidate}, replaced),
        kept=grade.web,
    )
    return GradedCriterion(
        grade=finished,
        tally=grade_tally(finished, evidence, criterion, derivation=derivation, cut=cut),
        web_failure=failure,
    )


__all__: list[str] = []
