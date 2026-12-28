"""The one report-document page builder: a document and the report input it was written from, to the page.

:func:`build` lays the page out in its fixed order; what each part says is the document's, and every part no analyst
writes is code's. It reads the document as written: nothing here reads ``story``, and a slot's word, a claim's weight
and a block's kind each set only how that one part looks (its title, its type size, what it draws), never which parts
the page has or their order.

**Part by part:**

- *Stopped*: where a run the document was written over did not finish, code's line saying what stopped and what is
  there is no verdict (``ReportInput.caveats.unfinished``), first under the masthead, before a draft's line and the
  document's headline: the one decision every surface asks
  (:func:`~threetears.evals.analysis.run_ending.stopped_short`).
- *Masthead*: code's (GENERATOR §2.1: the campaign's kind, the system under test, the counts and the run date, counts
  and date as figure keys where the input holds the figure), its keys written out. *Draft*: a page its editor's review did not clear says so first, under the masthead, in code's
  one line (:func:`~threetears.evals.analysis.report.doc_page.model.draft_line`), its open findings listed in the
  appendix; the caller says which a page is (``draft``), from the stored document's
  :attr:`~threetears.evals.kernel.report_doc.EvalReportDoc.draft`. *Headline*, *lede*, *flag*, *also tested*: the document's prose, every figure key written out
  (:func:`~threetears.evals.analysis.report.figure_keys.render`).
- *Strip*: what to do, how sure, what switching costs and what would change this, in a line or two each: code's, or the
  entry or caveat of the document that says it (:mod:`~threetears.evals.analysis.report.doc_page.strip`).
- *Comparison*: page one's table of what the document's ``compare`` names, every value code's
  (:mod:`~threetears.evals.analysis.report.doc_page.compare`).
- *Tests*: what each aspect tests, in the document's order, with code's count of the checks a pass takes.
- *Decision*: what is gained, what is lost, then the other entries in the document's order, each opened by its own
  lead-in, else its slot word's title, under code's heading saying what they are read about.
- *Confidence*: the form in code's words, then the caveats in code's order, those of one cause in one line
  (:mod:`~threetears.evals.analysis.report.doc_page.caveats`): each its sentence (code's for a caveat code assigns, the
  analyst's for an ``analyst:`` one), then the analyst's condition, or code's checked line where code proved it
  immaterial (:func:`~threetears.evals.analysis.report.call.caveat_materiality`).
- *Claims*: in the document's order, each its first sentence as its heading and the rest as text under it, with the labels of the caveats the document lands beside it (as the
  confidence labels them), each distinct label once, so a caveat landed on a claim is one its reader and the editor
  see; a label several share says how many and the arms their records name. Each evidence block is
  completed and drawn by the code ``block_render`` uses:
  :func:`~threetears.evals.analysis.report.block_spec.complete_chart`, then
  :func:`~threetears.evals.analysis.report.parts.resolve.chart_and_ranges` under
  :func:`~threetears.evals.analysis.report.block_spec.block_look` (the arms in the input's order, nothing
  recommended), so a block on the page is the block the analyst saw drawn, value for value.
- *Explore*: a table of the document's prose rows. *Next steps*: after the claims.
- *Appendix*: the arms key, the arms ``recommends`` names marked; every table the input holds
  (:func:`~threetears.evals.analysis.report.parts.full_results.every_table`), what was left out and why, Method
  (each term with the labels of the caveats landed on it), the editor's findings left open, and the made line.

**Strict, or reading.** Generation builds strict: a figure key that does not resolve, a block that does not complete
or draw, a caveat code neither assigns nor proves immaterial where the document says it checked, or an arm
recommended that the input does not hold, is refused (:class:`~threetears.evals.analysis.errors.UnresolvableReference`,
naming the field path). A stored document is read with ``strict=False``, and degrades instead, because a page a
reader opens again must still open after its input or the package moved under it: a key that no longer resolves
prints ``—``; a block that no longer draws as its kind prints as a table of its values, else as its
caption alone, each with code's line saying so; and the page carries one note to regenerate. A document that no longer
validates never reaches here: its stored record is refused by its version first
(:class:`~threetears.evals.kernel.report_doc.EvalReportDoc`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.report.block_spec import block_look, complete_chart
from threetears.evals.analysis.report.blocks import TableBlock, TableCell, TableColumn
from threetears.evals.analysis.report.doc_page.caveats import (
    RankedCaveat,
    caveat_label,
    caveat_line,
    code_condition,
    page_order,
    says_nothing,
)
from threetears.evals.analysis.report.doc_page.compare import compare_table, compared_with
from threetears.evals.analysis.report.doc_page.stopped import stopped_method, stopped_said
from threetears.evals.analysis.report.keys.luck import contrast_luck
from threetears.evals.analysis.report.keys.reads import cost_basis
from threetears.evals.analysis.report.luck_words import RangeRead, range_levels
from threetears.evals.analysis.report.doc_page.strip import from_the_document, month_words, switching_costs, what_to_do
from threetears.evals.analysis.report.doc_page.model import (
    DocCaveatLine,
    DocCheck,
    DocClaim,
    DocCompare,
    DocConfidence,
    DocEntry,
    DocEvidence,
    DocFinding,
    DocNext,
    DocOmitted,
    DocPage,
    DocStripPart,
    DocTerm,
    DocTest,
)
from threetears.evals.analysis.report.doc_page.words import (
    MONTH_SAID,
    MONTH_TERM,
    RANGES_TERM,
    RUNS_TERM,
    TABLE_TERM,
    CHANGE_IF,
    CLAIM_WORD,
    CONFIDENCE_SAID,
    DEGRADED_BLOCK,
    DEGRADED_PAGE,
    DEGRADED_TABLE,
    EXPLORE_HEADERS,
    EXPLORE_TITLE,
    FOR_AND_AGAINST,
    OPTIONS_DIFFER,
    PAGE_WORD,
    SEVERITY_WORDS,
    SLOT_TITLES,
    SLOT_TITLES_NO_CONTROL,
    STRIP_TITLES,
    SURE_SAID,
    SWITCH_FROM,
    SWITCH_TO,
    TESTS_CASES,
    TESTS_CHECKS,
    TESTS_SAID,
    UNRESOLVED,
)
from threetears.evals.analysis.report.keys.names import input_check_name
from threetears.evals.analysis.report.keys.resolve import format_figure, is_figure_key, render, resolve
from threetears.evals.analysis.report.md_parts import one_line
from threetears.evals.analysis.report.unit_once import interval_beside
from threetears.evals.kernel.metrics import goal_check_of
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.parts.full_results import every_table
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.parts.model import (
    WRITER_SECTION,
    PageChart,
    PageMasthead,
)
from threetears.evals.analysis.report.parts.resolve import as_drawn, chart_and_ranges
from threetears.evals.analysis.report.parts.tables import arms_key
from threetears.evals.analysis.report.parts.words import REFERENCE_TEMPLATE, explains_strict_intervals
from threetears.evals.analysis.report.call import (
    Caveat,
    CaveatTouch,
    ImpliedCaveat,
    Materiality,
    caveat_materiality,
    caveat_touches,
    every_caveat,
)
from threetears.evals.analysis.report_input import Aspect, ReportInput
from threetears.evals.analysis.report.doc_page.prose import reads_as_a_tag, split_sentences
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.style import humanize, measure_name
from threetears.evals.kernel.report_doc import (
    DecisionEntry,
    DocCaveat,
    Evidence,
    ReportDoc,
    ReportFinding,
    is_analyst_caveat,
)
from threetears.evals.kernel.chart_query import ChartSpec, PlannedChart

#: The entry points, with their callers: :func:`build`, for the writing loop's editor (the page text); the store gate
#: (``analysis/report/doc_page/store.py``), the one checker, which builds a draft's page strict for the analyst's
#: ``report_check`` and the loop alike; and the report writer (``actions/report_writing.py``, the page it stores).
#: :func:`written_prose`, for a surface that prints one piece of a stored document's prose without its page: the
#: campaign listing's headline (``analysis/report/doc_page/store.py``'s :func:`stored_headline`).
__all__ = ["build", "entry_names", "written_prose"]

#: A figure key in the document's prose, as the figure keys' grammar spells one: ``{path|filter}``.
_KEY = re.compile(r"\{[^{}]*\}")

#: A figure key that prints a caveat's own words (``{caveats.latency}``), and the caveat it prints.
_CAVEAT_KEY = re.compile(r"\{caveats\.([^{}|]+)(?:\|[^{}]*)?\}")

#: The kind of block a block that no longer draws as its own falls back to: a table of its values.
_TABLE = "table"

#: How the explore table orders its rows.
_EXPLORE_ORDER = "as the report lists them"


@dataclass
class _Reader:
    """One page's reading of its document: strict, refusing what does not resolve, or not, noting each path that
    degraded; each key written in the page's forms, on the input they were built from; and how the ranges its charts draw
    are read, where no head says it (``ranges``)."""

    arm_names: Mapping[str, str]
    strict: bool
    forms: PageForms
    degraded: list[str] = field(default_factory=list)
    ranges: list[RangeRead] = field(default_factory=list)

    @property
    def report_input(self) -> ReportInput:
        """The input the page's keys and blocks read: its forms', so no key reads one input in another's forms."""
        return self.forms.report_input

    def refuse(self, path: str, why: str) -> None:
        """Refuse in strict mode; note the path otherwise.

        :raises UnresolvableReference: Strict.
        """
        if self.strict:
            raise UnresolvableReference(f"{path} {why}")
        self.degraded.append(path)

    def written(self, text: str, path: str) -> str:
        """Prose with its figure keys written out; reading, a key that no longer resolves prints ``—``."""
        try:
            return render(text, self.arm_names, forms=self.forms)
        except UnresolvableReference as refused:
            self.refuse(path, f"does not resolve on this input: {refused}")
        return _KEY.sub(lambda key: self._one_key(key.group(0)), text)

    def _one_key(self, key: str) -> str:
        try:
            return render(key, self.arm_names, forms=self.forms)
        except UnresolvableReference:
            # NOSILENT: reading a stored document only (strict refused above); the page prints the key as
            # unresolved and carries the one note to regenerate, which `written` recorded for this field.
            return UNRESOLVED


def written_prose(text: str, report_input: ReportInput) -> str:
    """One piece of a stored document's prose as its page prints it: every figure key written out, each arm by its
    name and tag (:func:`~threetears.evals.analysis.report.figure_keys.render`), by the page's own reading rule, so a
    key that no longer resolves prints ``—``, never its braces.

    :param text: The prose, as the document holds it (its keys unresolved).
    :param report_input: The report input of the snapshot the document was written from.
    :return: The prose with every key written out.
    """
    # One piece of prose is read off its page, which is never built here (a listing prints a headline alone), so it
    # reads in forms of its own, built from its input as its page builds them.
    reader = _Reader(
        arm_names={arm.id: arm.name for arm in fact_arms(report_input)},
        strict=False,
        forms=PageForms.of(report_input),
    )
    return reader.written(text, "prose")


#: The masthead's kind, by what the campaign is (GENERATOR §2.1).
_KIND_LABELS = {
    "change": "Change · control vs candidates",
    "choice": "Choice · candidates compared",
    "measurement": "Measurement · one arm",
}


def _resolves(key: str, report_input: ReportInput) -> bool:
    try:
        resolve(key, report_input)
    except UnresolvableReference:
        return False
    return True


def _first_resolving(keys: Sequence[str], report_input: ReportInput) -> str | None:
    return next((key for key in keys if _resolves(key, report_input)), None)


def _noun(noun: str, count: object) -> str:
    """``noun`` as a count of ``count`` takes it: singular for one, plural (an ``s``) for none or more than one."""
    return noun if count == 1 else f"{noun}s"


def _keyed_noun(key: str, noun: str, report_input: ReportInput) -> str:
    """``noun`` as the count ``key`` resolves to takes it (:func:`_noun`)."""
    return _noun(noun, resolve(key, report_input).value)


def _masthead_counts(report_input: ReportInput, kind: str) -> str:
    """The masthead's counts, as figure keys where they resolve: the arms, the control by the name the page prints for
    it (never its label, which the page's own check refuses where the two differ, #1632), then the tasks or aspects, then the cases;
    each noun singular where its count is one (``vs 1 candidate``, ``× 1 repeat``)."""
    counts: list[str] = []
    if kind == "change":
        name = next((arm.name for arm in fact_arms(report_input) if arm.role == "control"), None)
        candidates = _keyed_noun("n_candidates", "candidate", report_input)
        counts.append(f"{name} vs {{n_candidates}} {candidates}" if name else f"{{n_candidates}} {candidates}")
    elif kind == "choice":
        counts.append(f"{len(report_input.arms)} arms")
    if report_input.tasks:
        counts.append(f"{len(report_input.tasks)} {_noun('task', len(report_input.tasks))}")
    elif len(report_input.aspects) > 1:
        counts.append(f"{len(report_input.aspects)} aspects")
    elif aspect := _first_resolving(("aspect.name", "aspect.id"), report_input):
        counts.append(f"{{{aspect}}}")
    if _resolves("cases", report_input) and _resolves("repeats", report_input):
        cases = _keyed_noun("cases", "case", report_input)
        counts.append(f"{{cases}} {cases} × {{repeats}} {_keyed_noun('repeats', 'repeat', report_input)}")
    return " · ".join(counts)


def _masthead(reader: _Reader) -> PageMasthead:
    """GENERATOR §2.1: kind · system under test · counts · run date, each key written out."""
    report_input = reader.report_input
    meta = report_input.meta
    if len({arm.id for arm in report_input.arms}) <= 1:
        kind = "measurement"
    else:
        kind = "change" if any(arm.role == "control" for arm in report_input.arms) else "choice"
    # As the editor and the judge read it (doc_page_text), so a recorded review keeps its key: a reader's page dates it
    # and names each part once where it prints it (masthead_parts).
    return PageMasthead(
        kind=_KIND_LABELS[kind],
        system=meta.behavior or meta.campaign,
        counts=reader.written(_masthead_counts(report_input, kind), "masthead.counts"),
        run_date=reader.written("{meta.run_date}" if meta.run_date else "", "masthead.run_date"),
        synthetic=bool(meta.synthetic),
    )


@dataclass(frozen=True)
class _Labels:
    """Each caveat's label wherever the document names it: code's for a caveat code assigns, else the analyst's from
    the confidence that declares it."""

    reader: _Reader
    look: PageLook
    against: str | None
    silent: frozenset[str]
    code: Mapping[str, Caveat | ImpliedCaveat]
    touches: Mapping[str, CaveatTouch]
    declared: Mapping[str, str]

    def label(self, caveat_id: str, path: str) -> str:
        """One caveat's label; strict refuses a caveat neither code's nor the analyst's, reading prints ``—``.

        :raises UnresolvableReference: Strict, and the caveat is neither one code assigns nor a declared analyst one.
        """
        assigned = self.code.get(caveat_id)
        if assigned is not None:
            return caveat_label([assigned], self.reader.report_input, self.look, against=self.against)
        own = self.declared.get(caveat_id)
        if is_analyst_caveat(caveat_id) and own is not None:
            # The analyst's label is the document's prose, so its figure keys are written out as every other field's.
            return self.reader.written(own, path)
        self.reader.refuse(path, f"names caveat {caveat_id!r}, which code does not assign on this input")
        return self.reader.written(own, path) if own is not None else UNRESOLVED

    def landed(self, caveat_ids: Sequence[str], path: str, *, printed: str = "") -> list[str]:
        """The labels of the caveats a claim or a Method item names, in its order, those of one cause in one label, as
        page one says them (:func:`~threetears.evals.analysis.report.call.caveat_touches`), and each label once.

        A caveat whose own words the item's text prints by its key (``printed``: ``{caveats.latency}``) is read, so a
        caveat neither code's nor the analyst's is still refused, and not labelled again beside the words that say it.
        """
        said = set(_CAVEAT_KEY.findall(printed))
        causes: dict[str, list[str]] = {}
        labels: dict[str, str] = {}
        for index, caveat_id in enumerate(caveat_ids):
            if caveat_id in self.silent:
                continue
            labels[caveat_id] = self.label(caveat_id, f"{path}[{index}]")
            if caveat_id not in said:
                touch = self.touches.get(caveat_id)
                causes.setdefault(touch.cause if touch is not None else caveat_id, []).append(caveat_id)
        return list(dict.fromkeys(self._of_one_cause(held, labels) for held in causes.values()))

    def _of_one_cause(self, caveat_ids: Sequence[str], labels: Mapping[str, str]) -> str:
        distinct = [one for one in dict.fromkeys(caveat_ids) if one not in self.silent]
        if len(distinct) == 1:
            return labels[distinct[0]]
        held = [self.code[one] for one in distinct]
        return caveat_label(held, self.reader.report_input, self.look, against=self.against)


def _labels(doc: ReportDoc, reader: _Reader, look: PageLook) -> _Labels:
    against = compared_with(reader.report_input, doc.compare)
    return _Labels(
        reader=reader,
        look=look,
        against=against,
        silent=says_nothing(doc, reader.report_input),
        code={caveat.id: caveat for caveat in every_caveat(reader.report_input)},
        touches=caveat_touches(reader.report_input, against),
        declared={caveat.id: caveat.label for caveat in doc.confidence.caveats if caveat.label is not None},
    )


def _checked_line(caveat: DocCaveat, path: str, reader: _Reader, materiality: Mapping[str, Materiality]) -> str:
    """Code's line for a caveat it proved immaterial; strict refuses one it does not prove so."""
    held = materiality.get(caveat.id)
    if held is None or held.checked is None:
        reader.refuse(f"{path}.checked", "is checked immaterial, which code does not prove on this input")
        return UNRESOLVED
    return held.checked


def _caveat(
    ranked: RankedCaveat, doc: ReportDoc, reader: _Reader, labels: _Labels, materiality: Mapping[str, Materiality]
) -> DocCaveatLine:
    """One line of the caveats: one caveat, or the several it says together. Its condition is the document's, or code's
    for its kind where the document lands it beside a claim alone, with none."""
    stated = {caveat.id: (f"confidence.caveats[{at}]", caveat) for at, caveat in enumerate(doc.confidence.caveats)}
    said = [labels.label(one, f"{stated[one][0]}.id" if one in stated else "claims") for one in ranked.ids]
    assigned = [labels.code[one] for one in ranked.ids if one in labels.code]
    held = [stated[one] for one in ranked.ids if one in stated]
    landed = any(caveat.material_if is not None for _, caveat in held)
    # Only code's caveats are said together, so a line of several is one code words whole.
    label = said[0]
    if assigned:
        label = caveat_label(
            assigned, reader.report_input, labels.look, against=labels.against, only=ranked.only, why=landed
        )
    if held and held[0][1].checked is not None:
        lines = dict.fromkeys(_checked_line(caveat, path, reader, materiality) for path, caveat in held)
        return DocCaveatLine(label=label, text=" ".join(lines), checked=True)
    conditions = [
        reader.written(caveat.material_if, f"{path}.material_if")
        for path, caveat in held
        if caveat.material_if is not None
    ]
    return caveat_line(label, conditions or [code_condition(caveat) for caveat in assigned])


def _confidence(
    doc: ReportDoc,
    reader: _Reader,
    labels: _Labels,
    order: tuple[Sequence[RankedCaveat], Sequence[RankedCaveat]],
    *,
    luck: bool,
) -> DocConfidence:
    """How sure the call is and its caveats in code's order. Where the page's table states a luck figure it says how sure
    each gap is, so the form is said lightly, with the fold; where none does, the strip says the form."""
    materiality = caveat_materiality(reader.report_input)
    leads, rest = order
    form = doc.confidence.form
    return DocConfidence(
        form=form,
        words=CONFIDENCE_SAID[form],
        sure="" if luck or form == "low" else SURE_SAID[form],
        leads=[_caveat(caveat, doc, reader, labels, materiality) for caveat in leads],
        rest=[_caveat(caveat, doc, reader, labels, materiality) for caveat in rest],
        weighty=any(caveat.could_reverse for caveat in rest),
    )


def _still_unsaid(caveats: Sequence[Sequence[str]], leads: Sequence[RankedCaveat]) -> list[list[str]]:
    """The caveats each claim lands, less those page one says in full and those an earlier claim carries: a caveat read
    once is read, and the same line under three claims is three lines nobody reads."""
    said = {one for lead in leads for one in lead.ids}
    left: list[list[str]] = []
    for landed in caveats:
        left.append([one for one in landed if one not in said])
        said |= set(landed)
    return left


def _tests_title(doc: ReportDoc, report_input: ReportInput, forms: PageForms, *, table: bool) -> str:
    """How many tests, and on how many cases, where every arm ran as many of each and no table says it; empty where the
    document says none."""
    if not doc.tests:
        return ""
    form = "one" if len(doc.tests) == 1 else "many"
    held = {aspect.id: aspect for aspect in report_input.aspects}
    depths = [(held[test.aspect].depth if test.aspect in held else None) or {} for test in doc.tests]
    # Said for every test or for none: one whose cases the input does not count could have run any number.
    ran = {depth.cases for by_arm in depths for depth in by_arm.values()} if all(depths) else set()
    title = TESTS_SAID[form].format(count=forms.count(len(doc.tests)).text)
    return title + (TESTS_CASES[form].format(cases=forms.count(ran.pop()).text) if len(ran) == 1 and not table else "")


def _tests(doc: ReportDoc, report_input: ReportInput, reader: _Reader, forms: PageForms) -> list[DocTest]:
    held = {aspect.id: aspect for aspect in report_input.aspects}
    return [
        DocTest(
            aspect=label_case(held[test.aspect].name or test.aspect if test.aspect in held else test.aspect),
            text=reader.written(test.text, f"tests[{index}].text"),
            checks=_checks_met(held.get(test.aspect), forms),
        )
        for index, test in enumerate(doc.tests)
    ]


def _checks_met(aspect: Aspect | None, forms: PageForms) -> str:
    """How many checks a trial on the aspect has to meet: each check code runs and each judged dimension a pass counts."""
    rule = aspect.pass_rule if aspect is not None else None
    count = len(rule.checks) + len(rule.dimensions) if rule is not None else 0
    if not count:
        return ""
    return TESTS_CHECKS["one" if count == 1 else "many"].format(count=forms.count(count).text)


def _entries_title(doc: ReportDoc, report_input: ReportInput, look: PageLook) -> str:
    """The heading over page one's entries, which names what they are read about; empty where none says what is gained or
    lost, since a heading that promises a change over "What is tangled" promises what is not there."""
    if not any(entry.slot in FOR_AND_AGAINST for entry in doc.decision):
        return ""
    if len(report_input.arms) < 2:
        return ""  # one arm: nothing to switch to, and no options to differ
    base = report_input.base_arm
    if base is None or base.role != "control":
        return OPTIONS_DIFFER
    others = [arm.id for arm in report_input.arms if arm.id != base.id]
    # An arm the input does not hold, or the control itself, is the comparison's fault to report (its invariant names
    # `compare.arms`), so the heading is read over the arms that are there, as the table is.
    arms = [arm for arm in doc.compare.arms if arm in others] if doc.compare is not None else others
    if len(arms) == 1:
        return SWITCH_TO.format(arm=look.arm(arms[0]).name)
    return SWITCH_FROM.format(control=look.arm(base.id).name)


def _slot_titles(report_input: ReportInput) -> Mapping[str, str]:
    """The title each slot prints where the analyst wrote none: with no control, the words for options that differ."""
    base = report_input.base_arm
    return SLOT_TITLES if base is not None and base.role == "control" else SLOT_TITLES | SLOT_TITLES_NO_CONTROL


def _ranges_method(report_input: ReportInput, drawn: Sequence[RangeRead]) -> list[DocTerm]:
    """The level each range of a change on the page is read at, which no head states: the likely ranges the input holds,
    and the ones its charts draw that are none (``drawn``); nothing where there is no range."""
    likely = [
        (read.kind, read.adjusted, read.range_level)
        for contrast in report_input.every_contrast
        if (read := contrast_luck(report_input, contrast)) is not None and read.range is not None
    ]
    said = range_levels([*likely, *drawn])
    return [DocTerm(term=RANGES_TERM, text=said, caveats=[])] if said else []


def _month_method(report_input: ReportInput, forms: PageForms) -> list[DocTerm]:
    """What every figure a month on the page multiplies, said once in Method; nothing where the campaign states no
    volume or the input no cost, which leaves the page no such figure."""
    volume, basis = report_input.meta.volume_per_month, cost_basis(report_input)
    if volume is None or not basis.source:
        return []
    return [
        DocTerm(term=MONTH_TERM, text=MONTH_SAID.format(**month_words(volume, basis.noun, forms)), caveats=[]),
    ]


def _strip_titles(doc: ReportDoc, report_input: ReportInput) -> dict[int, str]:
    """The entries the strip under the headline prints, by index, each with the title it prints there."""
    rerun, first, change = from_the_document(doc, controlled=_controlled(report_input))
    titles = {first: STRIP_TITLES["rerun" if rerun else "do"], change: STRIP_TITLES["change"]}
    return {index: title for index, title in titles.items() if index is not None}


def _controlled(report_input: ReportInput) -> bool:
    base = report_input.base_arm
    return base is not None and base.role == "control"


def _strip(
    doc: ReportDoc,
    reader: _Reader,
    look: PageLook,
    compared: DocCompare | None,
    sure: str,
    condition: str,
) -> list[DocStripPart]:
    """The four answers under the headline, each only where something supplies it (:mod:`~threetears.evals.analysis.
    report.doc_page.strip`)."""
    report_input, controlled = reader.report_input, _controlled(reader.report_input)
    rerun, first, change = from_the_document(doc, controlled=controlled)
    base = compared_with(report_input, doc.compare)

    def entry(index: int) -> str:
        return reader.written(doc.decision[index].text, f"decision[{index}].text")

    if first is not None:
        do = entry(first)
    elif rerun:
        do = reader.written(doc.next[0].settles, "next[0].settles") if doc.next else ""
    else:
        do = what_to_do(doc, look, base if controlled else None)
    cost = ""
    if doc.compare is not None and compared is not None and base is not None:
        arms = [arm for arm in doc.compare.arms if arm != base]
        measures = doc.compare.measures
        cost = switching_costs(report_input, base, arms, measures, look, controlled=controlled, forms=reader.forms)
    if change is not None:
        flips = entry(change)
    else:
        flips = CHANGE_IF.format(condition=condition) if condition else ""
    parts = [
        ("do", STRIP_TITLES["rerun" if rerun else "do"], do),
        ("sure", STRIP_TITLES["sure"], sure),
        ("cost", STRIP_TITLES["cost" if controlled else "cost_choice"], cost),
        ("change", STRIP_TITLES["change"], flips),
    ]
    return [
        DocStripPart.model_validate({"key": key, "title": title, "text": text}) for key, title, text in parts if text
    ]


def _condition(doc: ReportDoc, confidence: DocConfidence, leads: Sequence[RankedCaveat]) -> tuple[str, DocConfidence]:
    """What would make the first caveat that could reverse the call do so, in the document's words, and the confidence
    with it said there and not again beside the caveat. One whose words finish no "if" keeps them, and the next is read.
    Empty where the document gives none, since code's own condition says what a kind of caveat is, never what would move
    this call."""
    stated = {caveat.id for caveat in doc.confidence.caveats if caveat.material_if is not None}
    for place, (ranked, line) in enumerate(zip(leads, confidence.leads, strict=True)):
        if ranked.could_reverse and stated & set(ranked.ids) and line.text and not line.checked:
            said = [*confidence.leads]
            said[place] = line.model_copy(update={"text": ""})
            return line.text, confidence.model_copy(update={"leads": said})
    return "", confidence


#: How much of an entry's text tells it from another entry printed under the same title.
_OPENING_CHARS = 40


def entry_names(doc: ReportDoc, report_input: ReportInput) -> list[str]:
    """What names each of page one's entries to someone reading the page, in the order the document writes them: its
    printed title in quotes, and where two entries print one title, how each begins.

    The page prints the entries in another order than the document writes them (what is gained and lost first), so
    an index into ``decision`` names one entry to whoever holds the document and another to whoever reads the page.
    A title is the same to both.

    :param doc: The document.
    :param report_input: The report input of the snapshot it was written from.
    :return: One name per entry of ``doc.decision``, in its order. A key that does not resolve prints as the page
        prints it reading a stored document.
    """
    reader = _Reader(
        arm_names={arm.id: arm.name for arm in fact_arms(report_input)},
        strict=False,
        forms=PageForms.of(report_input),
    )
    slots, strip = _slot_titles(report_input), _strip_titles(doc, report_input)
    titles = [strip.get(index) or _lead_in(entry, index, reader, slots) for index, entry in enumerate(doc.decision)]
    names = []
    for index, (entry, title) in enumerate(zip(doc.decision, titles, strict=True)):
        name = f'"{title}"'
        if titles.count(title) > 1:
            opening = reader.written(entry.text, f"decision[{index}].text")[:_OPENING_CHARS].rstrip()
            name += f' (the one that begins "{opening}")'
        names.append(name)
    return names


def _entries(doc: ReportDoc, report_input: ReportInput, reader: _Reader) -> list[DocEntry]:
    """Page one's entries but the ones the strip says, what is gained and what is lost first: the headline's own
    reasons, straight under it."""
    titles, strip = _slot_titles(report_input), _strip_titles(doc, report_input)
    said = [
        DocEntry(
            key=entry.slot,
            title=_lead_in(entry, index, reader, titles),
            text=reader.written(entry.text, f"decision[{index}].text"),
        )
        for index, entry in enumerate(doc.decision)
        if index not in strip
    ]
    return sorted(
        said,
        key=lambda entry: FOR_AND_AGAINST.index(entry.key) if entry.key in FOR_AND_AGAINST else len(FOR_AND_AGAINST),
    )


def _lead_in(entry: DecisionEntry, index: int, reader: _Reader, titles: Mapping[str, str]) -> str:
    """An entry's bold lead-in: the analyst's own, less a colon it wrote (the page writes it), else its slot word's."""
    if entry.title is None:
        return titles[entry.slot]
    return reader.written(entry.title, f"decision[{index}].title").rstrip(" :.")


def _planned(kind: str, evidence: Evidence, *, reference: bool) -> PlannedChart:
    return PlannedChart.model_validate(
        {
            "kind": kind,
            "title": "",
            "query": evidence.query,
            "reference": [{"kind": evidence.reference}] if reference and evidence.reference is not None else [],
            "emphasis": evidence.emphasis,
        }
    )


def _drawn(
    planned: PlannedChart, path: str, reader: _Reader, look: PageLook, title: str
) -> tuple[ChartSpec, PageChart]:
    """A block completed and drawn, as ``block_render`` draws it.

    :raises UnresolvableReference: It does not complete, or the page cannot draw it from the input.
    """
    spec, faults = complete_chart(planned, reader.report_input, path, forms=reader.forms)
    if faults:
        raise UnresolvableReference("; ".join(f"{at} {why}" for at, why in faults))
    chart, ranges = chart_and_ranges(spec, look, title="", fallback_title=title, forms=reader.forms)
    reader.ranges.extend(ranges)
    return spec, chart


def _evidence(evidence: Evidence, path: str, reader: _Reader, look: PageLook) -> DocEvidence:
    caption = reader.written(evidence.caption, f"{path}.caption")
    title = one_line(caption)
    degraded = ""
    drawn: tuple[ChartSpec, PageChart] | None = None
    try:
        drawn = _drawn(_planned(evidence.block, evidence, reference=True), path, reader, look, title)
    except UnresolvableReference as refused:
        reader.refuse(path, f"is a {evidence.block!r} block the page cannot draw on this input: {refused}")
    if drawn is None:
        try:
            drawn = _drawn(_planned(_TABLE, evidence, reference=False), path, reader, look, title)
            degraded = DEGRADED_TABLE
        except UnresolvableReference:
            # NOSILENT: reading a stored document only (strict refused above); the block prints its caption alone
            # under code's line saying so, and the page carries the one note to regenerate.
            degraded = DEGRADED_BLOCK
    if drawn is None:
        return DocEvidence(
            block=evidence.block,
            chart=None,
            caption=caption,
            level="",
            unit="",
            domain="",
            reference="",
            degraded=degraded,
        )
    spec, chart = drawn
    level, axis = as_drawn(chart.chart, spec)
    return DocEvidence(
        block=evidence.block,
        chart=chart,
        caption=caption,
        level=level,
        unit=spec.unit,
        # The axis's ends are what the chart declares it drawn over, each as the page prints a declared value.
        domain=interval_beside(*(reader.forms.declared(end).text for end in axis)) if axis else "",
        reference=_reference(spec, reader.forms),
        degraded=degraded,
    )


def _reference(spec: ChartSpec, forms: PageForms) -> str:
    """A block's reference line and the figure it sits at, read on the page's input in its forms; empty for none."""
    if not spec.reference:
        return ""
    line = spec.reference[0]
    return REFERENCE_TEMPLATE.format(
        kind=label_case(humanize("dimension", line.kind)),
        value=format_figure(resolve(line.key, forms.report_input), forms=forms),
    )


def _explore(doc: ReportDoc, reader: _Reader) -> TableBlock | None:
    if not doc.explore:
        return None
    rows = [
        {key: TableCell(value=reader.written(getattr(row, key), f"explore[{index}].{key}")) for key in EXPLORE_HEADERS}
        for index, row in enumerate(doc.explore)
    ]
    return TableBlock(
        section=WRITER_SECTION,
        name="explore",
        title=EXPLORE_TITLE,
        columns=[TableColumn(key=key, header=header) for key, header in EXPLORE_HEADERS.items()],
        rows=rows,
        order=_EXPLORE_ORDER,
        total_rows=len(rows),
    )


#: An engine key in an editor's finding, as the editor quoted it: a dotted figure path, in backticks or not, and the
#: value it was read at where the editor wrote one (``settle.margin.<aspect>.<arm>.cases_needed_80 = 62``).
_FINDING_KEY = re.compile(
    r"`?(?P<key>[a-z_][\w-]*(?:\.[\w<>*-]+)+)`?(?:\s*=\s*`?(?P<value>-?\d[\d.,]*\d|-?\d)`?)?(?![\w-])"
)

#: A figure key's last word as a sentence says it, where the key names no figure on this input (an editor's
#: placeholder, ``<arm>``): the settle sizes by what they buy, any other by its words.
_STATISTIC_WORDS = {
    "cases_needed": "the cases that settle it half the time",
    "cases_needed_80": "the cases that settle it four times in five",
    "cases_needed_two_sided": "the cases a two-sided interval needs half the time",
    "cases_needed_two_sided_80": "the cases a two-sided interval needs four times in five",
    "cost_needed": "what a rerun that settles it half the time costs",
    "cost_needed_80": "what a rerun that settles it four times in five costs",
    "cost_needed_two_sided": "what a rerun a two-sided interval needs half the time costs",
    "cost_needed_two_sided_80": "what a rerun a two-sided interval needs four times in five costs",
    "detectable_gap": "the smallest gap a run of this size usually finds",
    "detectable_gap_strict": "the smallest gap the stricter test usually calls at this size",
    "trials_needed": "the trials that settle it half the time",
    "trials_needed_80": "the trials that settle it four times in five",
    "n": "the count",
}

#: A figure key's words that name its place in the grammar, not what it is about.
_PLACE_WORDS = frozenset({"overall", "criteria", "margin", "settle", "measure", "compare", "cost", "reading", "task"})


def _key_words(path: str) -> str:
    """A figure key that names no figure on this input, in words: what it measures and of what, never its path."""
    *subject, statistic = path.split(".")
    named = [
        "an arm" if word.startswith("<") else measure_name(word)[:1].lower() + measure_name(word)[1:]
        for word in subject[1:]
        if word not in _PLACE_WORDS and word != "*"
    ]
    said = _STATISTIC_WORDS.get(statistic, statistic.replace("_", " "))
    return f"{said} ({', '.join(named)})" if named else said


def _claim_id(ids: Iterable[str]) -> re.Pattern[str] | None:
    """The document's claim ids as an editor's finding quotes them, which the page names by their place: each id that
    reads as a tag (:func:`~threetears.evals.analysis.report.doc_page.prose.reads_as_a_tag`: ``c2``, ``c-cost``, as the
    document's checks read it), matched whole and in its own case, longest first so no id is read as a part of a
    longer one. A plain word (``lead``) reads as the word and an id of digits alone as a number, so neither is taken
    for a claim; ``None`` when no id reads as a tag."""
    named = sorted((claim for claim in ids if not claim.isdecimal() and reads_as_a_tag(claim)), key=len, reverse=True)
    if not named:
        return None
    # a hyphen joins a word here as a letter does: an id is a tag that may hold one (``c-cost``), so ``c-cost-share``
    # is another word, never ``c-cost`` and a tail
    return re.compile(rf"(?<![\w-])(?P<id>{'|'.join(re.escape(claim) for claim in named)})(?![\w-])")


def _finding_words(text: str, reader: _Reader, places: Mapping[str, int]) -> str:
    """An editor's finding as a page prints it: each figure key it quotes written out as the figure it names (its
    value, as every key on the page prints), each claim id as the claim's place (``claim 2``), so no finding prints
    the engine's vocabulary. A key that does not resolve on this input is left as the editor wrote it. A claim id is
    read only in the editor's own words, never in a figure's words a key was written out as (an aspect's ``(v2)``)."""

    def figure(match: re.Match[str]) -> str:
        key = match.group("key").rstrip(".")
        tail = match.group(0)[len(match.group(0).rstrip(".")) :]
        try:
            return render(f"{{{key}}}", reader.arm_names, forms=reader.forms) + tail
        except UnresolvableReference:
            # NOSILENT: a figure key's form that names no figure here (an editor's placeholder) reads in words; any
            # other dotted word (a version, a model id) is the editor's and stands.
            return _key_words(key) + tail if is_figure_key(key) else match.group(0)

    ids = _claim_id(places)
    said: list[str] = []

    def claims(prose: str) -> str:
        """The editor's own words between two keys, each claim id in them as its claim's place."""

        def claim(match: re.Match[str]) -> str:
            # ``Claim 2`` where it opens a sentence, ``claim 2`` inside one.
            before = ("".join(said) + prose[: match.start()]).rstrip(" `")
            word = CLAIM_WORD.format(place=places[match.group("id")])
            return word if not before or before[-1] in ".!?" else word[:1].lower() + word[1:]

        return prose if ids is None else ids.sub(claim, prose)

    end = 0
    for match in _FINDING_KEY.finditer(text):
        said += [claims(text[end : match.start()]), figure(match)]
        end = match.end()
    said.append(claims(text[end:]))
    return "".join(said)


def _findings(findings: Sequence[ReportFinding], places: Mapping[str, int], reader: _Reader) -> list[DocFinding]:
    shown = []
    for finding in findings:
        place = places.get(finding.claim)
        shown.append(
            DocFinding(
                about=CLAIM_WORD.format(place=place) if place is not None else PAGE_WORD,
                claim_place=place,
                severity=SEVERITY_WORDS[finding.severity],
                # As the editor wrote it, which the judge reads (doc_page_text); a reader's page prints its words.
                finding=finding.finding,
                words=_finding_words(finding.finding, reader, places),
            )
        )
    return shown


def _checks(report_input: ReportInput) -> list[DocCheck]:
    """Each goal check the input reads, by the name the page's tables print (:func:`input_check_name`) and the
    expression it stands for, in the checks' sorted order; none named by its expression itself, which has nothing to
    define."""
    named = []
    for key in report_input.measures:
        check = goal_check_of(key)
        name = input_check_name(key, report_input)
        if check is not None and name is not None and name != f"`{check}`":
            named.append(DocCheck(name=name, expression=check))
    return sorted(named, key=lambda held: held.expression)


def _explained_once(claims: Sequence[DocClaim]) -> list[DocClaim]:
    """The claims with the caption that explains a strict interval beside a luck figure kept under the first block that
    needs it and taken off every later one: it teaches a reader to read the page's marks, which one telling does."""
    told = False
    said: list[DocClaim] = []
    for claim in claims:
        evidence = []
        for block in claim.evidence:
            chart = block.chart
            if chart is not None:
                notes = [note for note in chart.notes if not (told and explains_strict_intervals(note))]
                told = told or any(explains_strict_intervals(note) for note in notes)
                block = block.model_copy(update={"chart": chart.model_copy(update={"notes": notes})})
            evidence.append(block)
        said.append(claim.model_copy(update={"evidence": evidence}))
    return said


def build(
    doc: ReportDoc,
    report_input: ReportInput,
    *,
    strict: bool,
    findings: Sequence[ReportFinding] = (),
    made: str = "",
    draft: bool = False,
) -> DocPage:
    """Build the page a report document draws (this module's account).

    :param doc: The document.
    :param report_input: The report input of the snapshot it was written from, which its keys and blocks read.
    :param strict: Refuse what does not resolve or draw (generation); False reads a stored document, degrading.
    :param findings: The editor's findings left unresolved, which Method prints; none by default.
    :param made: How the page was made, in one line, for its foot; empty for none.
    :param draft: Whether the page is a draft, its editor's review not cleared, which its first line then says.
    :return: The page.
    :raises UnresolvableReference: Strict, and a figure key does not resolve, a block does not complete or draw, a
        caveat checked immaterial is not one code proves so, a caveat is neither code's nor the analyst's, or an arm
        recommended is not the input's; each naming its field path.
    """
    arms = fact_arms(report_input)
    # Every figure the page states, its tables' and its prose keys', is in one form per measure, decided once here for
    # the whole page.
    forms = PageForms.of(report_input)
    reader = _Reader(arm_names={arm.id: arm.name for arm in arms}, strict=strict, forms=forms)
    look = block_look(report_input, arms)
    held = {arm.id for arm in report_input.arms}
    for index, arm in enumerate(doc.recommends):
        if arm not in held:
            reader.refuse(f"recommends[{index}]", f"names arm {arm!r}, which the input does not hold")
    labels = _labels(doc, reader, look)
    order = page_order(doc, report_input)
    unsaid = _still_unsaid([claim.caveats for claim in doc.claims], order[0])
    compared = (
        compare_table(report_input, doc.compare, look, forms=forms, also=doc.also_tested is not None)
        if doc.compare is not None
        else None
    )
    said = [split_sentences(reader.written(claim.text, f"claims[{i}].text")) for i, claim in enumerate(doc.claims)]
    claims = [
        DocClaim(
            id=claim.id,
            place=place,
            text=said[place - 1][0].removesuffix("."),
            body=said[place - 1][1],
            weight=claim.weight,
            evidence=[
                _evidence(evidence, f"claims[{place - 1}].evidence[{index}]", reader, look)
                for index, evidence in enumerate(claim.evidence)
            ],
            caveats=labels.landed(unsaid[place - 1], f"claims[{place - 1}].caveats"),
        )
        for place, claim in enumerate(doc.claims, start=1)
    ]
    method = stopped_method(report_input, look, forms)
    confidence = _confidence(doc, reader, labels, order, luck=compared is not None and compared.luck)
    condition = ""
    if from_the_document(doc, controlled=_controlled(report_input))[2] is None:
        condition, confidence = _condition(doc, confidence, order[0])
    sure = compared.sure if compared is not None and compared.sure else confidence.sure
    strip = _strip(doc, reader, look, compared, sure, condition)
    page = DocPage(
        # The page's name is the campaign's: what it compares is the masthead's, so the name never stacks.
        title=report_input.meta.campaign,
        masthead=_masthead(reader),
        headline=reader.written(doc.headline, "headline"),
        lede=reader.written(doc.lede, "lede") if doc.lede is not None else "",
        flag=reader.written(doc.flag, "flag") if doc.flag is not None else "",
        strip=strip,
        tests_title=_tests_title(doc, report_input, forms, table=compared is not None),
        tests=_tests(doc, report_input, reader, forms),
        compare=compared,
        also_tested=reader.written(doc.also_tested, "also_tested") if doc.also_tested is not None else "",
        confidence=confidence,
        decision_title=_entries_title(doc, report_input, look),
        decision=_entries(doc, report_input, reader),
        claims=_explained_once(claims),
        explore=_explore(doc, reader),
        next=[
            DocNext(
                text=reader.written(step.text, f"next[{index}].text"),
                settles=reader.written(step.settles, f"next[{index}].settles"),
            )
            for index, step in enumerate(doc.next)
        ],
        arms_key=arms_key(report_input, look, doc.recommends, forms=forms),
        full_results=every_table(report_input, look, forms=forms),
        omitted=[
            DocOmitted(
                what=reader.written(item.what, f"omitted[{index}].what"),
                why=reader.written(item.why, f"omitted[{index}].why"),
            )
            for index, item in enumerate(doc.omitted)
        ],
        method=[
            DocTerm(
                term=reader.written(item.term, f"method[{index}].term"),
                text=reader.written(item.text, f"method[{index}].text"),
                caveats=labels.landed(item.caveats, f"method[{index}].caveats", printed=item.text),
            )
            for index, item in enumerate(doc.method)
        ]
        + (
            [DocTerm(term=TABLE_TERM, text=compared.aside, caveats=[])]
            if compared is not None and compared.aside
            else []
        )
        + _ranges_method(report_input, reader.ranges)
        + _month_method(report_input, forms)
        + ([DocTerm(term=RUNS_TERM, text=method, caveats=[])] if method else []),
        findings=_findings(findings, {claim.id: claim.place for claim in claims}, reader),
        made=made,
        draft=draft,
        checks=_checks(report_input),
        # Code's, and first under the masthead: evidence the headline would rest on is missing.
        stopped=stopped_said(report_input, look, forms),
    )
    if reader.degraded:
        return page.model_copy(update={"degraded": DEGRADED_PAGE})
    return page
