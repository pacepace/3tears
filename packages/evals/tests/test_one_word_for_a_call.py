"""One word for a gap that is called, and one name for how big it could be (owner ruling, 2026-12-25).

Contracts held here, over a campaign's code-only page and the written page; ``test_quick_yes_no_reads.py`` holds a quick
comparison's print and page to the same words:

- **the word follows the call**: "shown" where the campaign's test calls a gap, which on one it is decided on is a luck of 5%
  or less, and never where a figure only prints as 5%; "likely …, not shown" to 10%; no clear difference above that;
- **a lead has a number and no word**, however rare its gap;
- **one sentence explains it**, once on a page;
- **the first sentence has one shape**, whether the gap it says is called or not;
- **a range of changes has one head**, with how many comparisons it is adjusted for and no level, which the method states
  once.
"""

from __future__ import annotations

import html
import json
import math
import re
from collections.abc import Callable, Iterator
from typing import Any, Literal

import pytest

from packages.evals.tests.campaign_moment_support import (
    BEFORE,
    CONTROL,
    Launch,
    Moment,
    called_columns,
    campaign_at,
    raised,
)
from packages.evals.tests.report_doc_support import converted_doc, snapshot_of, strict_only
from threetears.evals.analysis.analyst.cited import contrast_key
from threetears.evals.analysis.report.blocks import ChartBlock, TableBlock
from threetears.evals.analysis.report.charts import drawn_head
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.facts import editor_facts
from threetears.evals.analysis.report.doc_page.html import doc_page_html
from threetears.evals.analysis.report.doc_page.markdown import doc_page_markdown
from threetears.evals.analysis.report.doc_page.model import DocPage
from threetears.evals.analysis.report.doc_page.words import RANGES_TERM
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import ChangeLuck, contrast_luck
from threetears.evals.analysis.report.keys.resolve import format_figure, resolve
from threetears.evals.analysis.report.luck_words import strict_range_head
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.analysis.report_input import Contrast, ReportInput
from threetears.evals.kernel.report_doc import ReportDoc

_KAIRO = "prototype3/kairo"
_ARM, _COST = "1017", "production_replicating_cost"

#: The words a gap's strength was said in before, and "likely" on its own: it stands only beside "not shown", in the name of
#: a range, and in the one sentence that explains it.
_RETIRED = re.compile(
    r"\bclearly\b|\bis clear\b|\(clear\)|\bpartly\b|\blikely\b(?! ranges?\b)(?! [\w ]+, not shown)(?!, not shown)"
    r"(?! up to 10%)(?! up to a luck of 10%)(?! better or worse, but not shown)"
)
_EXPLAINS = re.compile(r"\ba gap is shown\.")
#: A level in the head of a change's range.
_LEVEL = re.compile(r"\d%")
_RANGE_HEADS = re.compile(
    r"(?:Likely range|Range the margin is read on|Interval it is called on)"
    r"(?: \((?:adjusted for \d+ comparisons|unpaired)\))?"
)


def _changed(change: Callable[[dict[str, Any]], None], measure: str = "passed") -> tuple[ReportInput, Contrast]:
    """Kairo's stored input with ``change`` made to its first comparison of 1017's on ``measure``, and that comparison."""
    held = ReportInput.model_validate(snapshot_of(_KAIRO).report_input).model_dump(mode="json", by_alias=True)
    found = next(one for one in held["contrasts"] if (one["arm"], one["measure"]) == (_ARM, measure))
    for name in ("within_margin", "unknown_passes"):
        found.pop(name, None)
    change(found)
    report_input = ReportInput.model_validate(held)
    return report_input, next(
        one
        for one in report_input.contrasts
        if (one.arm, one.measure) == (_ARM, measure) and one.aspect == found["aspect"]
    )


def _read(change: Callable[[dict[str, Any]], None], measure: str = "passed") -> ChangeLuck:
    read = contrast_luck(*_changed(change, measure))
    assert read is not None
    return read


def _tag(change: Callable[[dict[str, Any]], None]) -> str:
    """What a finding prints in parentheses for the comparison's luck."""
    report_input, contrast = _changed(change)
    key = f"{contrast_key(report_input, contrast)}.luck"
    return format_figure(resolve(key, report_input), ("tag",), forms=PageForms.of(report_input))


# --- the word follows the call -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("luck", "word", "tag"),
    [
        (0.0000001, "shown worse", "shown"),
        (0.02, "shown worse", "shown"),
        (0.05, "shown worse", "shown"),
        (math.nextafter(0.05, 1), "likely worse, not shown", "likely, not shown"),
        (0.10, "likely worse, not shown", "likely, not shown"),
        (math.nextafter(0.10, 1), "no clear difference", "could be chance"),
    ],
)
def test_the_word_turns_where_the_campaign_calls_a_gap(luck: float, word: str, tag: str) -> None:
    def planted(held: dict[str, Any]) -> None:
        held.update(
            luck=luck, luck_over=16, lead=False, delta=-0.1, verdict="regressed" if luck <= 0.05 else "not_separated"
        )

    read = _read(planted)
    assert (read.said, read.shown, _tag(planted)) == (word, word.startswith("shown"), tag)
    assert read.figure.startswith("5%") == (luck == 0.05), "a figure past the line never prints as 5%"


@pytest.mark.parametrize(
    ("luck", "verdict", "word"),
    [
        (0.049, "not_separated", "likely worse, not shown"),
        (0.05, "not_separated", "likely worse, not shown"),
        (0.001, "not_separated", "likely worse, not shown"),
        (0.07, "regressed", "shown worse"),
        (0.3, "regressed", "shown worse"),
        (0.3, "not_separated", "no clear difference"),
    ],
)
def test_where_the_figure_does_not_decide_the_word_is_the_verdicts(luck: float, verdict: str, word: str) -> None:
    """An input stored before a campaign's comparisons were called together, and a quick score's figure of one read: another
    test calls the gap, so a row that prints 5% and was not called is not shown, and one it called is."""

    def planted(held: dict[str, Any]) -> None:
        held.update(luck=luck, delta=-0.1, verdict=verdict, lead=False, luck_at_most=False)
        held.pop("luck_over", None)

    read = _read(planted)
    assert (read.said, read.shown) == (word, word == "shown worse")
    assert (read.figure == "5% of the time") == (0.045 <= luck <= 0.05)


@pytest.mark.parametrize("luck", [0.0000001, 0.03, 0.07, 0.6])
@pytest.mark.parametrize("measure", ["passed", _COST])
def test_a_lead_has_a_number_and_no_word(luck: float, measure: str) -> None:
    def planted(held: dict[str, Any]) -> None:
        held.update(luck=luck, lead=True, verdict="not_separated")
        held.pop("luck_over", None)

    read = _read(planted, measure)
    assert not read.shown and not read.coloured
    assert not re.search(r"shown|clear|likely", read.said), read.said
    assert read.said.endswith("a lead") and (measure == "passed" or read.said.startswith("costs ")), read.said
    assert measure != "passed" or _tag(planted) == "a lead"


@pytest.mark.parametrize(
    ("luck", "ends"),
    [(0.001, " (shown)"), (0.05, " (shown)"), (0.07, " (likely, not shown)"), (0.3, "no clear difference")],
)
def test_a_cost_says_its_size_and_the_same_word(luck: float, ends: str) -> None:
    def planted(held: dict[str, Any]) -> None:
        held.update(luck=luck, luck_over=16, lead=False, verdict="regressed" if luck <= 0.05 else "not_separated")

    read = _read(planted, _COST)
    assert read.said.endswith(ends) and (read.said.startswith("costs ") or ends == "no clear difference"), read.said
    assert not _RETIRED.search(read.said)


def test_a_cost_shown_and_accepted_is_said_with_one_bracket_at_most() -> None:
    """A sentence that puts the tag in one bracket and the luck in another reads as two asides."""

    def planted(held: dict[str, Any]) -> None:
        held.update(luck=0.02, luck_over=16, lead=False, verdict="regressed", within_margin=True)

    read = _read(planted, _COST)
    said = read.clause("1017", "September")
    assert re.fullmatch(
        r"1017 costs \d+% more than September: shown, and within the margin "
        r"\(luck alone would do this 2% of the time\)",
        said,
    ), said
    assert read.beside(read.said).count("(") == 1


# --- a campaign's own page -----------------------------------------------------------------------------------------


def _pair(aspect: str, passes: list[int], *, base: int = 8, at: float = 0.0) -> list[Launch]:
    return [Launch(CONTROL, raised(0, base=base), aspect, at), Launch("v2", passes, aspect, at)]


def _dropped(worse: int, *, base: int = 14) -> list[int]:
    return [int(index < base - worse) for index in range(20)]


_THREE = {"billing": BEFORE, "tone": BEFORE, "refunds": BEFORE}

#: One called better and one leaning so; one called worse; one called worse and shown within its margin; a cost that is a
#: lead; and a single comparison.
_CAMPAIGNS: dict[str, Callable[[], Moment]] = {
    "better": lambda: campaign_at(
        [*_pair("billing", raised(9)), *_pair("tone", raised(6))], aspects=_THREE, planned=1, two_checks=True
    ),
    "worse": lambda: campaign_at(
        [*_pair("billing", _dropped(11), base=14), *_pair("tone", _dropped(6), base=14)], aspects=_THREE, planned=1
    ),
    "accepted": lambda: campaign_at(
        [*_pair("billing", _dropped(7, base=20), base=20), *_pair("tone", raised(1))],
        aspects=_THREE,
        planned=1,
        margin=60,
    ),
    "billed": lambda: campaign_at(_pair("billing", raised(9)), billed=True, planned=1),
    "again": lambda: campaign_at([*_pair("billing", raised(9)), *_pair("billing", raised(9), at=300.0)]),
}


def _pages(moment: Moment) -> Iterator[str]:
    """The campaign's page, and each aspect's."""
    yield campaign_report_markdown(moment.report)
    for one in moment.report.aspects:
        yield report_markdown(one.report)


def _tables(moment: Moment) -> Iterator[TableBlock]:
    for block in [*moment.report.blocks, *(one for each in moment.report.aspects for one in each.report.blocks)]:
        if isinstance(block, TableBlock):
            yield block


@pytest.mark.parametrize("name", _CAMPAIGNS)
def test_a_campaigns_pages_say_one_word_for_a_call_and_explain_it_once(name: str) -> None:
    moment = _CAMPAIGNS[name]()
    for page in _pages(moment):
        assert not (found := _RETIRED.findall(page)), found
        assert len(_EXPLAINS.findall(page)) <= 1
    first, *_ = _pages(moment)
    said = next(line for line in first.splitlines() if _EXPLAINS.search(line))
    assert (
        "At 5% or less, a gap is shown. Over 5% and up to 10% it is likely better or worse, but not shown. Over 10% it could be "
        "chance."
    ) in said
    assert "at most 1 campaign in 20 would show any" in first, "the promise stays"


@pytest.mark.parametrize(
    ("name", "called"),
    [
        ("better", ("shown better", "No call")),
        ("worse", ("shown worse", "No call")),
        ("accepted", ("shown worse, within the margin", "no worse than the margin")),
    ],
)
def test_both_columns_of_what_is_called_say_one_word_for_one_gap(name: str, called: tuple[str, str]) -> None:
    """A gap in the pass rate stands under "Called" on the campaign's page, arm by arm, and again in the fold of calls
    on its aspect's page: the first said "shown better" where the second said "Better", and of a drop shown inside its
    margin one said it is worse where the other said it is no worse. ``test_quick_yes_no_reads.py`` holds a quick page's two
    to the same."""
    by_aspect, in_folds = called_columns(_CAMPAIGNS[name]().report)
    assert (by_aspect["billing"], by_aspect["tone"]) == called
    assert {on: said.lower() for on, said in in_folds.items()} == {on: said.lower() for on, said in by_aspect.items()}


@pytest.mark.parametrize("name", _CAMPAIGNS)
def test_a_range_of_changes_has_one_head_and_no_level(name: str) -> None:
    """Every table's column of ranges is headed by what it is and how many it was adjusted for; the method says the level."""
    moment = _CAMPAIGNS[name]()
    heads = {
        column.header
        for table in _tables(moment)
        for column in table.columns
        if re.search(r"interval|likely range", column.header, re.IGNORECASE)
    }
    assert heads and all(_RANGE_HEADS.fullmatch(head) for head in heads), heads
    adjusted = {head for head in heads if "adjusted" in head}
    size = moment.readings.family_size
    assert adjusted == ({f"Likely range (adjusted for {size} comparisons)"} if size > 1 else set())
    page = campaign_report_markdown(moment.report)
    assert len(re.findall(r"each likely range is read at|The likely range is read at", page)) <= 1


@pytest.mark.parametrize(
    ("name", "opens"),
    [
        (
            "better",
            r"Pass rate on billing: v2 is 45 points higher than production, shown better: luck alone would do this [\d.]+% of "
            r"the time, on at least one of 3 comparisons\.",
        ),
        (
            "better",
            r"Pass rate on tone: v2 is 30 points higher than production, likely better, not shown: luck alone would",
        ),
        ("worse", r"Pass rate on billing: v2 is 55 points lower than production, shown worse: luck alone would"),
        ("billed", r"Pass rate: v2 is 45 points higher than production, shown better: luck alone would do this"),
    ],
)
def test_the_first_sentence_has_one_shape_whether_it_calls_the_gap_or_not(name: str, opens: str) -> None:
    page = campaign_report_markdown(_CAMPAIGNS[name]().report)
    lead = next(line for line in page.splitlines() if line.startswith("**"))
    assert re.search(opens, lead.replace("**", "")), lead


# --- the written page ----------------------------------------------------------------------------------------------


def _written(name: str = _KAIRO, *, arms: tuple[str, ...] = (_ARM,)) -> tuple[ReportDoc, ReportInput, DocPage]:
    held = ReportInput.model_validate(snapshot_of(name).report_input)
    doc = ReportDoc.model_validate(
        converted_doc(name) | {"compare": {"arms": list(arms), "measures": ["passed", _COST]}}
    )
    return doc, held, build(doc, held, strict=False)


def test_a_written_page_explains_the_word_once_and_states_a_level_in_its_method_alone() -> None:
    """Kairo's campaign is decided on 16 comparisons, whose ranges are each read at 99.69%, which its writer said as well: a
    stored sentence of the writer's is printed as it was written, so theirs are taken out here."""
    _, held, _ = _written()
    kept = json.dumps(converted_doc(_KAIRO)).replace("{family.level}", "its level").replace("is clear", "is far")
    page = build(ReportDoc.model_validate_json(kept), held, strict=False)
    for said in (doc_page_markdown(page), html.unescape(re.sub(r"<[^>]+>", " ", doc_page_html(page, static=True)))):
        assert len(_EXPLAINS.findall(said)) == 1
        assert "is clear" not in said and "(clear)" not in said
        assert said.count("99.69%") == 1, "each level is said once"
        assert re.search(r"each likely range[^.]* is read at 99\.69%", said)


def _charts(name: str, *, strict: bool = False) -> tuple[DocPage, list[tuple[Any, list[str]]]]:
    """A stored report's page and each chart on it that draws intervals, with the heads of its table; ``strict`` as an input
    stored before it held a likely range draws them."""
    _, held, _ = _written(name)
    page = build(ReportDoc.model_validate(converted_doc(name)), strict_only(held) if strict else held, strict=False)
    drawn = [one.chart.chart for claim in page.claims for one in claim.evidence if one.chart is not None]
    return page, [
        (chart.data, list(chart.values_table()[0]))
        for chart in drawn
        if isinstance(chart, ChartBlock) and getattr(chart.data, "level", None)
    ]


@pytest.mark.parametrize("strict", [False, True], ids=["", "before it held a likely range"])
@pytest.mark.parametrize("name", [_KAIRO, "prototype2/s1", "prototype2/s2"])
def test_no_chart_of_changes_heads_its_ranges_with_a_level(name: str, strict: bool) -> None:
    """Every chart of changes, in its picture and its table: the range each could be, the one its margin is read on and one
    of two arms never paired. The method says the level each is drawn at, once. A chart of what each version did by itself,
    its pass rate or its cost, keeps its own."""
    page, charts = _charts(name, strict=strict)
    method = " ".join(term.text for term in page.method if term.term == RANGES_TERM)
    changes = [(data, table) for data, table in charts if data.fmt.startswith("+")]
    assert bool(changes) == (name != "prototype2/s2") and len(charts) > len(changes)
    for data, table in changes:
        head = drawn_head(data).rpartition(" · ")[2]
        assert _RANGE_HEADS.fullmatch(head) and not _LEVEL.search(head), head
        assert head in table and not any(_LEVEL.search(one) for one in table), table
        assert (data.reference is not None and data.reference.kind == "margin") == head.startswith("Range the margin")
        assert data.level.partition(" ")[0] in method, (data.level, method)
    for data, table in charts:
        if (data, table) not in changes:
            assert drawn_head(data).endswith("95% intervals") and "95% interval" in table
    stated = re.findall(r"[^.]*(?:\.\d[^.]*)*\.", method)
    assert len(set(stated)) == len(stated), stated


@pytest.mark.parametrize(
    ("line", "called", "adjusted", "mark", "head"),
    [
        ("margin", True, 18, None, "Range the margin is read on (adjusted for 18 comparisons)"),
        ("floor", False, 1, None, "Range the floor is read on"),
        (None, True, 16, None, "Interval it is called on (adjusted for 16 comparisons)"),
        (None, False, None, "unpaired", "Likely range (unpaired)"),
        (None, False, None, "uncorrected", "Likely range (uncorrected)"),
        (None, False, None, None, "Likely range"),
    ],
)
def test_a_range_no_luck_is_read_by_is_headed_by_what_is_read_on_it(
    line: Literal["margin", "floor"] | None,
    called: bool,
    adjusted: int | None,
    mark: Literal["unpaired", "uncorrected"] | None,
    head: str,
) -> None:
    assert strict_range_head(line, called=called, adjusted=adjusted, mark=mark) == head


def test_a_margin_s_range_says_beside_the_chart_that_it_is_another_than_the_likely_range() -> None:
    """Under the page's first chart with a margin, where a line can reach zero beside a gap that is shown: it is no wider
    and no narrower than the likely range as a rule, so it is only said to differ."""
    page, _ = _charts("prototype2/s1")
    (said,) = [
        note
        for claim in page.claims
        for one in claim.evidence
        if one.chart is not None
        for note in one.chart.notes
        if "a test of its own" in note
    ]
    assert said == (
        "These lines differ from the likely range, because the margin is read by a test of its own. One can reach zero "
        "beside a gap that is shown."
    )


def test_the_editor_is_told_a_lead_has_to_be_said_as_one_and_a_shown_gap_may_be_stated_flat() -> None:
    """The fact that lists the figures a sentence cites with no luck beside them leaves out a gap the campaign shows, and no
    other."""

    def facts(luck: float, **fields: Any) -> str:
        def planted(held: dict[str, Any]) -> None:
            held.update(luck=luck, delta=-0.1, **fields)

        report_input, contrast = _changed(planted)
        stem = contrast_key(report_input, contrast)
        doc = converted_doc(_KAIRO) | {
            "compare": {"arms": [_ARM], "measures": ["passed", _COST]},
            "headline": f"1017 fell {{{stem}.delta}} points.",
        }
        doc["claims"][0]["text"] = f"1017 fell {{{stem}.delta}} points."
        told = editor_facts(ReportDoc.model_validate(doc), report_input)
        return " ".join(one.fact for one in told if one.kind == "untagged_difference")

    cites = "claims[0].text ("
    assert cites not in facts(0.03, luck_over=16, lead=False, verdict="regressed")
    assert cites in facts(0.07, luck_over=16, lead=False, verdict="not_separated")
    assert cites in facts(0.0001, luck_over=None, lead=True, verdict="not_separated")
    assert not re.search(
        r"\bis clear\b|\bclearly\b|not clear\b", facts(0.07, luck_over=16, lead=False, verdict="not_separated")
    )
