"""A report document's page as Markdown: the HTML page's parts in its order, every block printed as its values table.

Line for line what :func:`~threetears.evals.analysis.report.doc_page.html.doc_page_html` lays out, so a reader of
Markdown checks every number the page draws: the masthead line, code's line saying what stopped a run the document
was written over, code's line where the campaign's evidence has moved since the document was written, a draft's line
(code's, saying its editor's review
left findings open), code's note where part of a stored
document no longer reads, the headline as the page's heading, how weak the call is where it is weak, the strip's answers, the lede, the flag,
the comparison table with its how-to-read line and the arms it leaves out, the entries, the caveats (the ones page one
says, then the rest in one ``<details>``, as every fold this package writes in Markdown is), a finished page's line counting the findings left open, each claim (its first
sentence as a heading, the rest under it, the labels of the caveats it lands, each block's caption, values, notes and code's lines), explore and the next steps, then the
appendix under its heading, each part under its own heading and the line saying what is inside: the arms, every table
the input holds (:func:`~threetears.evals.analysis.report.parts.full_results.laid_out`), what was left out and why,
Method (each term with the labels of the caveats it lands), the checks, the review findings left open; then the made
line.

A block's values are :func:`~threetears.evals.analysis.analyst.blocks.values_table`'s, the table the analyst and the
editor read. Nothing quoted is structure: the document's prose is laid out by the writers every page shares
(:mod:`~threetears.evals.analysis.report.md_parts`), which escape a line's opening so it opens no block, escape every
``<`` and entity (:func:`~threetears.evals.analysis.report.md_parts.escaped`) so no field is markup wherever in a line
it sits, and print a table cell on one line with its pipes escaped.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence

from threetears.evals.analysis.analyst.blocks import values_table
from threetears.evals.analysis.report.blocks import ChartBlock, TableBlock
from threetears.evals.analysis.report.doc_page.compare_text import compare_rows, strip_lines
from threetears.evals.analysis.report.doc_page.appendix import first_arm, pass_rules, result_tables
from threetears.evals.analysis.report.doc_page.model import (
    DocCaveatLine,
    DocClaim,
    DocConfidence,
    DocPage,
    caveat_parts,
    caveats_said,
    caveats_line,
    draft_line,
    masthead_parts,
    open_findings_line,
    smaller_caveats,
)
from threetears.evals.analysis.report.doc_page.words import (
    APPENDIX_TITLE,
    BEFORE_RELYING,
    CHECKED_MARK,
    EVIDENCE_TITLE,
    FINDINGS_TITLE,
    CHECKS_TITLE,
    METHOD_TITLE,
    NEXT_TITLE,
    OMITTED_TITLE,
)
from threetears.evals.analysis.report.html_parts import check_anchor
from threetears.evals.analysis.report.md_parts import (
    code_span,
    escaped,
    inert,
    markdown_table,
    one_line,
    paragraphs,
    table_lines,
)
from threetears.evals.analysis.report.parts.appendix_words import (
    CHECKS_SAID,
    FINDINGS_SAID,
    METHOD_SAID,
    OMITTED_SAID,
    PASS_RULE_HEADER,
    PASS_RULE_TITLE,
    counted,
)
from threetears.evals.analysis.report.parts.full_results import LaidTable, arms_laid, laid_out
from threetears.evals.analysis.report.parts.model import PageMasthead
from threetears.evals.analysis.style import check_definition
from threetears.evals.kernel.text_block import under

#: The module's entry point, which the campaign page's serializer calls for a report document's page (the report
#: read).
__all__ = ["doc_page_markdown"]

#: Each claim weight's heading level: its type size, and nothing else.
_WEIGHT_HEADINGS = {"lead": "## ", "support": "### ", "detail": "#### "}


def _masthead(masthead: PageMasthead) -> str:
    return inert(" · ".join(one_line(part) for part in masthead_parts(masthead)))


def _values(block: ChartBlock | TableBlock) -> list[str]:
    headers, rows = values_table(block)
    return markdown_table(headers, rows) if rows else ["_(no rows)_"]


def _caveats(labels: list[str]) -> str:
    """The caveats landed beside a claim or a Method term, by label, as code's line (:func:`caveats_line`), words as
    given: the writer escapes the line."""
    return caveats_line(labels)


def _caveat(line: DocCaveatLine) -> str:
    """One caveat as a list item: its fact in bold, then when it matters, or code's checked line, marked."""
    fact, then = caveat_parts(line)
    return f"- {CHECKED_MARK + ' ' if line.checked else ''}**{escaped(fact)}**{escaped(then)}"


def _confidence(confidence: DocConfidence) -> list[str]:
    """The caveats page one says after their bold lead-in, then
    the rest folded under their count; nothing where there is none of it."""
    said = caveats_said(confidence)
    lines = []
    if said:
        lines += [f"**{BEFORE_RELYING}:** {escaped(said)}", ""]
    if confidence.rest:
        words = [] if confidence.sure or confidence.form == "low" else [inert(confidence.words), ""]
        lines += [f"<details><summary>{smaller_caveats(confidence)}</summary>", "", *words]
        lines += [*(_caveat(line) for line in confidence.rest), "", "</details>", ""]
    return lines[:-1]


def _claim(claim: DocClaim) -> list[str]:
    lines = [f"{_WEIGHT_HEADINGS[claim.weight]}{escaped(one_line(claim.text))}"]
    if claim.body:
        lines += ["", *paragraphs(claim.body)]
    if claim.caveats:
        lines += ["", inert(f"_{_caveats(claim.caveats)}_")]
    for evidence in claim.evidence:
        lines += ["", *paragraphs(evidence.caption)]
        if evidence.chart is not None:
            lines += ["", *_values(evidence.chart.chart)]
            lines += [line for note in evidence.chart.notes for line in ("", inert(one_line(note)))]
        if evidence.degraded:
            lines += ["", inert(f"_{one_line(evidence.degraded)}_")]
    return lines


def _record(title: str, said: str) -> list[str]:
    """The opening of one part of the appendix: its heading, then what is inside."""
    return [f"### {escaped(one_line(title))}", "", inert(f"_{one_line(said)}_"), ""]


def _laid(laid: LaidTable, *, lead: str = "") -> list[str]:
    """A table laid out: how to read it, then each part's heading, lines and rows."""
    lines = _record(laid.title, laid.said)
    for line in (*([lead] if lead else []), *laid.lead):
        lines += [inert(one_line(line)), ""]
    group = ""
    for one in laid.parts:
        if one.group and one.group != group:
            lines += [f"#### {escaped(one_line(one.group))}", ""]
        group = one.group
        level = "#####" if one.group else "####"
        lines += [f"{level} {escaped(one_line(one.heading))}", ""] if one.heading else []
        lines += [inert(f"_{one_line(one.fold)}_"), ""] if one.fold else []
        lines += [said for line in one.lead for said in (inert(one_line(line)), "")]
        if one.table is not None:
            lines += [*table_lines(one.table), ""]
        lines += [said for line in one.notes for said in (inert(one_line(line)), "")]
    return lines[:-1]


def _pass_rule_lines(rules: TableBlock) -> list[str]:
    """What a pass is, an item of Method: one line, or a line per aspect under it."""
    said = [f"{PASS_RULE_HEADER} {row['rule'].text}" for row in rules.rows]
    title = f"- **{PASS_RULE_TITLE}**"  # one line: the title is a constant of code's
    if len(said) == 1:
        return [f"{title} {escaped(one_line(said[0]))}"]
    return [
        title,
        *(
            f"  - {escaped(one_line(row['aspect'].text))}: {escaped(one_line(line))}"
            for row, line in zip(rules.rows, said, strict=True)
        ),
    ]


def _lines(page: DocPage) -> Iterator[list[str]]:
    """Each part's lines, in the page's order; a blank line goes between parts."""
    yield [_masthead(page.masthead)]
    if page.stopped:
        yield [inert(f"**{one_line(page.stopped)}**")]
    if page.moved:
        yield [inert(f"**{one_line(page.moved)}**")]
    if page.awaited:
        yield [inert(f"**{one_line(page.awaited)}**")]
    if page.draft:
        yield [inert(f"**{draft_line(page)}**")]
    if page.degraded:
        yield [inert(f"**{one_line(page.degraded)}**")]
    yield [f"# {escaped(one_line(page.headline))}"]
    if page.confidence.form == "low":
        yield [inert(f"**{page.confidence.words}**")]
    if page.strip:
        yield [
            line
            for part in page.strip
            for line in under("\n".join(f"- {escaped(said)}" for said in strip_lines(part, bold=True)), "  ", first="")
        ]
    if page.lede:
        yield paragraphs(page.lede)
    if page.flag:
        yield [inert(f"**{one_line(page.flag)}**")]
    if page.tests:
        yield [
            inert(f"{page.tests_title}:"),
            "",
            *(
                f"- **{escaped(one_line(test.aspect))}:** {escaped(one_line(test.text))}"
                + (f" ({escaped(one_line(test.checks))})" if test.checks else "")
                for test in page.tests
            ),
        ]
    if page.compare is not None:
        yield markdown_table(*compare_rows(page.compare))
        for note in filter(None, [page.compare.missed, *page.compare.notes]):
            yield [inert(f"_{note}_")]
    if page.also_tested:
        yield [inert(one_line(page.also_tested))]
    if page.decision_title:
        yield [f"## {escaped(one_line(page.decision_title))}"]
    for entry in page.decision:
        yield [inert(f"**{one_line(entry.title)}:** {one_line(entry.text)}")]
    if caveats := _confidence(page.confidence):
        yield caveats
    if opened := open_findings_line(page):
        yield [inert(f"_{opened}_")]
    for claim in page.claims:
        yield _claim(claim)
    if page.explore is not None:
        yield [f"## {escaped(one_line(page.explore.title))}", "", *table_lines(page.explore)]
    if page.next:
        yield [
            f"## {NEXT_TITLE}",
            "",
            *(f"- {inert(one_line(step.text))} _{escaped(one_line(step.settles))}_" for step in page.next),
        ]
    yield [f"## {APPENDIX_TITLE}"]
    key = page.arms_key
    yield _laid(arms_laid(key), lead=key.takeaway)
    for table in result_tables(page):
        yield _laid(laid_out(table, first=first_arm(page)))
    if page.omitted:
        yield [
            *_record(OMITTED_TITLE, OMITTED_SAID.format(count=counted(len(page.omitted), "thing"))),
            *(f"- **{escaped(one_line(item.what))}** {escaped(one_line(item.why))}" for item in page.omitted),
        ]
    rules = pass_rules(page)
    yield [
        *_record(METHOD_TITLE, METHOD_SAID.format(count=counted(len(page.method) + (rules is not None), "note"))),
        *(_pass_rule_lines(rules) if rules is not None else []),
        *(
            f"- **{escaped(one_line(item.term))}** {escaped(one_line(item.text))}"
            + (f" _{escaped(one_line(_caveats(item.caveats)))}_" if item.caveats else "")
            for item in page.method
        ),
    ]
    if page.checks:
        yield [
            *_record(CHECKS_TITLE, CHECKS_SAID.format(count=counted(len(page.checks), "check"))),
            *(
                f'- <a id="{check_anchor(check.name)}"></a>**{escaped(one_line(check.name))}**: '
                f"{check_definition([(check.expression, None)], span=code_span)}"
                for check in page.checks
            ),
        ]
    if page.findings:
        yield [
            *_record(FINDINGS_TITLE, FINDINGS_SAID.format(count=counted(len(page.findings), "finding"))),
            *(
                f"- **{escaped(finding.severity)}** · {escaped(one_line(finding.about))}: {escaped(one_line(finding.said))}"
                for finding in page.findings
            ),
        ]
    if page.made:
        yield [inert(f"_{one_line(page.made)}_")]


def doc_page_markdown(page: DocPage, *, record: Sequence[str] = ()) -> str:
    """Write a report document's page as Markdown (this module's account).

    :param page: The page.
    :param record: Lines this package wrote (the campaign's folds, each failed or lost trial's record in them), laid
        out after the document under their own heading, the document left as it is; none by default.
    :return: The Markdown, ending in a newline.
    """
    out: list[str] = []
    for lines in _lines(page):
        if out:
            out.append("")
        out += lines
    if record:
        out += ["", f"## {EVIDENCE_TITLE}", *record]
    return "\n".join(out) + "\n"
