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
- ``.bluf``, page one: the ``h1`` headline; how weak the call is, only where it is weak (``.sure``); the ``.strip``, a
  ``dl`` of what to do, how sure, what switching costs and what would change this, each only where something supplies it;
  the ``.lede`` and the amber ``.flag`` where the document has one; the comparison table (``.versus``): a row per test
  with what it tests under its name, each measure's columns side by side, how big its change could be drawn against no
  change (or two amounts of money as two bars) and a verdict set stronger the less likely luck is; where several arms
  are compared, a block of rows per test, an arm a row; under it the line saying what its drawn line and luck are; what
  an aspect with no row of its own tests (``.tests``, ``data-part="tests"``), and the arms the table leaves out
  (``.also``); the entries (``.points``), under an ``h2`` naming what they are read about, a ``dl`` of what each is and
  what it says; and the caveats (``.before``, ``data-part="confidence"``): the ones page one says as an entry in a box of its own (``.weigh``), then the rest in one closed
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
    DocCompareGroup,
    DocCompareRow,
    DocConfidence,
    DocEntry,
    DocEvidence,
    DocFinding,
    DocNext,
    DocOmitted,
    DocPage,
    DocStripPart,
    DocTest,
    caveat_parts,
    caveats_said,
    caveats_line,
    draft_line,
    masthead_parts,
    open_findings_line,
    smaller_caveats,
)
from threetears.evals.analysis.report.doc_page.words import (
    AGAINST_SAID,
    APPENDIX_TITLE,
    BEFORE_RELYING,
    CHECKS_TITLE,
    COMPARE_CANDIDATE,
    COMPARE_CHANGE,
    COMPARE_COSTS,
    COMPARE_EXTRA,
    COMPARE_OPTION,
    COMPARE_PLACE,
    COMPARE_VALUE,
    EVIDENCE_TITLE,
    FINDINGS_TITLE,
    METHOD_TITLE,
    NEXT_TITLE,
    OMITTED_TITLE,
    OVER_COST,
    OVER_ON,
    OWN_FIGURE,
    RANGE_LIKELY,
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
from threetears.evals.analysis.report.luck_words import LUCK_TAGS, SO_HEADER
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
from threetears.evals.analysis.report.svg import amount_bars_svg, interval_glyph_svg
from threetears.evals.analysis.report.words import label_case

#: The module's entry point, which the campaign page's serializer calls for a report document's page (the report
#: read).
__all__ = ["doc_page_html"]

#: The flag's mark, hidden from a screen reader, which reads the words.
_FLAG_MARK = '<b aria-hidden="true">!</b>'

#: A checked caveat's list item: code's line, the kit's ``li.checked``.
_CHECKED = ' class="checked"'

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


#: A range or a tag in a verdict's parentheses, which a line break never splits.
_TOGETHER = re.compile(r"\([^()]*\)")

#: What a cost's verdict opens on, which its column's head says.
_COSTS = "costs "


def _verdict(row: DocCompareRow, *, headed: bool) -> str:
    """What the gap comes to over how often luck alone would give it, in one cell: a verdict and the figure it is read
    from, but where there is no sign of a difference: how often luck gives nothing is no answer to read, and the full
    results hold it. A cost's drops the word its column's head says where it has one."""
    words = row.so.removeprefix(_COSTS) if headed else row.so
    if headed and row.strength != "none":
        # The luck under it and its weight say the band, so the tag is not said twice.
        words = words.replace(f" ({LUCK_TAGS[row.strength]})", "")
    said = _TOGETHER.sub(lambda aside: aside.group().replace(" ", "\N{NO-BREAK SPACE}"), words)
    # A verdict opening on its arm's name keeps the name as it is written; any other opens as a sentence does.
    said = _said(said if row.arm and row.so.startswith(f"{row.arm} ") else label_case(said))
    luck = f'<span class="luck">luck: {_said(row.luck)}</span>' if row.luck and not row.quiet else ""
    return f'<td class="so" data-luck="{row.strength}">{said}{luck}</td>'


def _figure(value: str, said: str, *, first: bool = False) -> str:
    """One figure, naming whose it is for a phone, which stacks a row and has no head over its figures."""
    return f'<td class="r{" first" if first else ""}" data-of="{escape(said)}">{_said(value)}</td>'


def _own(group: DocCompareGroup, arm: str) -> str:
    return OWN_FIGURE["passes" if group.passes else "spend" if group.spend else "other"].format(arm=arm)


def _drawn_range(row: DocCompareRow, span: float) -> str:
    """How big the row's change could be, drawn against no change on the scale every row of its column shares, over the
    same range in words; why there is none where there is none."""
    if row.range is None:
        return f'<td class="range"><span class="none">{_said(row.no_range)}</span></td>'
    held = row.range
    glyph = interval_glyph_svg(held.change, held.low, held.high, unit="", scale=(-span, span), said=held.title)
    return (
        f'<td class="range" style="--arm:var({escape(row.token)})">{glyph}'
        f'<span class="ends">{escape(RANGE_LIKELY.format(range=held.text))}</span></td>'
    )


def _cells(row: DocCompareRow | None, group: DocCompareGroup, compare: DocCompare) -> str:
    """One measure's cells of a row: the two figures or the arm's own, then what is drawn, then what it comes to."""
    if row is None:
        return "".join(f'<td class="{name}"></td>' for name in _columns(group, compare))
    if group.spend and compare.several:
        likely = f'<span class="ends">{escape(RANGE_LIKELY.format(range=row.range.text))}</span>' if row.range else ""
        extra = _said(row.change or row.value)
        return f'<td class="r first" data-of="{escape(COMPARE_EXTRA)}">{extra}{likely}</td>{_verdict(row, headed=True)}'
    if compare.several:
        # The candidate heads its own block, so what a figure is of is the measure: the pass rate's word, else its name.
        named = label_case(_own(group, "").strip()) if group.passes else group.measure
        figures = _figure(row.value, named, first=True)
    else:
        figures = _figure(row.control_value, _own(group, compare.control), first=True)
        figures += _figure(row.value, _own(group, row.arm))
    if not group.spend:
        return figures + _drawn_range(row, _span(group)) + _verdict(row, headed=False)
    bars = ""
    if row.amounts is not None:
        top = max(max(one.amounts) for one in group.rows if one.amounts is not None)
        said = f"{row.control_value} against {row.value}"
        bars = amount_bars_svg(row.amounts, top=top, tokens=(compare.token, row.token), said=said)
    return f'{figures}<td class="bars">{bars}</td>{_verdict(row, headed=True)}'


def _span(group: DocCompareGroup) -> float:
    """How far each side of no change a measure's ranges are drawn: its widest row, with room at the ends."""
    held = [row.range for row in group.rows if row.range is not None]
    ends = [abs(end) for one in held for end in (one.low, one.high, one.change)]
    return max(ends, default=1.0) * 1.05 or 1.0


def _columns(group: DocCompareGroup, compare: DocCompare) -> list[str]:
    """A measure's columns, each by its cells' class."""
    if group.spend and compare.several:
        return ["r first", "so"]
    figures = ["r first"] if compare.several else ["r first", "r"]
    return [*figures, "bars" if group.spend else "range", "so"]


def _heads(group: DocCompareGroup, compare: DocCompare) -> str:
    """A measure's own column heads, under its name."""
    if group.spend and compare.several:
        names = [COMPARE_EXTRA, COMPARE_COSTS]
    else:
        figures = [COMPARE_VALUE[group.passes]] if compare.several else [compare.control, compare.arm]
        drawn = "" if group.spend else COMPARE_CHANGE[compare.controlled]
        names = [*figures, drawn, f"{compare.arm} costs" if group.spend else SO_HEADER]
    return "".join(
        f'<th scope="col" class="{kind}">{_said(name)}</th>' if name else f'<td class="{kind}"></td>'
        for name, kind in zip(names, _columns(group, compare), strict=True)
    )


def _test_said(test: DocTest | None) -> str:
    """What an aspect tests, under its name: the writer's line and how many checks a pass takes."""
    if test is None:
        return ""
    checks = f' <span class="n">({escape(test.checks)})</span>' if test.checks else ""
    return f'<span class="what" dir="auto">{_prose(test.text)}{checks}</span>'


def _against(compare: DocCompare, aspect: str) -> str:
    """What the arm a block's rows are read against came to on each measure, said once over them."""
    values = [next((row.control_own for row in group.rows if row.aspect == aspect), "") for group in compare.groups]
    said = AGAINST_SAID.format(arm=compare.control, values=", ".join(value for value in values if value))
    return f'<span class="against">{_said(said)}</span>'


def _over(rows: Sequence[DocCompareRow | None], groups: Sequence[DocCompareGroup]) -> str:
    """What a row's figures are over where they are not the arms' own, naming the measure where the others' are."""
    held = [(row.over if row is not None else "", group) for row, group in zip(rows, groups, strict=True)]
    if len({said for said, _ in held}) == 1:
        lines = [held[0][0]]
    else:
        lines = [
            OVER_ON.format(measure=OVER_COST if group.spend else group.measure, over=said)
            for said, group in held
            if said
        ]
    return "".join(f'<span class="over">{_said(said)}</span>' for said in lines if said)


def _compare(compare: DocCompare, tests: Sequence[DocTest], tests_title: str) -> str:
    """Page one's comparison table: a row per test, its measures side by side, where one arm is compared; a block of rows
    per test, one an arm, where several are, with what they are read against said once over each block."""
    held = {test.aspect: test for test in tests}
    by_key = [{(row.aspect, row.arm): row for row in group.rows} for group in compare.groups]
    keys = list(dict.fromkeys(key for rows in by_key for key in rows))
    width = 1 + sum(len(_columns(group, compare)) for group in compare.groups)
    bodies = []
    for aspect in dict.fromkeys(aspect for aspect, _ in keys):
        about = f"<b>{_said(aspect)}</b>{_test_said(held.get(aspect))}"
        rows = []
        if compare.several:
            rows.append(
                f'<tr class="of"><th scope="rowgroup" colspan="{width}">{about}{_against(compare, aspect)}</th></tr>'
            )
        for key in (key for key in keys if key[0] == aspect):
            found = [rows_of.get(key) for rows_of in by_key]
            named = f'<b class="arm">{_said(key[1])}</b>' if compare.several else about
            over = _over(found, compare.groups)
            cells = "".join(_cells(row, group, compare) for row, group in zip(found, compare.groups, strict=True))
            rows.append(f'<tr><th scope="row">{named}{over}</th>{cells}</tr>')
        bodies.append(f"<tbody>{''.join(rows)}</tbody>")
    first = tests_title or COMPARE_PLACE
    if compare.several:
        first = COMPARE_CANDIDATE if compare.controlled else COMPARE_OPTION
    over = "".join(
        f'<th scope="colgroup" class="first" colspan="{len(_columns(group, compare))}">{_said(group.head)}</th>'
        for group in compare.groups
    )
    heads = "".join(_heads(group, compare) for group in compare.groups)
    gathered = dict.fromkeys(group.quiet for group in compare.groups if group.quiet)
    quiet = "".join(f'<p class="how">{_said(said)}</p>' for said in gathered)
    notes = [*([compare.missed] if compare.missed else []), *compare.notes]
    reading = "".join(f'<p class="how">{_said(note)}</p>' for note in notes)
    wide = " wide" if len(compare.groups) > 1 else ""
    return (
        f'<div class="versus{wide}{" several" if compare.several else ""}" data-part="compare"><div class="tbl"><table>'
        f'<thead><tr class="heads"><td></td>{over}</tr><tr><th scope="col">{_said(first)}</th>{heads}</tr></thead>'
        f"{''.join(bodies)}</table></div>{quiet}{reading}</div>"
    )


def _strip(parts: Sequence[DocStripPart]) -> list[str]:
    """The answers under the headline, each its question over its answer, side by side, an answer of several lines (one a
    candidate) a line each; nothing for none."""
    if not parts:
        return []

    def said(text: str) -> str:
        lines = text.splitlines()
        return _prose(text) if len(lines) == 1 else "".join(f"<p>{_prose(line)}</p>" for line in lines)

    drawn = "".join(
        f'<div data-strip="{part.key}"><dt>{escape(part.title)}{_COLON}</dt><dd dir="auto">{said(part.text)}</dd></div>'
        for part in parts
    )
    return [f'<dl class="strip" data-part="strip">{drawn}</dl>']


#: The colon after a lead-in set in a column of its own: read aloud and copied, never drawn.
_COLON = '<span class="colon">:</span>'


def _entry(entry: DocEntry) -> str:
    return (
        f'<div data-slot="{escape(entry.key)}"><dt dir="auto">{_prose(entry.title)}{_COLON}</dt>'
        f'<dd dir="auto">{_prose(entry.text)}</dd></div>'
    )


def _tests(page: DocPage) -> list[str]:
    """What each aspect tests, small, where no row of the table says it: a page with no table, or an aspect the table
    holds in a line under it."""
    drawn = {row.aspect for group in page.compare.groups for row in group.rows} if page.compare is not None else set()
    left = [test for test in page.tests if test.aspect not in drawn]
    if not left:
        return []
    rows = "".join(
        f'<div><dt>{_said(test.aspect)}{_COLON}</dt><dd dir="auto">{_prose(test.text)}'
        + (f' <span class="n">({escape(test.checks)})</span>' if test.checks else "")
        + "</dd></div>"
        for test in left
    )
    title = "" if drawn else f"<p>{escape(page.tests_title)}</p>"
    return [f'<div class="tests" data-part="tests">{title}<dl>{rows}</dl></div>']


def _entries(page: DocPage) -> list[str]:
    """Page one's entries, a label column and a text column, under the heading that says what they are read about."""
    if not page.decision:
        return []
    title = f"<h2>{_said(page.decision_title)}</h2>" if page.decision_title else ""
    return [f'<div class="points" data-part="decision">{title}<dl>{"".join(map(_entry, page.decision))}</dl></div>']


def _caveat_said(line: DocCaveatLine) -> str:
    return _prose("".join(caveat_parts(line)))


def _confidence(confidence: DocConfidence, opened: str) -> str:
    """Page one's caveats in the entries' two columns, boxed
    apart from them (they qualify the call, where an entry supports it), every other in one closed fold under their
    count, then how many review findings are ``opened``, linked to their list; nothing where there is none of it."""
    parts = []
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
        *_strip(page.strip),
        *([f'<p class="lede" dir="auto">{_prose(page.lede)}</p>'] if page.lede else []),
        *(
            [f'<div class="flag" data-part="flag">{_FLAG_MARK}<div>{_prose(page.flag)}</div></div>']
            if page.flag
            else []
        ),
        *([_compare(page.compare, page.tests, page.tests_title)] if page.compare is not None else []),
        *_tests(page),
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
        *([f'<p class="callout warn" data-part="awaited">{escape(page.awaited)}</p>'] if page.awaited else []),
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
