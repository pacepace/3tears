"""The report document's invariants: what code can prove wrong about a valid ``report-doc/1`` on its snapshot.

:func:`check_report_doc` returns every verdict at once, each a :class:`DocVerdict` naming the invariant, the field
path, what is wrong and where to go to mend it, so one revision can mend them all. They go back to the analyst as
text, and storing a document re-runs them and refuses on any. ``docs/eval-report-kit/ANALYST.md`` §7 lists the
invariants; the numbered list below says how each is checked here.

**Every check is mechanical.** A check reads the document's fields by path and the snapshot's report input, and
nothing else: no code path here reads ``story``, a slot's word as a choice, a claim's weight or a block's kind to
decide what to check, so the verdicts are byte-identical when only ``story`` changes. What is interpretive (a
recommended arm failing a gate, a call that disagrees with dominance, a margin missing from Watch) is a fact handed to
the editor and never a verdict here.

**Validity first** (:func:`~threetears.evals.kernel.report_doc.report_doc_validity`), as invariant ``0``: an arm or a
caveat id the snapshot does not hold. Its verdicts come first; the invariants still run, and pass over an id validity
refused, so a revision sees everything at once.

1. **Numbers come through figure keys.** Every key in a prose field (read by
   :func:`~threetears.evals.kernel.report_doc.report_doc_prose`) renders on the snapshot
   (:func:`~threetears.evals.analysis.report.figure_keys.render`); no prose types a number outside its keys, except the
   names the snapshot states (arm, aspect, measure, setting and the other names
   :func:`~threetears.evals.analysis.report.figure_keys.literal_numbers` sets aside), the percentile labels (``p95``),
   a cost's unit (``per 1,000``, ``per 1k``, ``$/1k``) and the document's own claim ids (``c1``, never an id of digits
   alone, which reads as a number; above the appendix invariant 5 refuses a claim id); and no prose writes
   a unit right after a key that prints it, nor keys sub-cent money per reply on a page that states its costs per
   1,000 (:mod:`~threetears.evals.analysis.report.doc_page.prose`).
2. **Every evidence block resolves and renders**, as ``block_render`` draws it: completed
   (:func:`~threetears.evals.analysis.report.block_spec.complete_chart`), held to the chart rules
   (:func:`~threetears.evals.analysis.report.block_spec.chart_faults`,
   :func:`~threetears.evals.analysis.report.block_spec.small_multiple_faults`) and drawn by the page's resolver
   (:func:`~threetears.evals.analysis.report.parts.resolve.resolve_chart`).
3. **Caveat coverage.** Each caveat code assigns, stated or implied
   (:func:`~threetears.evals.analysis.report.call.every_caveat`) and touching the call's confidence lands, and only
   where its reach allows: a report-wide one in the confidence; a scoped one in the confidence or beside a claim. A
   method-level one (latency not compared, an unreported observation, an apparatus confound that is not report-wide)
   does not touch the confidence (ANALYST §7, invariant 3), so it may land in either place or a Method item, or not
   at all. Once a caveat lands where its reach allows, naming it again beside a claim or in Method is the analyst's
   emphasis, not a fault. Each id appears once in the confidence, and ``checked: "immaterial"`` stands only where
   :func:`~threetears.evals.analysis.report.call.caveat_materiality` proves it.
4. **The confidence form** matches its caveats: ``high`` holds no open caveat, ``high_if_immaterial`` at least one (each
   open caveat states its ``material_if``), and ``low`` holds whatever it holds.
5. **No internal id above the appendix.** The prose above it (everything but ``omitted`` and ``method``) types no id
   that reads as one (:func:`~threetears.evals.analysis.report.doc_page.prose.reads_as_id`) where a reader is shown a
   name: an aspect, measure, judged dimension, stratum, task or criterion id, an arm id the page prints by another
   name and that is not its served model (a hyphen or a digit marks an arm id too: ``fanout-1`` where the page prints
   "fanout 1"; :func:`~threetears.evals.analysis.report.doc_page.prose.internal_ids`), a caveat id, a decision slot's
   word, an example's trial or case id, or one of the document's own claim ids (the page places claims and never
   shows their ids; an example or claim id is matched in its own case, so a case ``q3`` is not the word "Q3"). The
   rendered page's text above the appendix is checked the same way where the caller passes it
   (``above_appendix_text``, the renderer's ``above_appendix_text(page)``), which catches what the renderer itself
   prints: a caveat id, a measure key in a header. Those verdicts sit at :data:`PAGE_PATH` and name the part that
   printed the id; an id no prose typed is the package's defect, so the store gate hands none of them to the writer
   (``doc_page/store.py``). That text leaves out the example cards the renderer draws, which print their trial and case
   ids and are exempt: a card quotes one trial of one case, and its ids are how a reader finds that evidence.
6. **Method is present**: at least one item. The full-results appendix is the renderer's, always built.
8. **Page one is short, and compares what was compared.** Each of its parts, and each claim's
   heading, is held to its cap (:mod:`~threetears.evals.kernel.report_doc`'s) on the text as the page prints it, and to
   its count of sentences; the fault states the length a reader would meet. How strongly the prose words a
   difference is the editor's to judge, beside the luck its facts state (``untagged_difference``): no check reads a
   document's words.
   ``compare`` is set wherever the snapshot compares an arm with a control, names candidates and measures it compares,
   the measure the question is decided on among them, and an arm it leaves out is spoken for in ``also_tested``. Every
   aspect whose definition the snapshot holds has its line in ``tests``, so a reader is never left to ask what one is. What
   would settle it cites no figure of an aspect with too few cases to read, and what a switch would change lists no
   judge's score of the whole conversation, which the full results hold.

Invariant 7 (``check.py`` at 1200, 1104, 688 and 390 px, light and dark) needs a browser, so it is not checked at
storage; the package's browser tests (the ``browser`` marker) run it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterator, Sequence
from typing import Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.report.block_spec import block_look, chart_faults, complete_chart, small_multiple_faults
from threetears.evals.analysis.report.keys.luck import small_aspects
from threetears.evals.analysis.report.keys.names import page_arm_names, printed_arm_name, reader_names
from threetears.evals.analysis.report.keys.resolve import keys_in, render
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.parts.resolve import resolve_chart
from threetears.evals.analysis.report.call import Caveat, ImpliedCaveat, caveat_materiality, control_arm, every_caveat
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.doc_page.caveats import condition_clause, says_nothing
from threetears.evals.analysis.report.doc_page.compare import compared_measures, compared_with
from threetears.evals.analysis.report.doc_page.words import FOR_AND_AGAINST
from threetears.evals.analysis.report.doc_page.prose import (
    internal_ids,
    literal_faults,
    reads_as_a_tag,
    reads_as_id,
    split_sentences,
    typed_ids,
    unit_faults,
)
from threetears.evals.kernel.report_doc import (
    ALSO_TESTED_CHARS,
    CLAIM_HEADING_CHARS,
    CONDITION_CHARS,
    ENTRY_CHARS,
    FLAG_CHARS,
    HEADLINE_CHARS,
    LABEL_CHARS,
    LEDE_CHARS,
    NAME_CHARS,
    TEST_CHARS,
    TITLE_CHARS,
    DecisionSlotWord,
    ReportDoc,
    is_analyst_caveat,
    report_doc_prose,
    report_doc_validity,
)
from threetears.evals.kernel.chart_query import PlannedChart
from threetears.evals.schema.models import RESERVED_DIM_IDS

#: The names with a caller outside this module: :func:`check_report_doc`, :class:`DocVerdict` and
#: :data:`InvariantNumber`, the invariants surface: the store gate (``analysis/report/doc_page/store.py``) calls it, the one
#: checker of the analyst's ``report_check``, the writing loop and the store; ``report_check`` (``ops/analyst.py``)
#: groups its verdicts by :class:`DocVerdict` and :data:`InvariantNumber`; the store gate tells the page's own verdicts
#: from the document's by :data:`PAGE_PATH`; the report writer
#: (``actions/report_writing.py``) reads :class:`DocVerdict`. A name joins this list with its first production caller,
#: never for a test alone.
__all__ = ["PAGE_PATH", "DocVerdict", "InvariantNumber", "check_report_doc"]

#: Which check a verdict comes from: ``0`` validity, then the invariants 1 to 6 and 8 (7 is not checked at storage).
InvariantNumber = Literal[0, 1, 2, 3, 4, 5, 6, 8]


class DocVerdict(BaseModel):
    """One thing code proves wrong about a report document on its snapshot: which check, where, what, and the mend."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    invariant: InvariantNumber = Field(description="The check: 0 validity, 1 to 6 and 8 the invariants.")
    path: str = Field(description="The field path it sits at, as `claims[2].evidence[0].query.arms`.")
    fault: str = Field(description="What is wrong there.")
    remedy: str = Field(description="How to mend it, and which tool shows what to mend it with.")


# --- the remedies --------------------------------------------------------------------------------------------------

_VALIDITY_REMEDY = "name only what the snapshot holds: campaign_overview lists its arms, caveats_list its caveat ids"
_KEY_REMEDY = (
    "figure_keys_check reads each key as the page prints it, or says why it reads nothing; cite one that reads"
)
_DIGIT_REMEDY = (
    "write every figure as a figure key (figure_keys_check reads it); a number the snapshot does not hold is written in "
    "words or left out. Names the snapshot states, percentile labels and a cost's unit (per 1,000, per 1k) may be "
    "typed; a claim id may be typed only in omitted and Method, and never one made of digits alone"
)
_UNIT_REMEDY = "a key prints its own unit and cost basis: drop the repeated word, or key the figure as the fault says"
_BLOCK_REMEDY = (
    "block_render draws the block as the page will, naming every fault; block_catalog lists what each kind draws. Mend "
    "the evidence until block_render draws it"
)
_CAVEAT_REMEDY = {
    "report": "it is report-wide: list it in confidence.caveats, open with its material_if or checked as code proves; "
    "it may be named beside a claim or in Method too",
    "scoped": "it touches some comparisons: list it in confidence.caveats, or name it in the caveats of the claim it "
    "qualifies; it may be named in Method too",
}
_REPEAT_REMEDY = "the confidence carries each caveat once: drop the repeat"
_CHECKED_REMEDY = (
    "state it open, with the material_if that would make it matter; code checks only a late margin, floor or bar, and "
    "caveats_list says which it proved immaterial"
)
_FORM_REMEDY = {
    "high": "a plain `high` carries no open caveat: make the form high_if_immaterial, or low",
    "high_if_immaterial": "high_if_immaterial rests on open caveats, each with its material_if: name the one the call "
    "is conditional on, or make the form high",
}
_ID_REMEDY = "a reader is shown names, never ids: write the name the page prints, or a figure key"
_EXAMPLE_REMEDY = "a {kind} has no name a reader is shown: describe it in words; its example card shows the id"
_CODE_PRINTED_REMEDY = (
    "no prose of the document types it, so code printed it and no revision mends it: a defect of the package, to fix "
    "where that part is written"
)
_CLAIM_REMEDY = "the page places claims and shows no id above the appendix: say what the claim found, in words"
_METHOD_REMEDY = "Method holds at least one term: say how the evidence was gathered and read"

#: How each capped part is mended, by the part.
_SHORTEN = {
    "headline": "say the call and its one reason, as `Keep v1: v2 costs twice as much for no clear gain`; the table under "
    "it shows the figures, and an entry or a claim holds the rest. Where names are long, name one arm and call the other "
    "`the current model` or `the candidate`",
    "lede": "keep one sentence the table cannot show, or make it null",
    "flag": "keep one sentence, or make it null and list the caveat in confidence.caveats",
    "also_tested": "say which arms were also tested and why the table leaves them out, in one or two sentences; many are "
    "counted in words (`sixteen other configurations were also tested`), and a claim holds the rest",
    "entry": "keep the one fact and its figure, in one or two sentences; the rest belongs in a claim",
    "condition": "keep the one clause that finishes `which matters if ...`; why it probably does not matter belongs in a "
    "claim or Method",
    "label": "state the fact alone, in one short sentence; when it would matter is its `material_if`",
    "test": "say the situation in one short sentence and what is asked of it in another; the results and the rules of a "
    "pass are said elsewhere on the page",
    "title": "a lead-in is a few words, as `Why it costs more`; what it leads into is the entry's text",
    "claim": "make the first sentence the finding alone and end it there; the sentences after it are set as text under "
    "the heading, and a line break ends the heading too",
}
_TESTS_REMEDY = (
    "say in a line what it tests, for a reader who has never seen the eval, from its definition in campaign_overview: "
    "{example}"
)
_NO_TEST_REMEDY = "campaign_overview lists the aspects and what each one's eval says it tests"
_DECIDING_REMEDY = "put it first in compare.measures, and a second beside it if the headline rests on one, as {example}"
_COMPARE_REMEDY = (
    "name the one or two candidates the call turns on and the one or two measures the headline rests on, as "
    "{example}; contrasts_list reads what each arm is compared on"
)
_AGAINST_REMEDY = (
    "name in compare.against the arm the table reads the others against, one contrasts_list holds them compared with"
)
_LEFT_OUT_REMEDY = (
    "say in one or two sentences what became of the arms the table leaves out, naming each by `{arm:<id>}`, or many by "
    "their count in words (`sixteen other configurations`)"
)

#: A cost's unit, which prose may type with its digits: the count (``1,000``, ``1k``, ``1,000,000``) after ``per`` or
#: a slash (``per 1,000``, ``per 1k``, ``$/1k``).
_COST_UNIT = re.compile(r"(?:(?<!\w)per\s+|/\s?)(?:1,000,000|1,000|1000|1k)(?!\w)", re.IGNORECASE)

#: The path a verdict on the rendered page's text sits at.
PAGE_PATH: Final = "page"
#: How much of a part's first line a fault quotes to say which part it is.
_OPENING = 80
#: The fields below the page's appendix, where ids may appear.
_APPENDIX = ("omitted[", "method[")

#: Where a caveat of each reach that touches the call's confidence lands: the kinds of place a document names a
#: caveat in. A method-level one may land in any of them (a Method item too), or in none.
_PLACES: dict[str, frozenset[str]] = {
    "report": frozenset({"confidence"}),
    "scoped": frozenset({"confidence", "claim"}),
}
#: How a fault names each place a caveat lands.
_LANDING_WORDS = {"confidence": "the confidence", "claim": "a claim's caveats"}
#: Where a caveat left out is reported: the one place every reach may land.
_HOME = "confidence.caveats"


def check_report_doc(doc: ReportDoc, report_input: ReportInput, *, above_appendix_text: str = "") -> list[DocVerdict]:
    """Every verdict code proves against a report document on its snapshot (this module's account): validity's, then
    each invariant's, in order.

    :param doc: The document.
    :param report_input: The report input of the snapshot it was written from.
    :param above_appendix_text: The rendered page's text above the appendix, example cards left out (the claims
        renderer's ``above_appendix_text(page)``), for invariant 5; empty to check the document's prose alone.
    :return: The verdicts; empty for a document that may be stored.
    """
    caveats = every_caveat(report_input)
    verdicts = [
        DocVerdict(invariant=0, path=path, fault=fault, remedy=_VALIDITY_REMEDY)
        for path, fault in report_doc_validity(
            doc, arms=[arm.id for arm in report_input.arms], caveats=[caveat.id for caveat in caveats]
        )
    ]
    prose = list(report_doc_prose(doc))
    # A check reads the document off its page (the page it is checked beside keeps its own ledger of what it prints),
    # so its keys and blocks are read in forms of its own, built once from its snapshot as its page builds them.
    forms = PageForms.of(report_input)
    verdicts += _number_verdicts(doc, prose, forms)
    verdicts += _block_verdicts(doc, forms)
    silent = says_nothing(doc, report_input)
    verdicts += _coverage_verdicts(doc, report_input, [caveat for caveat in caveats if caveat.id not in silent])
    verdicts += _form_verdicts(doc)
    verdicts += _id_verdicts(doc, prose, report_input, caveats, above_appendix_text)
    verdicts += _method_verdicts(doc)
    verdicts += _page_one_verdicts(doc, forms)
    verdicts += _compare_verdicts(doc, report_input)
    verdicts += _tests_verdicts(doc, report_input)
    verdicts += _settle_verdicts(doc, report_input)
    verdicts += _switching_verdicts(doc)
    return verdicts


#: The slot that says what would settle the question.
_SETTLES = "what_settles_it"

_SETTLES_REMEDY = (
    "size the rerun on an aspect the evidence can read (settle_cases lists each), or give this one a step of its own in "
    "next[], which says what a larger set of its cases would show"
)


def _keys_read(text: str) -> list[str]:
    """Each figure key's path in a piece of prose, in order; none where one does not parse, which has its own verdict."""
    try:
        return [key.path for key in keys_in(text)]
    except UnresolvableReference:
        return []


def _settle_verdicts(doc: ReportDoc, report_input: ReportInput) -> Iterator[DocVerdict]:
    """Each figure page one's settling line reads off an aspect with too few cases to say anything."""
    base = compared_with(report_input, doc.compare)
    small = small_aspects(report_input, base) if base is not None else set()
    for index, entry in enumerate(doc.decision):
        if entry.slot != _SETTLES:
            continue
        for path in _keys_read(entry.text):
            for aspect in sorted(small):
                if f".{aspect}." in f".{path}.":
                    fault = (
                        f"rests on {path!r}, and {aspect!r} has too few cases for any comparison on it to say anything"
                    )
                    yield DocVerdict(invariant=8, path=f"decision[{index}].text", fault=fault, remedy=_SETTLES_REMEDY)


def _switching_verdicts(doc: ReportDoc) -> Iterator[DocVerdict]:
    """Each figure the lists of what a switch would change read off a judge's one score for a whole conversation or its
    outcome (``RESERVED_DIM_IDS``). A score of everything at once says nothing a reader can act on beside readings of
    one thing each, and moves with all of them; the full results keep it."""
    for index, entry in enumerate(doc.decision):
        if entry.slot not in FOR_AND_AGAINST:
            continue
        for path in _keys_read(entry.text):
            if RESERVED_DIM_IDS.intersection(path.split(".")):
                fault = f"lists {path!r}, the judge's one score for the whole, among what a switch would change"
                yield DocVerdict(invariant=8, path=f"decision[{index}].text", fault=fault, remedy=_SWITCHING_REMEDY)


_SWITCHING_REMEDY = "it is in the full results; list a reading of one thing (a check, a judged dimension, cost, speed)"


# --- 1. numbers come through figure keys ---------------------------------------------------------------------------


def _claim_ids(doc: ReportDoc) -> list[str]:
    """The document's claim ids that read as names, longest first: never one made only of digits, which reads as a
    number (``literal_numbers``' own rule for an id of digits alone)."""
    return sorted((claim.id for claim in doc.claims if not claim.id.isdecimal()), key=len, reverse=True)


def _allowed_phrases(doc: ReportDoc) -> re.Pattern[str]:
    """What prose may type with its digits beside the snapshot's names: a cost's unit, and the document's own claim
    ids (``c1``), matched in their own case. The appendix names a claim by its id; above it, invariant 5 refuses one,
    so each draws that one verdict."""
    claims = [rf"(?<!\w)(?-i:{re.escape(claim)})(?!\w)" for claim in _claim_ids(doc)]
    return re.compile("|".join([_COST_UNIT.pattern, *claims]), re.IGNORECASE)


def _number_verdicts(doc: ReportDoc, prose: list[tuple[str, str]], forms: PageForms) -> Iterator[DocVerdict]:
    report_input = forms.report_input
    names = {arm.id: arm.name for arm in fact_arms(report_input)}
    for path, text in prose:
        try:
            keys = keys_in(text)
        except UnresolvableReference as refused:
            yield DocVerdict(invariant=1, path=path, fault=str(refused), remedy=_KEY_REMEDY)
            continue
        for key in keys:
            assert key.span is not None
            start, end = key.span
            try:
                render(text[start:end], names, forms=forms)
            except UnresolvableReference as refused:
                yield DocVerdict(invariant=1, path=path, fault=str(refused), remedy=_KEY_REMEDY)
    for path, fault in literal_faults(prose, report_input, allowed=_allowed_phrases(doc)):
        yield DocVerdict(invariant=1, path=path, fault=fault, remedy=_DIGIT_REMEDY)
    for path, fault in unit_faults(prose, report_input, forms=forms):
        yield DocVerdict(invariant=1, path=path, fault=fault, remedy=_UNIT_REMEDY)


# --- 2. every evidence block resolves and renders ------------------------------------------------------------------


def _block_verdicts(doc: ReportDoc, forms: PageForms) -> Iterator[DocVerdict]:
    report_input = forms.report_input
    look: PageLook | None = None
    for index, claim in enumerate(doc.claims):
        for number, evidence in enumerate(claim.evidence):
            path = f"claims[{index}].evidence[{number}]"
            planned = PlannedChart.model_validate(
                {
                    "kind": evidence.block,
                    "title": "",
                    "query": evidence.query,
                    "reference": [{"kind": evidence.reference}] if evidence.reference is not None else [],
                    "emphasis": evidence.emphasis,
                }
            )
            spec, faults = complete_chart(planned, report_input, path, forms=forms)
            faults += chart_faults(path, spec, report_input)
            faults += small_multiple_faults(path, spec)
            if not faults:
                look = look or block_look(report_input, fact_arms(report_input))
                try:
                    resolve_chart(spec, look, title="", forms=forms)
                except UnresolvableReference as refused:
                    faults.append((path, f"is refused by the page, which draws it from this snapshot: {refused}"))
            for at, fault in faults:
                yield DocVerdict(invariant=2, path=at, fault=fault, remedy=_BLOCK_REMEDY)


# --- 3. caveat coverage --------------------------------------------------------------------------------------------


def _landings(doc: ReportDoc) -> Iterator[tuple[str, str, str]]:
    """Every place the document names a caveat: the id, the field path, and the kind of place."""
    for index, caveat in enumerate(doc.confidence.caveats):
        yield caveat.id, f"confidence.caveats[{index}].id", "confidence"
    for index, claim in enumerate(doc.claims):
        for number, named in enumerate(claim.caveats):
            yield named, f"claims[{index}].caveats[{number}]", "claim"
    for index, item in enumerate(doc.method):
        for number, named in enumerate(item.caveats):
            yield named, f"method[{index}].caveats[{number}]", "method"


def _coverage_verdicts(
    doc: ReportDoc, report_input: ReportInput, caveats: Sequence[Caveat | ImpliedCaveat]
) -> Iterator[DocVerdict]:
    reach = {caveat.id: caveat.reach for caveat in caveats}
    landed: dict[str, list[tuple[str, str]]] = {}
    for named, path, place in _landings(doc):
        landed.setdefault(named, []).append((path, place))
    for caveat in caveats:
        if caveat.reach == "method":
            continue  # lands anywhere a caveat may, or nowhere: it does not touch the call's confidence
        places = landed.get(caveat.id, [])
        if any(place in _PLACES[caveat.reach] for _path, place in places):
            continue  # it lands where its reach allows; naming it again elsewhere is the analyst's emphasis
        if not places:
            yield DocVerdict(
                invariant=3,
                path=_HOME,
                fault=f"leaves out the caveat {caveat.id!r}, which code assigns on this snapshot ({caveat.reach} reach)",
                remedy=_CAVEAT_REMEDY[caveat.reach],
            )
            continue
        path, place = places[0]
        yield DocVerdict(
            invariant=3,
            path=path,
            fault=(
                f"names {caveat.id!r} only in a {place}, and a caveat of {caveat.reach} reach lands in "
                f"{' or '.join(sorted(_LANDING_WORDS[where] for where in _PLACES[caveat.reach]))}"
            ),
            remedy=_CAVEAT_REMEDY[caveat.reach],
        )
    first: dict[str, int] = {}
    for index, entry in enumerate(doc.confidence.caveats):
        if entry.id in first:
            yield DocVerdict(
                invariant=3,
                path=f"confidence.caveats[{index}].id",
                fault=f"lists {entry.id!r} again (also at confidence.caveats[{first[entry.id]}])",
                remedy=_REPEAT_REMEDY,
            )
            continue
        first[entry.id] = index
    materiality = caveat_materiality(report_input)
    for index, entry in enumerate(doc.confidence.caveats):
        if entry.checked is None or (not is_analyst_caveat(entry.id) and entry.id not in reach):
            continue  # open, or an id validity refuses
        proved = materiality.get(entry.id)
        if proved is None or not proved.immaterial:
            yield DocVerdict(
                invariant=3,
                path=f"confidence.caveats[{index}].checked",
                fault=f"checks {entry.id!r} immaterial, which code does not prove on this snapshot",
                remedy=_CHECKED_REMEDY,
            )


# --- 4. the confidence form ----------------------------------------------------------------------------------------


def _form_verdicts(doc: ReportDoc) -> Iterator[DocVerdict]:
    form = doc.confidence.form
    open_ids = [caveat.id for caveat in doc.confidence.caveats if caveat.material_if is not None]
    if form == "high" and open_ids:
        yield DocVerdict(
            invariant=4,
            path="confidence.form",
            fault=f"is high while the confidence carries open caveats: {open_ids}",
            remedy=_FORM_REMEDY[form],
        )
    if form == "high_if_immaterial" and not open_ids:
        yield DocVerdict(
            invariant=4,
            path="confidence.form",
            fault="is high_if_immaterial while the confidence carries no open caveat",
            remedy=_FORM_REMEDY[form],
        )


# --- 5. no internal id above the appendix --------------------------------------------------------------------------


def _id_verdicts(
    doc: ReportDoc,
    prose: list[tuple[str, str]],
    report_input: ReportInput,
    caveats: Sequence[Caveat | ImpliedCaveat],
    above_appendix_text: str,
) -> Iterator[DocVerdict]:
    said: dict[str, tuple[str, str]] = {
        identifier: (
            f"the arm id {identifier!r}, which the page prints as {name!r}"
            if kind == "arm"
            else f"the {kind} id {identifier!r}",
            _ID_REMEDY,
        )
        for identifier, (kind, name) in internal_ids(report_input).items()
    }
    named = [caveat.id for caveat in caveats] + [caveat.id for caveat in doc.confidence.caveats]
    for caveat in named:
        if reads_as_id(caveat):
            said.setdefault(caveat, (f"the caveat id {caveat!r}", _ID_REMEDY))
    for slot in get_args(DecisionSlotWord):
        if reads_as_id(slot):
            said.setdefault(slot, (f"the slot word {slot!r}, which titles its entry", _ID_REMEDY))
    shown = {name for names in reader_names(report_input).values() for name in names.values()}
    shown |= {
        name for arm in report_input.arms for name in (arm.id, arm.name, arm.short_name, arm.served_model) if name
    }
    shown |= {printed_arm_name(arm) for arm in report_input.arms} | set(page_arm_names(report_input).values())
    exact: dict[str, tuple[str, str]] = {}
    for example in report_input.examples:
        for kind, identifier in (("trial", example.trial), ("case", example.case)):
            if identifier and identifier not in said and identifier not in shown and reads_as_a_tag(identifier):
                exact.setdefault(identifier, (f"the {kind} id {identifier!r}", _EXAMPLE_REMEDY.format(kind=kind)))
    for claim in _claim_ids(doc):
        if claim not in said and claim not in shown and reads_as_a_tag(claim):
            exact.setdefault(claim, (f"the claim id {claim!r}, which the page never shows", _CLAIM_REMEDY))
    ids = said | exact
    hidden = shown - set(ids)
    above = [(path, text) for path, text in prose if not path.startswith(_APPENDIX)]
    yield from _typed(above, ids, hidden, set(exact), "above the appendix")
    # The page's own words, part by part, so a fault says which part printed the id; what the document's prose typed is
    # its verdict already, at its field. The rest code printed, which no rewording mends.
    typed = {identifier for _path, text in above for identifier in typed_ids(text, ids, hidden, exact=set(exact))}
    printed: set[str] = set()
    for part in above_appendix_text.split("\n\n"):
        found = [one for one in typed_ids(part, ids, hidden, exact=set(exact)) if one not in printed]
        printed.update(found)
        opening = next((line for line in part.splitlines() if line.strip()), "")
        for identifier in found:
            fault = f"types {ids[identifier][0]} on the page above the appendix, in the part that opens {opening[:_OPENING]!r}"
            remedy = ids[identifier][1] if identifier in typed else _CODE_PRINTED_REMEDY
            yield DocVerdict(invariant=5, path=PAGE_PATH, fault=fault, remedy=remedy)


def _typed(
    texts: Sequence[tuple[str, str]], said: dict[str, tuple[str, str]], shown: set[str], exact: set[str], where: str
) -> Iterator[DocVerdict]:
    for path, text in texts:
        for identifier in typed_ids(text, said, shown, exact=exact):
            what, remedy = said[identifier]
            yield DocVerdict(invariant=5, path=path, fault=f"types {what} {where}", remedy=remedy)


# --- 6. Method is present ------------------------------------------------------------------------------------------


def _method_verdicts(doc: ReportDoc) -> Iterator[DocVerdict]:
    if not doc.method:
        yield DocVerdict(invariant=6, path="method", fault="holds no item", remedy=_METHOD_REMEDY)


# --- 8. page one is short, says what luck says, and compares what was compared -------------------------------------

#: A figure key as prose holds it, read past where only the words around it are checked.
_KEY = re.compile(r"\{[^{}]*\}")

#: Each capped part: its field path, the part its remedy is by, its cap on the text as printed and its most sentences
#: (0 for no count).
_Capped = tuple[str, str, str, int, int]


def _capped(doc: ReportDoc) -> Iterator[_Capped]:
    """Every capped text of the document, as written, with its caps."""
    yield "headline", "headline", doc.headline, HEADLINE_CHARS, 0
    for path, text, cap, most in (
        ("lede", doc.lede, LEDE_CHARS, 1),
        ("flag", doc.flag, FLAG_CHARS, 1),
        ("also_tested", doc.also_tested, ALSO_TESTED_CHARS, 2),
    ):
        if text is not None:
            yield path, path, text, cap, most
    for index, test in enumerate(doc.tests):
        yield f"tests[{index}].text", "test", test.text, TEST_CHARS, 2
    for index, entry in enumerate(doc.decision):
        if entry.title is not None:
            yield f"decision[{index}].title", "title", entry.title, TITLE_CHARS, 0
        yield f"decision[{index}].text", "entry", entry.text, ENTRY_CHARS, 2
    for index, caveat in enumerate(doc.confidence.caveats):
        if caveat.material_if is not None:
            yield (
                f"confidence.caveats[{index}].material_if",
                "condition",
                condition_clause(caveat.material_if),
                CONDITION_CHARS,
                1,
            )
        if is_analyst_caveat(caveat.id) and caveat.label is not None:
            yield f"confidence.caveats[{index}].label", "label", caveat.label, LABEL_CHARS, 1


def _page_one_verdicts(doc: ReportDoc, forms: PageForms) -> Iterator[DocVerdict]:
    arms = fact_arms(forms.report_input)
    names = {arm.id: arm.name for arm in arms}

    def printed(text: str) -> str | None:
        try:
            return render(text, names, forms=forms)
        except UnresolvableReference:
            # NOSILENT: a key that reads nothing is invariant 1's verdict at this path; its length is read once it reads.
            return None

    def counted(text: str, said: str) -> int:
        """How long a part prints, each arm it names by its key counted at most NAME_CHARS."""
        named = [render(key, names, forms=forms) for key in _ARM_KEY.findall(text)]
        return len(said) - sum(max(0, len(name) - NAME_CHARS) for name in named)

    for path, part, text, cap, most in _capped(doc):
        if (said := printed(text)) is None:
            continue
        if cap and (length := counted(text, said)) > cap:
            fault = f"is {length} characters as the page prints it, and holds at most {cap}: {said!r}"
            yield DocVerdict(invariant=8, path=path, fault=fault, remedy=_SHORTEN[part])
        elif most and (count := split_sentences(said)[2]) > most:
            limit = "one sentence" if most == 1 else f"at most {_COUNTS[most]} sentences"
            yield DocVerdict(
                invariant=8, path=path, fault=f"is {count} sentences, and holds {limit}", remedy=_SHORTEN[part]
            )
    for index, claim in enumerate(doc.claims):
        if (said := printed(claim.text)) is None:
            continue
        heading = split_sentences(said)[0]
        written = split_sentences(claim.text)[0]
        if (length := counted(written, heading)) > CLAIM_HEADING_CHARS:
            fault = (
                f"opens on a sentence of {length} characters as the page prints it, and the first sentence is the claim's "
                f"heading, which holds at most {CLAIM_HEADING_CHARS}: {heading!r}"
            )
            yield DocVerdict(invariant=8, path=f"claims[{index}].text", fault=fault, remedy=_SHORTEN["claim"])


#: An arm key as prose holds it, whose name a cap counts at most NAME_CHARS of.
_ARM_KEY = re.compile(r"\{arm:[^{}]*\}")


def _decided_on(report_input: ReportInput, arm: str, compared: Collection[str]) -> str | None:
    """The measure page one's table has to hold for a candidate: the one the question is decided on, which is the pass
    rate where its contrast on it is corrected, else the primary judged dimension where that one is; None where neither
    is. With no control nothing is decided, and it is whichever of the two the arms are compared on first, since a
    measure picked for how it came out is the luckiest of many."""
    decided: Collection[str] = {contrast.measure for contrast in report_input.contrasts if contrast.arm == arm}
    if control_arm(report_input) is None:
        decided = compared
    return next((key for key in (TRIAL_PASS_NAME, report_input.primary_judged) if key in decided), None)


#: A small count, as a fault says it.
_COUNTS = {2: "two"}


def _tests_verdicts(doc: ReportDoc, report_input: ReportInput) -> Iterator[DocVerdict]:
    """An aspect whose eval says what it tests and whose line the document leaves out, and a line for no aspect.

    Asked for off the snapshot alone, so an eval of any kind gets its line with nothing written for it beforehand; a
    snapshot that holds no definition (one frozen before it was carried, a template since deleted) asks for none."""
    held = {aspect.id for aspect in report_input.aspects}
    said = {test.aspect for test in doc.tests}
    for index, test in enumerate(doc.tests):
        if test.aspect not in held:
            fault = f"names {test.aspect!r}, which is no aspect of the snapshot; it holds {sorted(held)}"
            yield DocVerdict(invariant=8, path=f"tests[{index}].aspect", fault=fault, remedy=_NO_TEST_REMEDY)
    missing = [aspect.id for aspect in report_input.aspects if aspect.definition and aspect.id not in said]
    if missing:
        example = {
            "aspect": missing[0],
            "text": "A customer asks for a refund past the deadline. Does the agent refuse and say why?",
        }
        fault = f"says nothing of {missing}: a reader who has never seen the eval would ask what each one is"
        remedy = _TESTS_REMEDY.format(example=json.dumps(example, ensure_ascii=False))
        yield DocVerdict(invariant=8, path="tests", fault=fault, remedy=remedy)


def _compare_verdicts(doc: ReportDoc, report_input: ReportInput) -> Iterator[DocVerdict]:
    controlled = control_arm(report_input) is not None
    against, named = (
        compared_with(report_input, doc.compare),
        doc.compare is not None and doc.compare.against is not None,
    )
    # With no arm to read the others against, the first of the pairs the snapshot holds stands in for the example.
    base = against or next((held.control for held in report_input.exploratory if held.control is not None), None)
    if base is None:
        return
    compared = {arm.id: compared_measures(report_input, base, arm.id) for arm in report_input.arms if arm.id != base}
    candidates = [arm for arm, measures in compared.items() if measures]
    role = f"{base!r}, the control" if controlled else repr(base)
    if named and controlled and doc.compare is not None and doc.compare.against != base:
        fault = (
            f"names {doc.compare.against!r}, and this campaign has a control, {base!r}, which every arm is read against"
        )
        yield DocVerdict(invariant=8, path="compare.against", fault=fault, remedy="leave compare.against out")
    if not candidates:
        if named and not controlled:
            fault = f"names {base!r}, which the snapshot compares no arm with"
            yield DocVerdict(invariant=8, path="compare.against", fault=fault, remedy=_AGAINST_REMEDY)
        return
    lead = next((arm for arm in candidates if arm in doc.recommends), candidates[0])
    example = {"arms": [lead], "measures": compared[lead][:1], **({} if against else {"against": base})}
    if deciding := _decided_on(report_input, lead, compared[lead]):
        example["measures"] = [deciding]
    remedy = _COMPARE_REMEDY.format(example=json.dumps(example, ensure_ascii=False))
    if doc.compare is None:
        fault = f"is null, and the snapshot compares {candidates} with {role}: page one shows no table"
        yield DocVerdict(invariant=8, path="compare", fault=fault, remedy=remedy)
        return
    if against is None:
        fault = "is unset, and this campaign names no control and marks no reference arm: page one shows no table"
        yield DocVerdict(invariant=8, path="compare.against", fault=fault, remedy=_AGAINST_REMEDY)
        return
    for index, arm in enumerate(doc.compare.arms):
        if arm == base:
            fault = f"names {role}, which every row already reads against"
            yield DocVerdict(invariant=8, path=f"compare.arms[{index}]", fault=fault, remedy=remedy)
        elif arm in compared and not set(doc.compare.measures) & set(compared[arm]):
            fault = f"names {arm!r}, which the snapshot compares with {role} on none of {doc.compare.measures}"
            yield DocVerdict(invariant=8, path=f"compare.arms[{index}]", fault=fault, remedy=remedy)
    known = compared_measures(report_input, base)
    for index, measure in enumerate(doc.compare.measures):
        if measure not in known:
            fault = f"names {measure!r}, which the snapshot compares no arm on; it compares {known}"
            yield DocVerdict(invariant=8, path=f"compare.measures[{index}]", fault=fault, remedy=remedy)
    decided = {
        arm: key
        for arm in doc.compare.arms
        if (key := _decided_on(report_input, arm, compared.get(arm, []))) is not None
    }
    if missing := sorted(set(decided.values()) - set(doc.compare.measures)):
        arm = next(arm for arm, key in decided.items() if key == missing[0])
        shown = json.dumps({"arms": [arm], "measures": [missing[0], *doc.compare.measures[:1]]}, ensure_ascii=False)
        fault = f"leaves out {missing}, " + (
            "which the question is decided on: page one would show only what it was not"
            if controlled
            else "which every arm was graded on: page one would show only a measure picked for how it came out"
        )
        yield DocVerdict(
            invariant=8, path="compare.measures", fault=fault, remedy=_DECIDING_REMEDY.format(example=shown)
        )
    left = [arm for arm in compared if arm not in doc.compare.arms]
    # With no control, code says under the table what each arm left out came to.
    if controlled and left and doc.also_tested is None:
        fault = f"is null, and page one's table leaves out {left}, which a reader would not know was tested"
        yield DocVerdict(invariant=8, path="also_tested", fault=fault, remedy=_LEFT_OUT_REMEDY)
