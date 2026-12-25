"""A report document's page as a document: every part the page draws, in its order, already resolved.

:func:`~threetears.evals.analysis.report.doc_page.build.build` builds one; the writers
(:func:`~threetears.evals.analysis.report.doc_page.html.doc_page_html`,
:func:`~threetears.evals.analysis.report.doc_page.markdown.doc_page_markdown`,
:func:`~threetears.evals.analysis.report.doc_page.text.doc_page_text`) lay it out. Nothing here reads the input or
the document: every figure key is already written out, every block already drawn.

**Who wrote what.** A field the analyst wrote, its figure keys written out, is typed model prose; a line code wrote
(the comparison table, a caveat's sentence and checked line, the slot titles, a block's notes, the masthead) is plain
text. The parts it shares with the analyst's blocks (the masthead, a drawn chart, the arms key)
are :mod:`~threetears.evals.analysis.report.parts.model`'s models.

**Above the appendix, then the appendix.** The masthead, code's line where the campaign's evidence has moved since the
document was written (on the page the campaign is served alone), a draft's line or a finished page's open-findings line, the
page one (headline, how weak the call is where it is weak, the strip that says what to do, how sure, what switching
costs and what would change this, lede, flag, the comparison table, its entries, the caveats),
the claims with their evidence, explore and next steps are what a reader reads first; the appendix is the record under them: the arms key, every table the input holds, what was left out and why, Method,
the editor's findings left open, and the made line.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from pydantic import Field

from threetears.evals.analysis.report.blocks import TableBlock
from threetears.evals.analysis.report.doc_page.words import (
    CAVEATS_TEMPLATE,
    CONDITION_TEMPLATE,
    REMARK_SAID,
    DRAFT_OPEN,
    DRAFT_UNCLEARED,
    FINDINGS_OPEN,
    SMALLER_CAVEATS,
)
from threetears.evals.analysis.report.md_parts import one_line
from threetears.evals.analysis.report.parts.model import PageArmsKey, PageChart, PageMasthead
from threetears.evals.analysis.report.parts.words import RUN_TEMPLATE, SYNTHETIC
from threetears.evals.analysis.style import page_date
from threetears.evals.schema.base import EvalDocumentModel
from threetears.evals.schema.prose import ModelProse

__all__ = [
    "DocCaveatLine",
    "DocCheck",
    "DocClaim",
    "DocCompare",
    "DocCompareGroup",
    "DocCompareRow",
    "DocConfidence",
    "DocEntry",
    "DocTest",
    "DocEvidence",
    "DocFinding",
    "DocNext",
    "DocOmitted",
    "DocPage",
    "DocRange",
    "DocStripPart",
    "DocTerm",
    "caveat_parts",
    "caveats_said",
    "caveats_line",
    "draft_line",
    "masthead_parts",
    "open_findings_line",
    "smaller_caveats",
]


class DocCheck(EvalDocumentModel):
    """One goal check the page names: the name its tables use, and the expression that name stands for."""

    name: str = Field(min_length=1, description="The check's name, as the page's tables and its record print it.")
    expression: str = Field(min_length=1, description="The check, verbatim, which the name stands for.")


class DocCaveatLine(EvalDocumentModel):
    """One caveat the confidence carries, or several of one cause: its sentence, then the clause saying when it matters
    (open) or code's checked line (immaterial)."""

    label: str = Field(
        description="The caveat as a sentence with no full stop: code's for a caveat code assigns, else the analyst's."
    )
    text: str = Field(
        description="When it matters, as the clause after `which matters if` (the analyst's, keys written out), or "
        "code's checked line."
    )
    remark: str = Field(
        default="",
        description="What a stored document wrote as its condition that finishes no `if`, said as a sentence of its own "
        "after the caveat; empty for none.",
    )
    checked: bool = Field(description="Whether code proved it immaterial, so the text is code's checked line.")


class DocConfidence(EvalDocumentModel):
    """How sure the call is, in code's words, and its caveats in code's order: the ones page one says, then the rest."""

    form: Literal["high", "high_if_immaterial", "low"] = Field(description="The document's confidence form.")
    words: str = Field(description="The form, in code's words, as a sentence.")
    leads: list[DocCaveatLine] = Field(description="The at most two caveats page one says, the weightiest first.")
    rest: list[DocCaveatLine] = Field(description="Every other caveat, folded under its count, in rank order.")
    weighty: bool = Field(
        default=False, description="Whether one of the rest could reverse the call, so the fold calls none smaller."
    )
    sure: str = Field(
        default="",
        description="How sure the call is, which the strip says where the page has no luck figure to count; empty "
        "otherwise.",
    )


class DocRange(EvalDocumentModel):
    """How big one row's change could be, by the reading its luck takes: what the row draws against no change, and what
    it prints under it."""

    low: float = Field(description="The low end, in the measure's units, from the arm's side.")
    high: float = Field(description="The high end.")
    change: float = Field(description="The change itself, which the range is drawn around.")
    text: str = Field(description="The two ends as printed: `-10 to +11 pts`.")
    adjusted: int | None = Field(
        default=None, description="How many comparisons it is adjusted for; none where it is read alone."
    )
    title: str = Field(description="What the drawing says to a reader who cannot see it: the change, then the range.")


class DocCompareRow(EvalDocumentModel):
    """One comparison on page one's table: an arm against the control on one aspect and one measure."""

    aspect: str = Field(description="The aspect, by its reader name.")
    arm: str = Field(description="The arm, by its name.")
    over: str = Field(
        default="",
        description="What its two values are over, where they are not the arms' own figures; empty where they are.",
    )
    control_value: str = Field(description="What the control scored, or why it has no figure.")
    control_own: str = Field(
        default="",
        description="What the control scored over every case it ran, which a table of several arms says once over them.",
    )
    value: str = Field(description="What the arm scored, or why it has no figure.")
    luck: str = Field(
        description="How often luck alone would give the gap, in words; empty where an arm has no figure."
    )
    so: str = Field(description="What the gap comes to, in words.")
    strength: Literal["shown", "likely", "chance", "lead", "none"] = Field(
        description="How strongly the gap is said, which sets how strongly the words are set and nothing else; lead for a gap the "
        "campaign is not decided on; none with no luck."
    )
    shown: bool = Field(
        default=False,
        description="Whether the campaign is decided on the gap and it is more than luck: called better or worse.",
    )
    way: Literal["better", "worse", "higher", "lower", ""] = Field(
        default="",
        description="Which way the gap runs for the arm; empty where nothing was compared, or no luck figure is held.",
    )
    within: bool = Field(default=False, description="Whether the change was shown to lie within its declared margin.")
    change: str = Field(default="", description="The gap as printed, the arm less the control; empty where none is.")
    range: DocRange | None = Field(
        default=None, description="How big the change could be; None where that is not held, which `no_range` says."
    )
    no_range: str = Field(default="", description="Why the row draws no range, in few words; empty where it does.")
    amounts: tuple[float, float] | None = Field(
        default=None,
        description="For money spent, what the control and the arm spent, which the row draws as two bars; None for any "
        "other measure, and where either is not held.",
    )
    token: str = Field(default="", description="The arm's colour on the page, a kit token.")
    quiet: bool = Field(default=False, description="Whether luck gives the gap at least half the time.")
    too_few: bool = Field(default=False, description="Whether its cases are too few to say anything either way.")


class DocCompareGroup(EvalDocumentModel):
    """Page one's rows on one measure, under its name."""

    measure: str = Field(description="The measure's reader name, with the unit its values share.")
    head: str = Field(
        description="What heads its columns: for the pass rate, what a pass is and how many tries each rate is over; "
        "for any other measure, its name and unit."
    )
    spend: bool = Field(
        default=False, description="Whether it is money spent, whose rows draw two amounts rather than a range."
    )
    passes: bool = Field(default=False, description="Whether it is the pass rate.")
    rows: list[DocCompareRow] = Field(description="A row per aspect and arm, in the input's order of aspects.")
    quiet: str = Field(
        default="",
        description="The rows a long table leaves out, luck giving each gap at least half the time, in one line; empty "
        "for none.",
    )


class DocCompare(EvalDocumentModel):
    """Page one's comparison table, every value read by code."""

    control: str = Field(description="The control's name, over its values.")
    arm: str = Field(description="The compared arm's name, over its values; empty where it compares several.")
    several: bool = Field(description="Whether it compares more than one arm, so each row names its own.")
    controlled: bool = Field(
        description="Whether the arm it reads the others against is the control, so a change is what switching brings; "
        "False for a reference arm, against which every reading is a lead."
    )
    token: str = Field(description="The colour of the arm it reads the others against, a kit token.")
    groups: list[DocCompareGroup] = Field(description="The rows by measure, in the document's order of measures.")
    luck: bool = Field(description="Whether any row states a luck figure, which then says how sure each gap is.")
    notes: list[str] = Field(
        description="The small lines under it, at most three with the document's own: what its drawn line and its luck "
        "figure are, with how far one version run twice read apart; what the arm the others are read against is, and "
        "what was not read; what the arms it leaves out came to."
    )
    sure: str = Field(
        description="How sure the call is, counted from its rows, its strong words between `**`; empty where no "
        "row holds a luck figure."
    )
    missed: str = Field(
        default="",
        description="How big a real gap may read on it as no clear difference, first under the table; empty where nothing "
        "supplies it.",
    )
    aside: str = Field(
        description="What those lines had no room for, and how big a gap the stricter test would usually call, which Method "
        "says; empty for none."
    )


class DocStripPart(EvalDocumentModel):
    """One part of the strip under the headline: the question a decider asks, and its answer in a line or two."""

    key: Literal["do", "sure", "cost", "change"] = Field(
        description="Which question: what to do (or, with no call, what a rerun should settle), how sure, what "
        "switching costs, what would change this."
    )
    title: str = Field(description="The question, in code's words.")
    text: ModelProse = Field(
        description="The answer: code's, or the document's entry or caveat that says it, its keys written out; a line "
        "per arm where it compares several, its strong words between `**`."
    )


class DocTest(EvalDocumentModel):
    """What one aspect tests, in the writer's line, with how many checks a trial on it has to meet."""

    aspect: str = Field(description="The aspect's name, as the tables print it.")
    text: ModelProse = Field(description="What it tests, its keys written out.")
    checks: str = Field(
        description="How many checks a trial has to meet, code's; empty where the input states no rule."
    )


class DocEntry(EvalDocumentModel):
    """One entry of page one: a bold lead-in, then one or two sentences."""

    key: str = Field(description="The slot's word, as the document names it.")
    title: ModelProse = Field(description="Its lead-in: the analyst's own, else the slot word's title; no colon.")
    text: ModelProse = Field(description="What it says, its keys written out.")


class DocEvidence(EvalDocumentModel):
    """One evidence block under a claim: the block drawn (or what still draws of it), its caption, and what code fixed
    about it."""

    block: str = Field(description="The block's kind, as the document names it.")
    chart: PageChart | None = Field(
        description="The block as the page draws it; a table of its values where it no longer draws as its kind; None "
        "where nothing of it draws (a page read from a stored document)."
    )
    caption: ModelProse = Field(description="The analyst's line under the block, its keys written out.")
    level: str = Field(description="The interval level it prints; empty where it draws no interval.")
    unit: str = Field(description="The unit its values are in; empty for several or none.")
    domain: str = Field(description="Its value axis, low to high, where code fixes one; empty where it is fitted.")
    reference: str = Field(description="Its reference line and the figure it sits at; empty for none.")
    degraded: str = Field(description="Code's line where the block no longer draws as written; empty where it does.")


class DocClaim(EvalDocumentModel):
    """One claim, in page order: its heading, what it says under it, the type size its weight sets, and its evidence."""

    id: str = Field(
        description="The claim's id, as the document and the editor's findings name it; never printed above the "
        "appendix."
    )
    place: int = Field(description="Its place on the page, from 1.")
    text: ModelProse = Field(description="The claim's first sentence, its keys written out: its heading.")
    body: ModelProse = Field(default="", description="The claim's other sentences, set as text; empty for none.")
    weight: Literal["lead", "support", "detail"] = Field(description="Its weight, which sets its type size alone.")
    evidence: list[DocEvidence] = Field(description="The one or two blocks that show it.")
    caveats: list[str] = Field(
        description="The labels of the caveats the document lands beside it, in its order, each distinct label once "
        "(a label several share says how many and the arms their records name)."
    )


class DocTerm(EvalDocumentModel):
    """One Method term, its definition, and the labels of the caveats the document lands on it."""

    term: ModelProse
    text: ModelProse
    caveats: list[str] = Field(
        description=(
            "The labels of the caveats landed on it, in the document's order, each distinct label once; none of a "
            "caveat whose own words its text prints (`{caveats.latency}`), which the label would only say again."
        )
    )


class DocNext(EvalDocumentModel):
    """One next step and what it would settle."""

    text: ModelProse
    settles: str = Field(description="What its result would settle (the analyst's), its keys written out.")


class DocOmitted(EvalDocumentModel):
    """One thing the analyst left out of the body, and why."""

    what: ModelProse
    why: ModelProse


class DocFinding(EvalDocumentModel):
    """One editor finding left unresolved, as Method prints it."""

    about: str = Field(description="What it is about, in code's words: a claim by its place, or the page.")
    claim_place: int | None = Field(description="The claim's place on the page; None for the page as a whole.")
    severity: str = Field(description="Its severity, in code's words.")
    finding: ModelProse = Field(description="What the editor found, as written: what the editor and the judge read.")
    words: ModelProse = Field(
        default="",
        description=(
            "What the editor found as a reader's page prints it: each figure key it quotes written out as its value, "
            "each claim's id as the claim's place; empty reads the finding as written."
        ),
    )

    @property
    def said(self) -> str:
        """The finding as a reader's page prints it (:attr:`words`), else as written."""
        return self.words or self.finding


class DocPage(EvalDocumentModel):
    """A campaign page built from its report document: every part, already resolved, in the page's order."""

    title: str = Field(
        description="What the campaign compares and on what, with its name as a qualifier: the page's title."
    )
    masthead: PageMasthead
    draft: bool = Field(
        default=False,
        description="Whether the page is a draft: its editor's review did not clear it, so its first line under the "
        "masthead says so (draft_line) and its open findings are listed in the appendix. False for a finished page.",
    )
    # Left out of the document while empty, so the page of a campaign whose runs all finished is the page it was.
    stopped: str = Field(
        default="",
        exclude_if=lambda said: not said,
        description=(
            "Code's line where a run the document was written over did not finish: what stopped, and how many results "
            "are missing because of it. The page's first line under its masthead, before anything the document says; "
            "empty where every run completed, or stopped with nothing missing, which Method then says."
        ),
    )
    # Left out of the document while empty, so the page of a report over the campaign's current evidence is the page
    # it was.
    moved: str = Field(
        default="",
        exclude_if=lambda said: not said,
        description=(
            "Code's line where the campaign's evidence has moved since the document was written (other runs, or a run "
            "it read unfinished has finished since), saying what moved and to regenerate "
            "(threetears.evals.analysis.evidence_moved): first under the masthead after what stopped a run, before a "
            "draft's line. Set only on the page the campaign is served; empty on a page built or checked for "
            "storing, and where nothing moved."
        ),
    )
    # Left out of the document while empty, so a page of a campaign every declared arm of which ran is the page it was.
    awaited: str = Field(
        default="",
        exclude_if=lambda said: not said,
        description=(
            "Code's line naming each arm the campaign declared ahead that no run is on, and saying where runs are on none "
            "(threetears.evals.analysis.planned_arms.awaited_arms_words), after what moved, before a draft's line: an "
            "arm that never ran is otherwise nowhere on the page. Set only on a page read for a campaign; empty on one "
            "built or checked for storing."
        ),
    )
    degraded: str = Field(
        default="", description="Code's one note where part of a stored document no longer reads; empty where all does."
    )
    headline: ModelProse
    lede: ModelProse = Field(description="One sentence under the headline; empty for none.")
    flag: ModelProse = Field(description="What a reader must know first; empty for none.")
    strip: list[DocStripPart] = Field(
        default_factory=list,
        description="The four answers under the headline, in one order; a part nothing supplies is not there.",
    )
    # Both left out while empty, so the page of a document that says none is the page it was.
    tests_title: str = Field(
        default="",
        exclude_if=lambda said: not said,
        description="Code's line over the tests: how many, and the cases each ran.",
    )
    tests: list[DocTest] = Field(
        default_factory=list,
        exclude_if=lambda held: not held,
        description="What each aspect tests, under the headline.",
    )
    compare: DocCompare | None = Field(description="Page one's comparison table; None where it compares nothing.")
    also_tested: ModelProse = Field(
        description="One or two sentences on the arms the table leaves out; empty for none."
    )
    decision_title: str = Field(
        default="",
        exclude_if=lambda said: not said,
        description="The heading over page one's entries, code's: what the gains and losses under it are read about. "
        "Empty where no entry says either.",
    )
    decision: list[DocEntry] = Field(
        description="Page one's entries: what gets better, then what gets worse, then the rest in the document's order."
    )
    confidence: DocConfidence
    claims: list[DocClaim] = Field(description="The claims, in the document's order.")
    explore: TableBlock | None = Field(description="What a reader could change, as prose rows; None for none.")
    next: list[DocNext] = Field(description="The next steps, after the claims; may be empty.")
    arms_key: PageArmsKey = Field(
        description="Each arm's full configuration and cost once, the recommended marked, first in the appendix."
    )
    full_results: list[TableBlock] = Field(description="Every table the input holds a row of.")
    omitted: list[DocOmitted] = Field(description="What was left out of the body, and why.")
    method: list[DocTerm] = Field(description="The method's terms, each with the caveats landed on it.")
    checks: list[DocCheck] = Field(
        default_factory=list,
        description=(
            "Each goal check a table names, by the name its tables use, with the expression it stands for, in the "
            "checks' sorted order: what the appendix's Checks list defines. Not in the text the editor and the judge "
            "read (`doc_page_text`), which names a check as the tables do."
        ),
    )
    findings: list[DocFinding] = Field(description="The editor's findings left unresolved.")
    made: str = Field(default="", description="How the page was made, in one line; empty for none.")


def caveat_parts(line: DocCaveatLine) -> tuple[str, str]:
    """A caveat's line as every writer prints it: its fact, then the quieter part after it.

    :param line: The caveat.
    :return: For an open caveat, its sentence and ``, which matters if ...``, which together read as one sentence with
        its full stop, then what it says in place of a condition; for a checked one, its sentence with its full stop,
        then code's checked line.
    """
    if line.checked:
        return f"{one_line(line.label)}.", f" {one_line(line.text)}"
    remark = REMARK_SAID.format(remark=one_line(line.remark)) if line.remark else ""
    if not line.text:
        return f"{one_line(line.label)}.", remark
    return one_line(line.label), f"{CONDITION_TEMPLATE.format(condition=one_line(line.text))}.{remark}"


#: The words a caveat may open on that are no name, so that after a colon they read in lower case.
_OPENERS = frozenset(
    "a an another each every few most no nobody none not nothing one only some the these this those two three four five "
    "six seven eight we".split()
)


def caveats_said(confidence: DocConfidence, *, run_in: bool = True) -> str:
    """The caveats page one says, run in after its lead-in as its entries are: the first in lower case where it opens on
    a word that is no name.

    :param confidence: The page's confidence.
    :param run_in: Whether they follow their lead-in on its line; False where they stand in a column of their own, and
        so open as a sentence does.
    :return: The sentences; empty for none.
    """
    said = " ".join("".join(caveat_parts(line)) for line in confidence.leads)
    if not run_in:
        return said
    return said[:1].lower() + said[1:] if said.partition(" ")[0].lower() in _OPENERS else said


def smaller_caveats(confidence: DocConfidence) -> str:
    """The summary of the fold holding the caveats page one does not say in full.

    :param confidence: The page's confidence.
    :return: How many there are; empty for none.
    """
    count = len(confidence.rest)
    if not count:
        return ""
    return SMALLER_CAVEATS[confidence.weighty]["one" if count == 1 else "many"].format(count=count)


def caveats_line(labels: Sequence[str]) -> str:
    """The line beside a claim or a Method term naming the caveats landed on it, as every writer prints it.

    The labels are already one per distinct label (the page builder says a shared label once); the Markdown, text and
    HTML writers each wrap this one line, so the three never word it apart.

    :param labels: The landed caveats' labels (:attr:`DocClaim.caveats`, :attr:`DocTerm.caveats`).
    :return: The line, each label on one line; empty for no label.
    """
    if not labels:
        return ""
    return CAVEATS_TEMPLATE.format(labels="; ".join(one_line(label) for label in labels))


def draft_line(page: DocPage) -> str:
    """A draft page's first line under its masthead, as every writer prints it: how many findings its editor left open.

    :param page: The page.
    :return: The line; empty for a finished page.
    """
    if not page.draft:
        return ""
    if not page.findings:
        return DRAFT_UNCLEARED
    count = len(page.findings)
    return DRAFT_OPEN.format(count=f"{count} finding" if count == 1 else f"{count} findings")


def open_findings_line(page: DocPage) -> str:
    """A finished page's line at the end of page one, as every writer prints it: how many findings its editor left open.

    A draft says as much in its :func:`draft_line`, so it gets none; nor does a page with no finding open. The count
    is the page's findings, the ones its appendix lists under
    :data:`~threetears.evals.analysis.report.doc_page.words.FINDINGS_TITLE`.

    :param page: The page.
    :return: The line; empty for a draft or a page with no finding open.
    """
    if page.draft or not page.findings:
        return ""
    count = len(page.findings)
    return FINDINGS_OPEN.format(count=f"{count} review finding" if count == 1 else f"{count} review findings")


def masthead_parts(masthead: PageMasthead) -> list[str]:
    """The masthead's parts as a reader's page prints them: the kind, the system, the counts without a part the system
    already names, and the run's date in the one form every page dates in (``Run 14 Mar 2026``). The masthead itself
    stays as the editor and the judge read it (``doc_page_text``), so a recorded review keeps its key.

    :param masthead: The page's masthead.
    :return: The parts, each non-empty, in order.
    """
    counts = " · ".join(part for part in masthead.counts.split(" · ") if part and part != masthead.system)
    return [
        part
        for part in (
            masthead.kind,
            masthead.system,
            counts,
            RUN_TEMPLATE.format(date=page_date(masthead.run_date)) if masthead.run_date else "",
            SYNTHETIC if masthead.synthetic else "",
        )
        if part
    ]
