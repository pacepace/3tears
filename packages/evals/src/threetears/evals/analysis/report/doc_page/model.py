"""A report document's page as a document: every part the page draws, in its order, already resolved.

:func:`~threetears.evals.analysis.report.doc_page.build.build` builds one; the writers
(:func:`~threetears.evals.analysis.report.doc_page.html.doc_page_html`,
:func:`~threetears.evals.analysis.report.doc_page.markdown.doc_page_markdown`,
:func:`~threetears.evals.analysis.report.doc_page.text.doc_page_text`) lay it out. Nothing here reads the input or
the document: every figure key is already written out, every block already drawn.

**Who wrote what.** A field the analyst wrote, its figure keys written out, is typed model prose; a line code wrote
(the form words, a caveat's code label and checked line, the slot titles, a block's notes, the masthead) is plain
text. The parts it shares with the analyst's blocks (the masthead, a drawn chart, the arms key, a decision entry)
are :mod:`~threetears.evals.analysis.report.parts.model`'s models.

**Above the appendix, then the appendix.** The masthead, code's line where the campaign's evidence has moved since the
document was written (on the page the campaign is served alone), a draft's line or a finished page's open-findings line, the
first screen (headline, lede, flag, confidence, decision, options), the claims with their evidence, explore and next steps are what a reader reads first;
the appendix is the record under them: the arms key, every table the input holds, what was left out and why, Method,
the editor's findings left open, and the made line.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from pydantic import Field

from threetears.evals.analysis.report.blocks import TableBlock
from threetears.evals.analysis.report.doc_page.words import CAVEATS_TEMPLATE, DRAFT_OPEN, DRAFT_UNCLEARED, FINDINGS_OPEN
from threetears.evals.analysis.report.md_parts import one_line
from threetears.evals.analysis.report.parts.model import PageArmsKey, PageChart, PageMasthead, PageSlot
from threetears.evals.analysis.report.parts.words import RUN_TEMPLATE, SYNTHETIC
from threetears.evals.analysis.style import page_date
from threetears.evals.schema.base import EvalDocumentModel
from threetears.evals.schema.prose import ModelProse

__all__ = [
    "DocCaveatLine",
    "DocCheck",
    "DocClaim",
    "DocConfidence",
    "DocEvidence",
    "DocFinding",
    "DocNext",
    "DocOmitted",
    "DocPage",
    "DocTerm",
    "caveats_line",
    "draft_line",
    "masthead_parts",
    "open_findings_line",
]


class DocCheck(EvalDocumentModel):
    """One goal check the page names: the name its tables use, and the expression that name stands for."""

    name: str = Field(min_length=1, description="The check's name, as the page's tables and its record print it.")
    expression: str = Field(min_length=1, description="The check, verbatim, which the name stands for.")


class DocCaveatLine(EvalDocumentModel):
    """One caveat the confidence carries, as the page states it: its label, then the analyst's clause (open) or
    code's checked line (immaterial)."""

    label: str = Field(description="The caveat's name: code's for a caveat code assigns, else the analyst's.")
    text: str = Field(
        description="What would make it material (the analyst's, keys written out), or code's checked line."
    )
    checked: bool = Field(description="Whether code proved it immaterial, so the text is code's checked line.")


class DocConfidence(EvalDocumentModel):
    """How sure the call is: the form in code's words, then each caveat in the document's order."""

    form: Literal["high", "high_if_immaterial", "low"] = Field(description="The document's confidence form.")
    words: str = Field(description="The form, in code's words.")
    caveats: list[DocCaveatLine] = Field(description="Each caveat, in the document's order.")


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
    """One claim, in page order: its text, the type size its weight sets, and its evidence."""

    id: str = Field(
        description="The claim's id, as the document and the editor's findings name it; never printed above the "
        "appendix."
    )
    place: int = Field(description="Its place on the page, from 1.")
    text: ModelProse = Field(description="The claim, its keys written out.")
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
            "Code's line where a run the document was written over did not finish: what stopped it, and that there is "
            "no verdict. The page's first line under its masthead, before anything the document says; empty where "
            "every run completed."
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
    degraded: str = Field(
        default="", description="Code's one note where part of a stored document no longer reads; empty where all does."
    )
    headline: ModelProse
    lede: ModelProse
    flag: ModelProse = Field(description="What a reader must know first; empty for none.")
    confidence: DocConfidence
    decision: list[PageSlot] = Field(description="The decision entries, in the document's order, titled by slot word.")
    options: TableBlock = Field(description="Every arm, with its settings, served model and cost, the call marked.")
    recommended_rows: list[int] = Field(description="The options table's rows the document recommends, by position.")
    claims: list[DocClaim] = Field(description="The claims, in the document's order.")
    explore: TableBlock | None = Field(description="What a reader could change, as prose rows; None for none.")
    next: list[DocNext] = Field(description="The next steps, after the claims; may be empty.")
    arms_key: PageArmsKey = Field(description="Each arm's full configuration once, first in the appendix.")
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
    """A finished page's line near its top, as every writer prints it: how many findings its editor left open.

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
