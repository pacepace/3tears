"""A report document's page as one self-contained HTML page, in the default mode (the kit's one script draws each
chart) or the static mode (nothing runs or loads; every chart is drawn on the server as inline SVG above its table of
values).

The page is the kit's, as the retired planned page laid it out,
with no class, style or script of its own:

- ``.page`` > ``.mast``, the campaign's name its first line; then code's lines, each only where it holds, in this
  order: where a run the document was written over did not finish, what stopped it, as a ``.callout.warn``
  (``data-part="stopped"``); on the page the campaign is served, where its evidence has moved since the document was
  written, what moved and to regenerate, as a ``.callout.warn`` (``data-part="moved"``); on a draft, that its
  editor's review left findings open, as a ``.callout.warn`` (``data-part="draft"``); where part of a
  stored document no longer reads, code's note, as a ``.callout.warn`` (``data-part="degraded"``);
- ``.bluf``, page one: the ``h1`` headline; how weak the call is, only where it is weak (``.sure``); the ``.lede`` and
  the amber ``.flag`` where the document has one; what each aspect tests (``.tests``, ``data-part="tests"``); the comparison table (``.versus``, a row group per measure, its verdict
  words set stronger the less likely luck is) with the one line saying how to read luck, and the arms it leaves out
  (``.also``); the entries (``.points``), under an ``h2`` naming what they are read about, a ``dl`` of what each is and
  what it says; and the caveats (``.before``, ``data-part="confidence"``): how sure the call is where no luck figure
  says it, the ones page one says as an entry in a box of its own (``.weigh``), then the rest in one closed
  ``<details>`` under their count, a checked one as ``li.checked``; and on a finished page with review findings open, how many (``.open``, ``data-part="open"``), linked
  to where they are listed;
- each claim a ``section`` (``data-part="claim"``, ``id="claim-<place>"``) headed by its first sentence at its weight's
  size (an ``h2`` for a lead claim, an ``h3`` for support, a ``.takeaway`` paragraph for detail), what else it says as a
  paragraph under it, then each evidence
  block in its ``.evidence``: its caption as the ``.title`` line above it, its ``.fig`` (or the table of its values),
  and code's lines under it as ``.cap``;
- the explore table and the next steps, each its own ``section``;
- the appendix under its ``.part`` divider (``data-part="appendix"``), a short list of closed folds
  (``details.record``), each summary a title and what is inside: the arms, every table the input holds
  (:func:`~threetears.evals.analysis.report.parts.full_results.laid_out`), what was left out and why, Method
  (``dl.method``), the checks, the review findings left open (``id="findings"``); then the made line, never folded; the
  caveats a claim or a Method term lands, by label, as code's ``.cap`` line under it. A link's id sits inside its fold,
  never on it: a browser opens a fold for a target within it, with no script, and leaves a targeted fold shut;
- the kit's script, last, on the default page only.

**Nothing written into a field can make the page run or load anything**, as on every page this package writes: every
text node is escaped before any markup is made of it (:mod:`~threetears.evals.analysis.report.html_parts`), and a
chart's data reaches the page only as JSON escaped into its ``data-chart`` attribute. **The static page** is the
default page less exactly the kit's script and each chart's ``div.chart``, plus each chart drawn on
the server as inline SVG.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from threetears.evals.analysis.report.blocks import ChartBlock, TableBlock
from threetears.evals.analysis.report.chart_levels import levels_said
from threetears.evals.analysis.report.doc_page.appendix import first_arm, pass_rules, result_tables
from threetears.evals.analysis.report.doc_page.model import (
    DocCaveatLine,
    DocCheck,
    DocClaim,
    DocCompare,
    DocCompareRow,
    DocConfidence,
    DocEntry,
    DocEvidence,
    DocFinding,
    DocNext,
    DocOmitted,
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
    CHECKS_TITLE,
    COMPARE_CANDIDATE,
    COMPARE_PLACE,
    EVIDENCE_TITLE,
    FINDINGS_TITLE,
    METHOD_TITLE,
    NEXT_TITLE,
    OMITTED_TITLE,
)
from threetears.evals.analysis.report.html_parts import (
    KIT_JS,
    chart_html,
    check_anchor,
    check_header_links,
    escape,
    grid_html,
    held_whole,
    inline_html,
    one_line,
    page_head,
)
from threetears.evals.analysis.report.luck_words import LUCK_HEADER, SO_HEADER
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
from threetears.evals.analysis.style import check_definition
from threetears.evals.analysis.report.parts.model import PageArmsKey, PageMasthead

#: The module's entry point, which the campaign page's serializer calls for a report document's page (the report
#: read).
__all__ = ["doc_page_html"]

#: The flag's mark, hidden from a screen reader, which reads the words.
_FLAG_MARK = '<b aria-hidden="true">!</b>'

#: A checked caveat's list item: code's line, the kit's ``li.checked``.
_CHECKED = ' class="checked"'

#: How a luck figure's words end (:func:`~threetears.evals.analysis.report.luck_words.luck_said`).
_OF_THE_TIME = " of the time"

#: Each claim weight's heading: its type size, and nothing else.
_WEIGHT_TAGS = {
    "lead": ('<h2 dir="auto">', "</h2>"),
    "support": ('<h3 dir="auto">', "</h3>"),
    "detail": ('<p class="takeaway" dir="auto">', "</p>"),
}


def _prose(text: str) -> str:
    """Analyst prose as a page line: escaped, its bold and code made markup, each of its lines broken where it
    breaks, and each hyphenated word (a model's name, an arm's id: ``qwen3.8-flash``) held whole, as a table's cell
    holds it, so a headline never breaks one after its hyphen."""
    return "<br>".join(held_whole(inline_html(line.strip())) for line in text.splitlines() if line.strip())


def _said(text: str) -> str:
    """A line code writes on the page, escaped, each hyphenated word in it held whole (a model's name, an arm's id),
    as analyst prose holds it (:func:`_prose`)."""
    return held_whole(escape(text))


def _masthead(masthead: PageMasthead, campaign: str) -> str:
    # The campaign's name its own first line, as a code page's title is; then each part as a reader's page prints it
    # (masthead_parts): the kind, the system in bold, then the rest. A flat row of spans a host reads part by part, so
    # no word in it is held in a span of its own.
    kind, system, *rest = masthead_parts(masthead)
    spans = [
        f'<span class="name">{escape(one_line(campaign))}</span>',
        f'<span class="kind">{escape(kind)}</span>',
        f"<span><b>{escape(system)}</b></span>",
        *(f"<span>{escape(part)}</span>" for part in rest),
    ]
    return '<div class="mast">' + "".join(spans) + "</div>"


def _luck(said: str) -> str:
    """How often luck would give the gap, the words its column's head already says set apart, so a phone, whose column
    is narrow, may leave them to the head."""
    share, of_the_time, after = said.partition(_OF_THE_TIME)
    if not of_the_time or after:
        return escape(said or "—")
    return f'{escape(share)}<span class="said">{escape(of_the_time)}</span>'


def _verdict(row: DocCompareRow) -> str:
    """What the gap comes to, the arm it opens on set apart as :func:`_luck`'s words are: its row or its column names
    it already."""
    named = f"{row.arm} "
    said = _TOGETHER.sub(lambda aside: aside.group().replace(" ", "\N{NO-BREAK SPACE}"), row.so.removeprefix(named))
    return (f'<span class="said">{_said(row.arm)} </span>' if row.so.startswith(named) else "") + escape(said)


def _compare_row(row: DocCompareRow, compare: DocCompare) -> str:
    """A row, each figure naming whose it is for a phone, which stacks a wide row and has no head over its figures."""
    arm = f'<span class="arm">{_said(row.arm)}</span>' if compare.several else ""
    over = f'<span class="over">{_said(row.over)}</span>' if row.over else ""
    return (
        f'<tr data-luck="{row.strength}"><th scope="row">{_said(row.aspect)}{arm}{over}</th>'
        f'<td class="r" data-of="{escape(compare.control)}">{_said(row.control_value)}</td>'
        f'<td class="r" data-of="{escape(row.arm)}">{_said(row.value)}</td>'
        f'<td class="luck">{_luck(row.luck)}</td><td class="so">{_verdict(row)}</td></tr>'
    )


#: A range or a tag in a verdict's parentheses, which a line break never splits.
_TOGETHER = re.compile(r"\([^()]*\)")

#: The longest name whose column a phone still has room for beside the verdict, and the longest verdict, less the arm it
#: names, that it sets in two lines there.
_NARROW_NAME = 8
_NARROW_VERDICT = 24


def _stacks(compare: DocCompare) -> bool:
    """Whether a phone sets each row as two lines, its aspect and verdict then its figures: where a name over a column, or
    an arm named in each row, would push the verdict past the edge, or a long verdict would stand in a tall thin column."""
    verdicts = [len(row.so.removeprefix(f"{row.arm} ")) for group in compare.groups for row in group.rows]
    named = max(len(compare.control), len(compare.arm))
    return compare.several or named > _NARROW_NAME or max(verdicts, default=0) > _NARROW_VERDICT


def _compare(compare: DocCompare) -> str:
    """Page one's comparison table: one measure heads its own first column; two are each a row group under its name."""
    one = len(compare.groups) == 1
    first = compare.groups[0].measure if one else COMPARE_PLACE
    heads = [
        f'<th scope="col">{_said(first)}</th>',
        f'<th scope="col" class="r">{_said(compare.control)}</th>',
        f'<th scope="col" class="r">{_said(COMPARE_CANDIDATE if compare.several else compare.arm)}</th>',
        f'<th scope="col" class="luck">{escape(LUCK_HEADER)}</th>',
        f'<th scope="col" class="so">{escape(SO_HEADER)}</th>',
    ]
    bodies = "".join(
        "<tbody>"
        + (
            ""
            if one
            else f'<tr class="of"><th scope="rowgroup" colspan="{len(heads)}">{_said(group.measure)}</th></tr>'
        )
        + "".join(_compare_row(row, compare) for row in group.rows)
        + (f'<tr class="quiet"><td colspan="{len(heads)}">{_said(group.quiet)}</td></tr>' if group.quiet else "")
        + "</tbody>"
        for group in compare.groups
    )
    reading = "".join(f'<p class="how">{_said(note)}</p>' for note in compare.notes)
    return (
        f'<div class="versus{" stacks" if _stacks(compare) else ""}" data-part="compare"><div class="tbl"><table><thead><tr>{"".join(heads)}</tr></thead>'
        f"{bodies}</table></div>{reading}</div>"
    )


#: The colon after a lead-in set in a column of its own: read aloud and copied, never drawn.
_COLON = '<span class="colon">:</span>'


def _entry(entry: DocEntry) -> str:
    return (
        f'<div data-slot="{escape(entry.key)}"><dt dir="auto">{_prose(entry.title)}{_COLON}</dt>'
        f'<dd dir="auto">{_prose(entry.text)}</dd></div>'
    )


def _tests(page: DocPage) -> list[str]:
    """What each aspect tests, small, between the headline and the table whose rows name them."""
    if not page.tests:
        return []
    rows = "".join(
        f'<div><dt>{_said(test.aspect)}{_COLON}</dt><dd dir="auto">{_prose(test.text)}'
        + (f' <span class="n">({escape(test.checks)})</span>' if test.checks else "")
        + "</dd></div>"
        for test in page.tests
    )
    return [f'<div class="tests" data-part="tests"><p>{escape(page.tests_title)}</p><dl>{rows}</dl></div>']


def _entries(page: DocPage) -> list[str]:
    """Page one's entries, a label column and a text column, under the heading that says what they are read about."""
    if not page.decision:
        return []
    title = f"<h2>{_said(page.decision_title)}</h2>" if page.decision_title else ""
    return [f'<div class="points" data-part="decision">{title}<dl>{"".join(map(_entry, page.decision))}</dl></div>']


def _caveat_said(line: DocCaveatLine) -> str:
    return _prose("".join(caveat_parts(line)))


def _confidence(confidence: DocConfidence, opened: str) -> str:
    """How sure the call is where the page's table cannot say, then page one's caveats in the entries' two columns, boxed
    apart from them (they qualify the call, where an entry supports it), every other in one closed fold under their
    count, then how many review findings are ``opened``, linked to their list; nothing where there is none of it."""
    parts = [f'<p class="how-sure">{escape(confidence.sure)}</p>'] if confidence.sure else []
    said = _prose(caveats_said(confidence, run_in=False))
    lead = (
        f'<dl><div><dt dir="auto">{escape(BEFORE_RELYING)}{_COLON}</dt><dd dir="auto">{said}</dd></div></dl>'
        if said
        else ""
    )
    fold = ""
    if confidence.rest:
        words = "" if confidence.sure or confidence.form == "low" else f"<p>{escape(confidence.words)}</p>"
        items = "".join(
            f'<li dir="auto"{_CHECKED if line.checked else ""}>{_caveat_said(line)}</li>' for line in confidence.rest
        )
        fold = f"<details><summary>{escape(smaller_caveats(confidence))}</summary>{words}<ul>{items}</ul></details>"
    link = f'<p class="open" data-part="open"><a href="#findings">{escape(opened)}</a></p>' if opened else ""
    if lead or fold or link:
        # Spaces between them, so a part that wraps starts its line flush with the text above it.
        weigh = " weigh" if lead else ""
        parts.append(f'<div class="caveats{weigh}">{" ".join(part for part in (lead, fold, link) if part)}</div>')
    if not parts:
        return ""
    return f'<div class="before" data-part="confidence" data-form="{escape(confidence.form)}">{"".join(parts)}</div>'


def _block(evidence: DocEvidence, chart_id: str, *, static: bool) -> str:
    """An evidence block as the page draws it: its caption as its title line, the block, then code's lines under it."""
    drawn = ""
    if evidence.chart is not None:
        block = evidence.chart.chart
        if isinstance(block, ChartBlock):
            drawn = chart_html(block, chart_id, static=static, figcaption=False)
        else:
            drawn = f'<div class="table-block" data-table="{escape(block.name)}">{grid_html(block)}</div>'
        drawn += "".join(f'<p class="cap">{_said(note)}</p>' for note in evidence.chart.notes)
    degraded = f'<p class="cap">{_said(evidence.degraded)}</p>' if evidence.degraded else ""
    return f'<div class="evidence"><p class="title" dir="auto">{_prose(evidence.caption)}</p>{drawn}{degraded}</div>'


def _levels_said(claims: Sequence[DocClaim]) -> list[DocClaim]:
    """The claims with their evidence charts' heads set to state each interval level once on the page, in the order
    the page draws them (:func:`~threetears.evals.analysis.report.chart_levels.levels_said`, #1128)."""
    placed = [
        (at, place, evidence.chart)
        for at, claim in enumerate(claims)
        for place, evidence in enumerate(claim.evidence)
        if evidence.chart is not None
    ]
    said = levels_said([chart.chart for _, _, chart in placed])
    moved = {
        (at, place): chart.model_copy(update={"chart": block})
        for (at, place, chart), block in zip(placed, said, strict=True)
        if block is not chart.chart
    }
    return [
        claim.model_copy(
            update={
                "evidence": [
                    evidence.model_copy(update={"chart": moved[at, place]}) if (at, place) in moved else evidence
                    for place, evidence in enumerate(claim.evidence)
                ]
            }
        )
        if any(key[0] == at for key in moved)
        else claim
        for at, claim in enumerate(claims)
    ]


def _claim(claim: DocClaim, *, static: bool) -> str:
    opening, closing = _WEIGHT_TAGS[claim.weight]
    blocks = "".join(
        _block(evidence, f"claim-{claim.place}-{index}", static=static) for index, evidence in enumerate(claim.evidence)
    )
    body = f'<p class="body" dir="auto">{_prose(claim.body)}</p>' if claim.body else ""
    return (
        f'<section data-part="claim" data-weight="{escape(claim.weight)}" id="claim-{claim.place}">'
        f"<header>{opening}{_prose(claim.text)}{closing}{body}{_caveats(claim.caveats)}</header>{blocks}</section>"
    )


def _caveats(labels: Sequence[str]) -> str:
    """The caveats landed beside a claim or a Method term, by label, as code's line; nothing for none."""
    if not labels:
        return ""
    return f'<p class="cap" data-part="caveats">{_said(caveats_line(labels))}</p>'


def _explore(explore: TableBlock) -> str:
    return (
        f'<section data-part="explore"><header><h2>{escape(explore.title)}</h2></header>{grid_html(explore)}</section>'
    )


def _next(steps: Sequence[DocNext]) -> str:
    items = "".join(f"<li>{_prose(step.text)} <em>{_prose(step.settles)}</em></li>" for step in steps)
    return f'<section data-part="next"><header><h2>{escape(NEXT_TITLE)}</h2></header><ul>{items}</ul></section>'


def _fold(part: str, title: str, said: str, body: str, *, anchor: str = "") -> str:
    """One closed fold of the appendix: its title and what is inside, then its body, which carries the fold's id where
    a link lands on it, so the browser opens the fold (this module's account)."""
    landed = f' id="{anchor}"' if anchor else ""
    return (
        f'<details class="record" data-part="{part}"><summary><h3>{escape(title)}</h3> '
        f'<span class="said">{_said(said)}</span></summary><div class="record-body"{landed}>{body}</div></details>'
    )


def _laid(part: str, laid: LaidTable, *, lead: str = "") -> str:
    """A table laid out in its fold: how to read it, then each part's headings, lines and rows, a part that is a fold
    of its own closed inside it."""
    body = [f'<p class="cap">{_said(line)}</p>' for line in (*([lead] if lead else []), *laid.lead)]
    group = ""
    for one in laid.parts:
        if one.group and one.group != group:
            body.append(f"<h4>{_said(one.group)}</h4>")
        group = one.group
        level = "h5" if one.group else "h4"
        lines = [f'<p class="cap">{_said(line)}</p>' for line in one.lead]
        if one.table is not None:
            lines.append(f'<div class="table-block" data-table="{escape(laid.name)}">{grid_html(one.table)}</div>')
        lines += [f'<p class="cap gathered">{_said(line)}</p>' for line in one.notes]
        if one.fold:
            body.append(
                f'<details class="record inner"><summary><{level}>{_said(one.heading)}</{level}> '
                f'<span class="said">{_said(one.fold)}</span></summary><div class="record-body">{"".join(lines)}</div>'
                "</details>"
            )
        else:
            body += [f"<{level}>{_said(one.heading)}</{level}>"] if one.heading else []
            body += lines
    return _fold(part, laid.title, laid.said, "".join(body))


def _arms_key(key: PageArmsKey) -> str:
    return _laid("arms", arms_laid(key), lead=key.takeaway)


def _omitted(omitted: Sequence[DocOmitted]) -> str:
    terms = "".join(f"<dt>{_prose(item.what)}</dt><dd>{_prose(item.why)}</dd>" for item in omitted)
    said = OMITTED_SAID.format(count=counted(len(omitted), "thing"))
    return _fold("omitted", OMITTED_TITLE, said, f'<dl class="method">{terms}</dl>')


def _method(page: DocPage) -> str:
    """The method's terms, opened by what a pass is on each aspect, in words, each check in it linked to its rule."""
    terms = "".join(
        f"<dt>{_prose(item.term)}</dt><dd>{_prose(item.text)}{_caveats(item.caveats)}</dd>" for item in page.method
    )
    rules = pass_rules(page)
    if rules is not None:
        several = len(rules.rows) > 1
        said = "".join(
            f"<p>{f'<b>{_said(row["aspect"].text)}.</b> ' if several else ''}"
            f"{escape(PASS_RULE_HEADER)} {_checks_linked(row['rule'].text, page.checks)}</p>"
            for row in rules.rows
        )
        terms = f'<dt>{escape(PASS_RULE_TITLE)}</dt><dd class="rules">{said}</dd>{terms}'
    notes = METHOD_SAID.format(count=counted(len(page.method) + (rules is not None), "note"))
    return _fold("method", METHOD_TITLE, notes, f'<dl class="method">{terms}</dl>')


def _checks_linked(text: str, checks: Sequence[DocCheck]) -> str:
    """A line of code's with each goal check it names linked to that check's rule."""
    links = {escape(check.name): check_anchor(check.name) for check in checks}
    if not links:
        return _said(text)
    names = re.compile("|".join(re.escape(name) for name in sorted(links, key=len, reverse=True)))
    return held_whole(names.sub(lambda found: f'<a href="#{links[found[0]]}">{found[0]}</a>', escape(text)))


def _checks(checks: Sequence[DocCheck]) -> str:
    """The appendix's Checks list: each goal check's name, then the expression it stands for, escaped and set as code,
    whole, under the check's own id, which its headers link to."""
    terms = "".join(
        f'<dt id="{check_anchor(check.name)}">{escape(check.name)}</dt>'
        f"<dd>{check_definition([(check.expression, None)], span=lambda said: f'<code>{escape(said)}</code>')}</dd>"
        for check in checks
    )
    said = CHECKS_SAID.format(count=counted(len(checks), "check"))
    return _fold("checks", CHECKS_TITLE, said, f'<dl class="method">{terms}</dl>')


def _finding(finding: DocFinding) -> str:
    about = _said(finding.about)
    if finding.claim_place is not None:
        about = f'<a href="#claim-{finding.claim_place}">{about}</a>'
    return f"<li><b>{escape(finding.severity)}</b> · {about}: {_prose(finding.said)}</li>"


def _findings(findings: Sequence[DocFinding]) -> str:
    """The review findings left open, at the appendix's type size and measure (the kit's ``.method``), as Method and
    Checks beside them read."""
    items = "".join(_finding(finding) for finding in findings)
    said = FINDINGS_SAID.format(count=counted(len(findings), "finding"))
    return _fold("findings", FINDINGS_TITLE, said, f'<ul class="method">{items}</ul>', anchor="findings")


def _appendix(page: DocPage) -> list[str]:
    return [
        f'<div class="part" data-part="appendix"><h2>{escape(APPENDIX_TITLE)}</h2></div>',
        _arms_key(page.arms_key),
        *(_laid(table.name, laid_out(table, first=first_arm(page))) for table in result_tables(page)),
        *([_omitted(page.omitted)] if page.omitted else []),
        _method(page),
        *([_checks(page.checks)] if page.checks else []),
        *([_findings(page.findings)] if page.findings else []),
        *([f'<p class="cap" data-part="made">{_said(page.made)}</p>'] if page.made else []),
    ]


def _evidence_record(record: Sequence[str]) -> list[str]:
    """Code's record after the document, closed, under its own heading; nothing where none is passed."""
    if not record:
        return []
    return [
        f'<details class="section" data-part="evidence"><summary><h2>{escape(EVIDENCE_TITLE)}</h2></summary>'
        + "".join(record)
        + "</details>"
    ]


def doc_page_html(page: DocPage, *, static: bool = False, record: Sequence[str] = ()) -> str:
    """Write a report document's page as one standalone HTML page (this module's account).

    :param page: The page.
    :param static: Write the static page: no ``<script>``, no ``<link>``, every chart drawn as inline SVG above its
        table of values.
    :param record: Markup this package wrote (the campaign's folds, each failed or lost trial's record in them), laid
        out closed after the document, which it leaves as it is; none by default.
    :return: The page.
    """
    bluf = [
        f'<h1 dir="auto">{_prose(one_line(page.headline))}</h1>',
        *([f'<p class="sure">{escape(page.confidence.words)}</p>'] if page.confidence.form == "low" else []),
        *([f'<p class="lede" dir="auto">{_prose(page.lede)}</p>'] if page.lede else []),
        *(
            [f'<div class="flag" data-part="flag">{_FLAG_MARK}<div>{_prose(page.flag)}</div></div>']
            if page.flag
            else []
        ),
        *_tests(page),
        *([_compare(page.compare)] if page.compare is not None else []),
        *([f'<p class="also" data-part="also" dir="auto">{_prose(page.also_tested)}</p>'] if page.also_tested else []),
        *_entries(page),
        _confidence(page.confidence, open_findings_line(page)),
    ]
    parts = [
        *page_head(page.title, static=static),
        "<body>",
        '<div class="page">',
        '<article data-page="doc">',
        _masthead(page.masthead, page.title),
        *([f'<p class="callout warn" data-part="stopped">{escape(page.stopped)}</p>'] if page.stopped else []),
        *([f'<p class="callout warn" data-part="moved">{escape(page.moved)}</p>'] if page.moved else []),
        *([f'<p class="callout warn" data-part="draft">{escape(draft_line(page))}</p>'] if page.draft else []),
        *([f'<p class="callout warn" data-part="degraded">{escape(page.degraded)}</p>'] if page.degraded else []),
        '<div class="bluf">',
        *bluf,
        "</div>",
        *(_claim(claim, static=static) for claim in _levels_said(page.claims)),
        *([_explore(page.explore)] if page.explore is not None else []),
        *([_next(page.next)] if page.next else []),
        *_appendix(page),
        *_evidence_record(record),
        "</article>",
        "</div>",
        *([] if static else [f"<script>{KIT_JS}</script>"]),
        "</body>",
        "</html>",
    ]
    # A header naming a goal check links its row in the appendix's Checks list, as a code page's links its glossary.
    return check_header_links("\n".join(part for part in parts if part) + "\n", [check.name for check in page.checks])
