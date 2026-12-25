"""The page a report document draws: built from the document and its snapshot's report input alone.

Held over the 18 converted prototype documents (``fixtures/report_docs``), each against the snapshot it was written
from. The expected side is read from somewhere else than the page: ``block_render`` (the block the analyst saw), the
document itself, the input's arms, the figure keys and code's caveats.

- **Every document renders.** The 12 documents that name only what their snapshot holds (the second and third
  prototypes', and the first prototype's Kairo run) build strict, to HTML (default and static) and Markdown. The other
  6 of the first prototype name caveat ids their analyst made up, which code does not assign (kept as planted
  negatives), so strict refuses them by that caveat's path, and they render read as stored, degraded.
- **Every block is the block the analyst saw**: each evidence block's values table on the page is ``block_render``'s
  for the same kind, query, reference line and emphasis, row for row; a claim of two blocks draws both, in order; a
  reference line is code's, at the figure its key reads; emphasis is drawn.
- **The arms key** opens the appendix: every arm of the input in its order, the ones ``recommends`` names marked, no
  other; the four tradeoff documents recommend nothing, so none is. No table of configurations stands above it.
- **The appendix and Method** are always on the page, in every form, after every claim.
- **No internal id above the appendix**: no caveat id, measure key, claim id or arm id (where its name differs) is in
  the text above the appendix, which holds each block's values and every string its drawn chart shows a reader.
- **The appendix's own parts**: Method under its own heading, after what was left out; the editor's findings left
  open after it, each by its severity and the claim's place (linked) or the page; the made line last; none of it
  above the appendix. A caveat landed on a claim or a Method term is printed beside it by its label.
- **``story`` is read by nothing**: the page, its Markdown and its text are byte-identical whatever it says.
"""

from __future__ import annotations

import html
import json
import re
from functools import cache
from typing import Any, get_args

import pytest

from packages.evals.tests.plan_charts_support import PLAN_CHARTS
from packages.evals.tests.report_doc_support import LATER_DOCS, PROTOTYPE1_DOCS, converted_doc, snapshot_of
from threetears.evals.analysis.report.html_parts import check_anchor
from threetears.evals.analysis.analyst.blocks import block_render, values_table
from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.report.blocks import ChartBlock
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.html import doc_page_html
from threetears.evals.analysis.report.doc_page.markdown import doc_page_markdown
from threetears.evals.analysis.report.doc_page.model import DocPage
from threetears.evals.analysis.report.doc_page.text import above_appendix_text, doc_page_text
from threetears.evals.analysis.report.doc_page.words import (
    APPENDIX_TITLE,
    CAVEATS_TEMPLATE,
    DEGRADED_PAGE,
    FINDINGS_TITLE,
    METHOD_TITLE,
    OMITTED_TITLE,
    SEVERITY_WORDS,
    TANGLED_NOWHERE,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.figure_keys import format_figure, render, resolve
from threetears.evals.analysis.report.call import every_caveat, late_subject
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.kernel.report_doc import ReportDoc, ReportFinding, Story

#: Every converted document.
_ALL = PROTOTYPE1_DOCS + LATER_DOCS

#: The documents that name only what their snapshot holds, which build strict.
_VALID = ("prototype/kairo", *LATER_DOCS)

#: The first prototype's documents that name caveat ids their analyst made up: planted negatives.
_PLANTED = tuple(name for name in PROTOTYPE1_DOCS if name not in _VALID)

#: More rows than any fixture block holds, so a block's values table comes back whole.
_EVERY_ROW = 10_000


@cache
def _input(name: str) -> ReportInput:
    return ReportInput.model_validate(snapshot_of(name).report_input)


def _doc(name: str, **changes: Any) -> ReportDoc:
    return ReportDoc.model_validate({**converted_doc(name), **changes})


@cache
def _page(name: str) -> DocPage:
    return build(_doc(name), _input(name), strict=name in _VALID)


# --- every document renders ----------------------------------------------------------------------------------------


def test_twelve_documents_build_strict_and_six_are_planted_negatives() -> None:
    assert (len(_VALID), len(_PLANTED)) == (12, 6)


@pytest.mark.parametrize("name", _VALID)
def test_each_valid_document_renders_strict_to_html_and_markdown(name: str) -> None:
    """A document whose ids its snapshot holds builds strict, with nothing degraded, and every form is written."""
    page = _page(name)

    written, static, markdown = doc_page_html(page), doc_page_html(page, static=True), doc_page_markdown(page)

    assert page.degraded == ""
    assert written.startswith("<!doctype html>") and "<script>" in written
    assert "<script" not in static and "<link" not in static
    assert markdown.startswith(page.masthead.kind)
    assert all(evidence.chart is not None and not evidence.degraded for c in page.claims for evidence in c.evidence)


#: Each document's masthead where the report planner stored a plan on the same input: the plan's masthead, its keys
#: as code filled them when it stored the plan (``fixtures/plan_charts/``).
_STORED_MASTHEADS = {
    "prototype3/r1": "r1-anchor",
    "prototype3/r2": "r2-anchor",
    "prototype3/r3": "r3-anchor",
    "prototype3/r4": "r4-anchor",
    "prototype3/kairo": "r5-reference",
}

#: Each other shape's masthead, in full: a change over aspects, a choice over one aspect with its cases and repeats,
#: a measurement of one arm.
_MASTHEADS = {
    "prototype2/s1": (
        "Change · control vs candidates",
        "billing",
        "production vs 3 candidates · 3 aspects",
        "2026-10-01",
        False,
    ),
    "prototype2/s2": (
        "Choice · candidates compared",
        "answers",
        "3 arms · answers · 20 cases × 3 repeats",
        "2026-10-01",
        False,
    ),
    "prototype2/s3": ("Measurement · one arm", "accuracy", "2 aspects", "2026-10-01", False),
}


def _masthead(name: str) -> tuple[str, str, str, str, bool]:
    held = _page(name).masthead
    return (held.kind, held.system, held.counts, held.run_date, held.synthetic)


@pytest.mark.parametrize("name", sorted(_STORED_MASTHEADS))
def test_the_masthead_is_the_one_a_stored_plan_on_the_same_input_carries(name: str) -> None:
    """Code's masthead, its keys written out: the campaign's kind, the system, the counts (the control against the
    candidates, or the arms; the tasks, else the aspects, else the asked aspect; the cases and repeats) and the run
    date, as the planner's completion wrote it on the same input."""
    stored = json.loads((PLAN_CHARTS / f"{_STORED_MASTHEADS[name]}.json").read_text(encoding="utf-8"))["masthead"]
    report_input = _input(name)
    names = {arm.id: arm.name for arm in fact_arms(report_input)}
    assert _masthead(name) == (
        stored["kind"],
        stored["system"],
        render(stored["counts"], names, forms=PageForms.of(report_input)),
        render(stored["run_date"], names, forms=PageForms.of(report_input)),
        stored["synthetic"],
    )


@pytest.mark.parametrize("name", sorted(_MASTHEADS))
def test_the_masthead_of_each_other_shape_is_pinned_in_full(name: str) -> None:
    assert _masthead(name) == _MASTHEADS[name]


@pytest.mark.parametrize("name", _PLANTED)
def test_a_first_prototype_document_is_refused_strict_by_its_made_up_caveat_and_reads_degraded(name: str) -> None:
    """Strict refuses a caveat id code does not assign, naming its path; read as stored, the page renders and says so."""
    doc = _doc(name)
    assigned = {caveat.id for caveat in every_caveat(_input(name))}
    made_up = [i for i, caveat in enumerate(doc.confidence.caveats) if caveat.id not in assigned]
    assert made_up, "the first prototype's documents keep their made-up caveat ids as planted negatives"

    with pytest.raises(UnresolvableReference, match=re.escape(f"confidence.caveats[{made_up[0]}]")):
        build(doc, _input(name), strict=True)
    page = _page(name)

    assert page.degraded == DEGRADED_PAGE
    assert DEGRADED_PAGE in html.unescape(doc_page_html(page))
    assert DEGRADED_PAGE in doc_page_markdown(page)


# --- every block is the block the analyst saw ----------------------------------------------------------------------


@pytest.mark.parametrize("name", _VALID)
def test_every_block_is_the_values_block_render_returns(name: str) -> None:
    """Each block's values on the page are ``block_render``'s for its kind, query, reference line and emphasis."""
    doc, page, held = _doc(name), _page(name), _input(name)

    for written, drawn in zip(doc.claims, page.claims, strict=True):
        assert [evidence.block for evidence in drawn.evidence] == [evidence.block for evidence in written.evidence]
        for evidence, shown in zip(written.evidence, drawn.evidence, strict=True):
            seen = block_render(
                held,
                block_kind=evidence.block,
                query=evidence.query,
                reference=evidence.reference,
                emphasis=evidence.emphasis,
                limit=_EVERY_ROW,
                fits=lambda _block: True,
            )
            assert shown.chart is not None
            columns, rows = values_table(shown.chart.chart)
            assert (columns, rows) == (seen.columns, [row.cells for row in seen.rows])
            assert (shown.level, shown.unit) == (seen.level, seen.unit)


def test_a_claim_of_two_blocks_draws_both_in_its_order() -> None:
    """Kairo's lead claim rests on a bars block and a forest; the page draws both under it, in that order."""
    name = "prototype3/kairo"
    (lead, *_rest) = _page(name).claims
    written = doc_page_html(_page(name))
    claim = written[written.index('id="claim-1"') : written.index('id="claim-2"')]

    assert [evidence.block for evidence in lead.evidence] == ["bars", "forest"]
    assert [figure for figure in re.findall(r'data-figure="([^"]+)"', claim)] == ["bars", "forest"]
    assert claim.index(lead.evidence[0].caption[:20]) < claim.index(lead.evidence[1].caption[:20])


def test_a_reference_line_is_codes_at_the_figure_its_key_reads() -> None:
    """Kairo's forest draws the margin: the page names it at the figure ``block_render`` keys it to."""
    name = "prototype3/kairo"
    doc = _doc(name)
    (at, evidence) = next(
        (place, evidence)
        for place, claim in enumerate(doc.claims)
        for evidence in claim.evidence
        if evidence.reference == "margin"
    )
    seen = block_render(_input(name), block_kind=evidence.block, query=evidence.query, reference="margin")
    assert seen.reference is not None

    (shown,) = [one for one in _page(name).claims[at].evidence if one.block == evidence.block]

    assert (
        shown.reference
        == f"Margin {format_figure(resolve(seen.reference.key, _input(name)), forms=PageForms.of(_input(name)))}"
    )


def test_emphasis_is_drawn() -> None:
    """The fourth tradeoff's lead block stresses one arm; drawn without it, the chart the kit draws differs."""
    name = "prototype3/r4"
    doc = _doc(name)
    (stressed, *_rest) = [evidence for evidence in doc.claims[0].evidence if evidence.emphasis]
    plain = doc.model_copy(
        update={
            "claims": [
                doc.claims[0].model_copy(
                    update={
                        "evidence": [
                            evidence.model_copy(update={"emphasis": ""}) if evidence is stressed else evidence
                            for evidence in doc.claims[0].evidence
                        ]
                    }
                ),
                *doc.claims[1:],
            ]
        }
    )
    place = doc.claims[0].evidence.index(stressed)

    def kit(page: DocPage) -> str:
        chart = page.claims[0].evidence[place].chart
        assert chart is not None and isinstance(chart.chart, ChartBlock)
        return json.dumps(chart.chart.kit_chart(), sort_keys=True)

    assert kit(_page(name)) != kit(build(plain, _input(name), strict=True))


# --- the arms key -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", _ALL)
def test_every_arm_is_in_the_arms_key_and_only_the_recommended_are_marked(name: str) -> None:
    """A row per arm of the input, in its order, each named by its arm; the recommended rows say so. What an
    arm ran and who priced it are nowhere above the appendix."""
    doc, page, held = _doc(name), _page(name), _input(name)
    rows = page.arms_key.table.rows
    marked = [index for index, row in enumerate(rows) if (row["role"].flag or "") == "recommended"]

    assert [row["arm"].tag for row in rows] == [arm.tag for arm in fact_arms(held)]
    assert marked == [i for i, arm in enumerate(held.arms) if arm.id in doc.recommends]
    above = doc_page_html(page).split('data-part="appendix"')[0]
    assert "Priced by" not in above and "Configuration" not in above, "page one and the claims hold no settings"


def test_the_four_tradeoff_documents_recommend_nothing_and_mark_no_arm() -> None:
    """A tradeoff's lean stays in its prose: no arm is recommended, so no row is set apart."""
    tradeoffs = [name for name in _ALL if _doc(name).story == "tradeoff"]

    assert len(tradeoffs) == 4
    assert all(row["role"].flag is None for name in tradeoffs for row in _page(name).arms_key.table.rows)


# --- the appendix and Method ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", _ALL)
def test_the_appendix_and_method_are_always_on_the_page_after_every_claim(name: str) -> None:
    """The appendix divider and Method are in the HTML, the Markdown and the page text, after the last claim."""
    page = _page(name)
    written, markdown, text = doc_page_html(page), doc_page_markdown(page), doc_page_text(page)
    last = page.claims[-1].text.split("{")[0][:24]

    assert page.method and page.full_results and page.full_results[0].name == "arms_by_measure"
    assert (
        written.index(f'id="claim-{len(page.claims)}"')
        < written.index('data-part="appendix"')
        < written.index('data-part="method"')
    )
    assert markdown.index(last) < markdown.index(f"## {APPENDIX_TITLE}")
    assert text.index(last) < text.index(f"# {APPENDIX_TITLE}") < text.index(f"- {page.method[0].term}")
    assert f"# {APPENDIX_TITLE}" not in above_appendix_text(page)
    for form, heading in (
        (written, f"<h3>{METHOD_TITLE}</h3>"),
        (markdown, f"### {METHOD_TITLE}\n\n_"),
        (text, f"## {METHOD_TITLE}\n- "),
    ):
        assert form.index(f"{APPENDIX_TITLE}") < form.index(heading)
        if page.omitted:
            assert form.index(OMITTED_TITLE) < form.index(heading)


# --- no internal id above the appendix ----------------------------------------------------------------------------


def _internal_ids(name: str) -> set[str]:
    """The ids a reader is never shown above the appendix: caveat ids, measure keys and claim ids that read as ids,
    and arm ids where the arm's name is not its id."""
    held = _input(name)
    ids = {caveat.id for caveat in every_caveat(held)} | {caveat.id for caveat in _doc(name).confidence.caveats}
    ids |= {key for key in [*held.measures, *held.judged] if re.search(r"[_.:]", key)}
    ids |= {claim.id for claim in _doc(name).claims}
    ids |= {arm.id for arm in fact_arms(held) if arm.id not in arm.name}
    return ids


@pytest.mark.parametrize("name", _VALID)
def test_no_internal_id_is_in_the_text_above_the_appendix(name: str) -> None:
    """Above the appendix the page names caveats by label and measures by reader name; the editor's text alone names a
    claim by its id."""
    above = above_appendix_text(_page(name))

    leaked = sorted(
        found for found in _internal_ids(name) if re.search(rf"(?<![\w:]){re.escape(found)}(?![\w:])", above)
    )

    assert not leaked
    assert all(f"Claim {claim.id} (" in doc_page_text(_page(name)) for claim in _doc(name).claims)


# --- story is read by nothing ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", _VALID)
def test_the_page_is_byte_identical_whatever_the_story_says(name: str) -> None:
    """Every story a document could tell draws the same HTML, Markdown and text."""
    forms = {
        (doc_page_html(page), doc_page_markdown(page), doc_page_text(page))
        for page in (build(_doc(name, story=story), _input(name), strict=True) for story in get_args(Story))
    }

    assert len(forms) == 1


# --- the editor's findings, the made line, and caveats landed beside a claim or a term ------------------------------

#: The made line a caller passes.
_MADE = "Written by the analyst loop on 2026-10-28 from this campaign's frozen snapshot."

#: One finding on the second claim, one on the page as a whole.
_FINDINGS = (
    ReportFinding(claim="c2", severity="must_fix", finding="The second claim reads a drop the interval does not show."),
    ReportFinding(claim="", severity="should_fix", finding="The lede repeats the headline."),
)


def test_the_findings_left_open_and_the_made_line_close_the_appendix_in_every_form() -> None:
    """After Method: each finding by its severity, the claim by its place (linked in HTML) or the page; then the made
    line, last. None of it is above the appendix."""
    name = "prototype3/kairo"
    page = build(_doc(name), _input(name), strict=True, findings=_FINDINGS, made=_MADE)
    written, markdown, text = _html_words(page), doc_page_markdown(page), doc_page_text(page)
    must, should = SEVERITY_WORDS["must_fix"], SEVERITY_WORDS["should_fix"]

    assert '<li><b>Must fix</b> · <a href="#claim-2">Claim 2</a>: The second claim' in written
    assert f"<li><b>{should}</b> · The page: The lede repeats the headline.</li>" in written
    assert f"- **{must}** · Claim 2: The second claim" in markdown
    assert f"- **{should}** · The page: The lede repeats the headline." in markdown
    assert f"- {must} · Claim 2: The second claim" in text and f"- {should} · The page: The lede" in text
    for form, method in (
        (written, f"<h3>{METHOD_TITLE}</h3>"),
        (markdown, f"### {METHOD_TITLE}"),
        (text, f"## {METHOD_TITLE}"),
    ):
        assert form.index(method) < form.index(FINDINGS_TITLE) < form.index(must) < form.index(should)
        assert form.index(should) < form.index(_MADE)
    assert written.index(_MADE) > written.index("The lede repeats") and "</article>" in written[written.index(_MADE) :]
    assert markdown.rstrip().endswith(f"_{_MADE}_") and text.rstrip().endswith(_MADE)
    above = above_appendix_text(page)
    assert not any(said in above for said in (FINDINGS_TITLE, must, should, _MADE))


def _fold(written: str, part: str) -> str:
    """One closed fold of the appendix, whole."""
    start = written.index(f'<details class="record" data-part="{part}">')
    after = written.find('<details class="record" data-part="', start + 1)
    return written[start : after if after > 0 else len(written)]


def test_the_appendix_opens_as_a_list_of_closed_folds_and_a_link_s_target_sits_inside_its_own() -> None:
    """Each part is a closed fold whose summary says what is inside and how much; an id a link lands on is in the fold's
    body, never on the fold, since a browser opens a fold for a target within it and leaves a targeted fold shut."""
    page = build(_doc("prototype3/kairo"), _input("prototype3/kairo"), strict=True, findings=_FINDINGS, made=_MADE)
    written = doc_page_html(page)
    appendix = written[written.index('<div class="part" data-part="appendix"') : written.rindex('data-part="made"')]
    parts = re.findall(
        r'<details class="record" data-part="([^"]+)"><summary><h3>[^<]+</h3> <span class="said">', appendix
    )
    assert parts == [
        "arms",
        *(table.name for table in page.full_results if table.name != "pass_rules"),
        *(["omitted"] if page.omitted else []),
        "method",
        *(["checks"] if page.checks else []),
        "findings",
    ]
    assert "<details open" not in appendix and "<section" not in appendix
    assert not re.search(r'<details class="record[^>]* id=', appendix)
    for check in page.checks:
        assert f'id="{check_anchor(check.name)}"' in _fold(written, "checks")


def test_a_finding_that_quotes_a_rerun_s_price_or_a_missed_gap_by_a_placeholder_key_reads_in_words() -> None:
    name, keys = "prototype3/kairo", "settle.passed.<aspect>.<arm>.<arm>"
    asked = _FINDINGS[1].model_copy(update={"finding": f"State `{keys}.cost_needed_80` by `{keys}.detectable_gap`."})
    written = doc_page_markdown(build(_doc(name), _input(name), strict=True, findings=[asked]))

    assert "what a rerun that settles it four times in five costs" in written
    assert "the smallest gap a run of this size usually finds" in written and "cost_needed" not in written


def test_the_findings_left_open_read_at_the_appendix_s_type_size_and_measure() -> None:
    """Discodon's re-shoot of host pass 5: "Review findings left open" printed its list at the body's size across the
    page's full width, beside Method and Checks at the appendix's. Its list is set as theirs are (the kit's
    ``.method``: the appendix's small type, at the prose column's measure)."""
    name = "prototype3/kairo"
    written = doc_page_html(build(_doc(name), _input(name), strict=True, findings=_FINDINGS, made=_MADE))
    found = _fold(written, "findings")
    assert FINDINGS_TITLE in found and '<div class="record-body" id="findings"><ul class="method">' in found
    assert '<div class="record-body"><dl class="method">' in _fold(written, "method"), "the control"


def test_a_finished_page_with_findings_open_counts_them_at_the_end_of_page_one_in_every_form() -> None:
    """After page one's caveats, before the first claim, and never above the headline: how many findings are open, from
    the page's findings, the HTML line linked to where their list is, which stays last in the appendix."""
    name = "prototype3/kairo"
    page = build(_doc(name), _input(name), strict=True, findings=_FINDINGS, made=_MADE)
    line = "2 review findings open, listed at the end."
    written, markdown, text = doc_page_html(page), doc_page_markdown(page), doc_page_text(page)

    link = f'<p class="open" data-part="open"><a href="#findings">{line}</a></p>'
    assert link in written and "callout" not in written[written.index("<body>") : written.index("<h1")]
    assert '<div class="record-body" id="findings">' in _fold(written, "findings")
    written = written[written.index("<body>") :]
    assert written.index("<h1") < written.index('data-part="decision"') < written.index(link)
    assert written.index(link) < written.index('data-part="claim"')
    first = page.claims[0].text
    for form in (markdown, text):
        assert form.index(page.decision[-1].title) < form.index(line) < form.index(first)
    assert f"\n_{line}_\n" in markdown
    for form in (written, markdown, text):
        assert form.count(line) == 1 and form.index(line) < form.index(FINDINGS_TITLE)
    one = build(_doc(name), _input(name), strict=True, findings=_FINDINGS[1:])
    assert "1 review finding open, listed at the end." in doc_page_markdown(one)


@pytest.mark.parametrize(
    ("findings", "draft"), [((), False), (_FINDINGS, True)], ids=["no finding open", "a draft, which says so itself"]
)
def test_the_open_findings_line_is_absent_with_none_open_and_on_a_draft(
    findings: tuple[ReportFinding, ...], draft: bool
) -> None:
    name = "prototype3/kairo"
    page = build(_doc(name), _input(name), strict=True, findings=findings, draft=draft)
    written = doc_page_html(page)

    assert 'data-part="open"' not in written and 'href="#findings"' not in written
    for form in (written, doc_page_markdown(page), doc_page_text(page)):
        assert "open, listed at the end" not in form


def _landed(doc: ReportDoc) -> ReportDoc:
    """Kairo's document with a code caveat landed on its second claim and an analyst caveat on its first Method term."""
    data = doc.model_dump(mode="json", by_alias=True)
    data["confidence"]["caveats"].append(
        {"id": "analyst:case-mix", "label": "Case mix differs from traffic", "material_if": "Only if traffic differs."}
    )
    data["claims"][1]["caveats"] = ["confound:model"]
    data["method"][0]["caveats"] = ["analyst:case-mix"]
    return ReportDoc.model_validate(data)


def test_a_caveat_landed_on_a_claim_or_a_method_term_is_printed_beside_it_by_its_label() -> None:
    """Code's label for a code caveat, the analyst's for its own, beside the claim and the term in every form."""
    name = "prototype3/kairo"
    page = build(_landed(_doc(name)), _input(name), strict=True)
    alone = TANGLED_NOWHERE.format(settings="Model")
    on_claim = CAVEATS_TEMPLATE.format(labels=alone)
    on_term = CAVEATS_TEMPLATE.format(labels="Case mix differs from traffic")
    written, markdown, text = html.unescape(doc_page_html(page)), doc_page_markdown(page), doc_page_text(page)

    assert page.claims[1].caveats == [alone]
    assert page.method[0].caveats == ["Case mix differs from traffic"]
    claim = written[written.index('id="claim-2"') : written.index('id="claim-3"')]
    assert on_claim in claim and on_claim not in written.replace(claim, "")
    assert on_term in written[written.index(f"<h3>{METHOD_TITLE}</h3>") :]
    for form in (markdown, text):
        assert form.index(page.claims[1].text[:30]) < form.index(on_claim) < form.index(page.claims[2].text[:30])
        assert form.index(f"{METHOD_TITLE}") < form.index(on_term)
    assert on_claim in above_appendix_text(page) and on_term not in above_appendix_text(page)
    assert "confound:model" not in above_appendix_text(page)


def test_two_runs_that_lost_measurements_are_one_label_counting_them_in_every_form() -> None:
    """Kairo's character claim lands two short runs of one arm: the line beside it counts them and names the arm once,
    in HTML, Markdown and text alike, and names no arm where their records name none. A claim landing one says one."""
    name = "prototype4/kairo"
    doc, held = _doc(name), _input(name)
    runs = doc.claims[1].caveats
    said = "Two runs on qwen3.8-flash lost part of their measurements"
    page = build(doc, held, strict=True)

    assert len(runs) == 2 and all(run.startswith("short_run:") for run in runs)
    assert page.claims[1].caveats == [said]
    _printed_once(page, CAVEATS_TEMPLATE.format(labels=said), "lost part of their measurements")
    one = doc.model_copy(update={"claims": [doc.claims[0], doc.claims[1].model_copy(update={"caveats": runs[:1]})]})
    (alone,) = build(one, held, strict=True).claims[1].caveats
    assert alone == "A run on qwen3.8-flash lost part of its measurements"
    unnamed = [run.model_copy(update={"arm": None}) for run in held.caveats.short_runs]
    armless = held.model_copy(update={"caveats": held.caveats.model_copy(update={"short_runs": unnamed})})
    assert build(doc, armless, strict=True).claims[1].caveats == ["Two runs lost part of their measurements"]


#: Why a measure in a host's judge-graded family is dropped, as its unreported observation names it: a reason holding a
#: colon, the form ``analysis/bundle/measures.py`` writes.
_JUDGED_DROP = "(a judge-graded host measure: only an engine claim criterion or rubric dim ranks; dropped, not pooled)"


def test_an_unreported_observation_is_labelled_whole_its_name_in_words_and_its_reason_as_written() -> None:
    """Discodon's grounding mini page labelled a judge-graded host measure's drop "Recorded but not reported: only an
    engine claim criterion or rubric dim ranks; dropped, not pooled)": the text after the reason's colon, the measure's
    name lost, and sixteen such drops read as one. Each is labelled by its observation whole: the name in words, the
    reason in parentheses as written; two measures dropped for one reason keep two labels. A bare name reads as before."""
    name = "prototype4/kairo"
    held = _input(name)
    dropped = [f"grounded_share {_JUDGED_DROP}", f"cited_share {_JUDGED_DROP}"]
    unreported = [*held.caveats.unreported, *dropped]
    reading = held.model_copy(update={"caveats": held.caveats.model_copy(update={"unreported": unreported})})
    doc = _doc(name)
    last = doc.method[-1]
    landed = last.model_copy(update={"caveats": [*last.caveats, *(f"unreported:{each}" for each in dropped)]})
    page = build(doc.model_copy(update={"method": [*doc.method[:-1], landed]}), reading, strict=True)

    # Code's own terms follow the document's.
    labels = page.method[len(doc.method) - 1].caveats
    grounded = f"Recorded but not reported: grounded share {_JUDGED_DROP}"
    cited = f"Recorded but not reported: cited share {_JUDGED_DROP}"
    assert grounded in labels and cited in labels
    assert "Recorded but not reported: input tokens" in labels
    assert not any(label.startswith("Recorded but not reported: only") for label in labels)
    # The HTML sets a hyphenated token in the reason as an id (``<span class="id">``); its words are the same.
    written = html.unescape(re.sub(r"<[^>]+>", "", doc_page_html(page)))
    for form in (doc_page_markdown(page), doc_page_text(page), written):
        assert grounded in form and cited in form


def test_a_method_term_that_prints_a_caveat_s_own_words_does_not_label_it_again() -> None:
    """Discodon's re-shoot of host pass 5: Method's Latency term printed the latency caveat's own words
    (``{caveats.latency}``), then "Caveats: Latency is not compared." under them, the paragraph said twice. Code's
    line names no caveat whose words the term's text prints; a term whose own prose explains it still names it, in
    every form, and a caveat code does not assign is still refused by its path."""
    name = "prototype3/kairo"
    data = _doc(name).model_dump(mode="json", by_alias=True)
    data["method"][0].update({"text": "{caveats.latency}", "caveats": ["latency"]})
    data["method"][1]["caveats"] = ["latency"]
    page = build(ReportDoc.model_validate(data), _input(name), strict=True)
    label = CAVEATS_TEMPLATE.format(labels="Latency is not compared")
    assert page.method[0].text == _input(name).caveats.latency, "the control: the term prints the caveat's words"
    assert (page.method[0].caveats, page.method[1].caveats) == ([], ["Latency is not compared"])
    written, markdown, text = html.unescape(doc_page_html(page)), doc_page_markdown(page), doc_page_text(page)
    for form in (written, markdown, text):
        method = form[form.index(METHOD_TITLE) :]
        assert method.count(label) == 1, form
        assert method.index(page.method[1].text[:30]) < method.index(label), "beside the term whose prose explains it"
    data["method"][0]["caveats"] = ["made-up"]
    with pytest.raises(UnresolvableReference, match=re.escape("method[0].caveats[0]")):
        build(ReportDoc.model_validate(data), _input(name), strict=True)


#: A hyphenated word the page holds whole (a model's name, an arm's id), its text the group.
_HELD_WORD = re.compile(r'<span class="id(?: long)?">([^<]*)</span>')


def _html_words(page: DocPage) -> str:
    """The page's HTML as its lines read: unescaped, each word held whole (``span.id``) read as the word it holds."""
    return html.unescape(_HELD_WORD.sub(r"\1", doc_page_html(page)))


def _printed_once(page: DocPage, line: str, label: str) -> None:
    """The line is printed once in every form, and the label is never printed twice in a row."""
    for form in (_html_words(page), doc_page_markdown(page), doc_page_text(page)):
        assert form.count(line) == 1
        assert f"{label}; {label}" not in form


# --- a late criterion's label names what it applies to --------------------------------------------------------------


def _two_late_floors(name: str) -> tuple[ReportDoc, ReportInput]:
    """Kairo's input with a second aspect whose floor was set late too, as its first one's, and its document landing
    that floor beside the first: two late floors, one per aspect."""
    held = _input(name)
    first = next(late for late in held.caveats.late_criteria if late.criterion == "floor")
    aspect = held.aspects[0]
    key = f"arrival/{first.name.rsplit('/', 2)[1]}/*" if first.name else "arrival/rate_drop/*"
    second = held.model_copy(
        update={
            "aspects": [*held.aspects, aspect.model_copy(update={"id": "arrival", "name": "arrival", "asked": False})],
            "floors": [
                *held.floors,
                *(
                    r.model_copy(update={"floor": key, "aspect": "arrival"})
                    for r in held.floors
                    if r.floor == first.name
                ),
            ],
            "caveats": held.caveats.model_copy(
                update={"late_criteria": [*held.caveats.late_criteria, first.model_copy(update={"name": key})]}
            ),
        }
    )
    data = converted_doc(name)
    at = next(i for i, c in enumerate(data["confidence"]["caveats"]) if c["id"] == f"late:floor:{first.name}")
    data["confidence"]["caveats"].insert(at + 1, {**data["confidence"]["caveats"][at], "id": f"late:floor:{key}"})
    return ReportDoc.model_validate(data), second


def test_two_aspects_late_floors_are_one_checked_line_naming_each_aspect_once() -> None:
    """Two aspects whose floors were both set late, each proved immaterial, read in the one line the late criteria
    share, each named by its aspect; the open late criteria are a line of their own."""
    name = "prototype3/kairo"
    doc, held = _two_late_floors(name)
    page = build(doc, held, strict=True)
    lates = {line.label: line.checked for line in page.confidence.rest if "after the results were in" in line.label}
    lead = "character adherence (v2)"
    said = (
        f"Three choices were made after the results were in: how much worse is still acceptable ({lead}), how low a "
        f"result may go ({lead}) and how low a result may go (arrival)"
    )
    opened = (
        f"Two choices were made after the results were in: which aspects to test ({lead}) and what to compare against "
        f"({lead})"
    )
    assert lates == {opened: False, said: True}
    assert doc_page_markdown(page).count(f"**{said}.**") == 1


def test_a_single_aspects_one_late_floor_keeps_its_bare_label() -> None:
    """One aspect and one late floor: nothing to tell apart, so the line names the floor alone."""
    page = _page("prototype3/kairo")
    said = "Two choices were made after the results were in: how much worse is still acceptable and how low a result may go"
    assert said in [line.label for line in page.confidence.rest]


#: A goal check whose text holds a slash, as a floor's reading names it: its key is ``arrival/rate_drop/<check>``.
_SLASHED_CHECK = "ratio/total >= 0.5"


def _late_floor_on_a_slashed_check(name: str) -> tuple[ReportDoc, ReportInput]:
    """Kairo's input with a second aspect, ``arrival``, whose floor on a goal check holding a slash was set late too,
    the late criterion carrying the floor's aspect and reading beside its key."""
    held = _input(name)
    first = next(late for late in held.caveats.late_criteria if late.criterion == "floor")
    aspect = held.aspects[0]
    key = f"arrival/rate_drop/{_SLASHED_CHECK}"
    late = first.model_copy(update={"name": key, "aspect": "arrival", "reading": _SLASHED_CHECK})
    second = held.model_copy(
        update={
            "aspects": [*held.aspects, aspect.model_copy(update={"id": "arrival", "name": "arrival", "asked": False})],
            "floors": [
                *held.floors,
                *(
                    r.model_copy(update={"floor": key, "aspect": "arrival"})
                    for r in held.floors
                    if r.floor == first.name
                ),
            ],
            "caveats": held.caveats.model_copy(update={"late_criteria": [*held.caveats.late_criteria, late]}),
        }
    )
    data = converted_doc(name)
    at = next(i for i, c in enumerate(data["confidence"]["caveats"]) if c["id"] == f"late:floor:{first.name}")
    data["confidence"]["caveats"].insert(at + 1, {**data["confidence"]["caveats"][at], "id": f"late:floor:{key}"})
    return ReportDoc.model_validate(data), second


def test_a_late_floor_on_a_check_holding_a_slash_names_its_own_aspect_and_check() -> None:
    """The floor's aspect and reading are read off the criterion, never split out of its key, whose check holds a
    slash: the line names ``arrival`` and the whole check."""
    doc, held = _late_floor_on_a_slashed_check("prototype3/kairo")
    late = next(late for late in held.caveats.late_criteria if late.reading == _SLASHED_CHECK)
    assert late_subject(held, late) == ("arrival", _SLASHED_CHECK)

    page = build(doc, held, strict=True)
    (label,) = [line.label for line in page.confidence.rest if "arrival" in line.label]
    assert "arrival/" not in label and "total >= 0.5" in label and "ratio" in label
