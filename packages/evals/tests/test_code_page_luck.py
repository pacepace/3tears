"""Code's own page of a campaign, with no written report, says how likely luck is, as the written page does.

Contracts held here, on one stored bundle read both ways:

- each comparison's luck, its words and its likely range read off the bundle are the ones the analyst's report input
  gives, so the written page and the code page never answer one gap two ways;
- no line, cell or fold of the page prints a retired wording, whether the comparison holds a luck figure or not;
- the line that explains luck stands once, on the campaign's first screen, and in no fold;
- a contrasts table says the luck and what it comes to, and the stricter test's interval, p and call sit together in its
  statistics, never beside the luck;
- a row draws its likely range, and one whose margin is drawn the stricter interval that margin is read on;
- a comparison with no value case by case says its luck was not measured, and keeps the engine's range;
- a page's opening line never says no reading differs over a cost luck is unlikely to give;
- the engine's typed verdicts are what the bundle decided, whatever the words say.
"""

from __future__ import annotations

import html
import re

import pytest

from packages.evals.tests.retired_wording_support import RETIRED_UNDECIDED
from packages.evals.tests.campaign_page_support import kairo_page, page_of
from packages.evals.tests.fixtures.report_inputs.dataset import kairo_bundle
from packages.evals.tests.run_facts_support import aspect_bundle, result_of, run_of
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.report.aspect.contrasts import aspect_verdict
from threetears.evals.analysis.report.blocks import TableBlock
from threetears.evals.analysis.report.build import build_code_only_report
from threetears.evals.analysis.report.keys.luck import comparison_change, contrast_luck
from threetears.evals.analysis.report.luck_words import (
    how_to_read_luck,
    shown_means,
    LUCK_HEADER,
    LUCK_UNKNOWN,
    luck_clause,
)
from threetears.evals.analysis.report.model import Report
from threetears.evals.analysis.report.verdict import interval_words
from threetears.evals.analysis.report.serialize_html import campaign_report_html
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.kernel.metrics import MeritAxis
from threetears.evals.schema.models import RoleUsage

#: What a question that asks about cost beside quality names.
_COST_TOO: tuple[MeritAxis, ...] = ("quality", "cost")


def _table(report: Report, name: str) -> TableBlock:
    (found,) = [block for block in report.blocks if isinstance(block, TableBlock) and block.name == name]
    return found


def _unpaired(bundle: AnalysisContextBundle) -> AnalysisContextBundle:
    """A quick comparison's bundle with no comparison holding a value case by case, so none holds a luck figure: a campaign's
    is the figure that calls it, paired or not (owner ruling, 2026-12-24)."""
    comparisons = bundle.multiple_comparisons
    families = [
        family.model_copy(
            update={
                "decided_by": None,
                "comparisons": [
                    one.model_copy(update={"test": "welch", "case_values": None, "paired_values": None})
                    for one in family.comparisons
                ],
            }
        )
        for family in comparisons.families
    ]
    held = comparisons.model_copy(update={"families": families, "exploratory": None})
    return bundle.model_copy(update={"multiple_comparisons": held, "floor_contrasts": []})


def test_a_comparison_reads_the_luck_the_written_page_reads() -> None:
    bundle = kairo_bundle()
    held = analyst_input(bundle)
    read = {(one.aspect, one.arm, one.kind, one.measure): contrast_luck(held, one) for one in held.every_contrast}
    names = {arm.variant_key: arm.id for arm in held.arms}
    lucky = 0
    for aspect in bundle.aspects:
        for family in aspect.multiple_comparisons.stated_families():
            for comparison in family.comparisons:
                ours = comparison_change(aspect, comparison)
                key = (aspect.aspect, names[comparison.contrast.variant_key], comparison.reading, comparison.name)
                assert ours == read[key] or (
                    ours is not None
                    and read[key] is not None
                    and (ours.verdict("v2"), ours.luck, ours.range)
                    == (read[key].verdict("v2"), read[key].luck, read[key].range)  # type: ignore[union-attr]
                ), key
                lucky += ours is not None
    assert lucky, "the bundle holds comparisons paired case by case"


@pytest.mark.parametrize("held", [True, False], ids=["luck-held", "none-held"])
def test_no_part_of_an_aspect_page_prints_a_retired_wording(held: bool) -> None:
    (aspect, *_) = kairo_bundle().aspects
    page = report_markdown(
        build_code_only_report(aspect if held else _unpaired(aspect), assembled_at="2026-10-31T00:00:00+00:00")
    )
    assert RETIRED_UNDECIDED.search(page) is None
    assert (LUCK_HEADER in page) is held


def test_the_line_that_explains_luck_stands_once_on_the_first_screen() -> None:
    page = kairo_page()
    for said in (campaign_report_markdown(page), html.unescape(re.sub(r"<[^>]+>", "", campaign_report_html(page)))):
        # Kairo's aspect and control were set after its first results, so how often luck would show a gap is not known.
        for line in (how_to_read_luck(16), shown_means(None, fewest=299, unknown="chosen")):
            assert said.count(line) == 1
            assert said.index(line) < said.index("Scorecard")
        assert RETIRED_UNDECIDED.search(said) is None


def test_the_campaign_s_calls_sit_together_apart_from_the_luck() -> None:
    (aspect, *_) = kairo_bundle().aspects
    report = build_code_only_report(aspect, assembled_at="2026-10-31T00:00:00+00:00")
    table, statistics = _table(report, "comparisons"), _table(report, "comparison_statistics")
    shown = [column.key for column in table.columns]
    assert {"luck", "verdict", "range"} <= set(shown) and "interval" not in shown
    assert {"interval", "called", "p_adjusted"} <= {column.key for column in statistics.columns}
    assert statistics.details, "folded under the table it is about"
    assert len(table.rows) == len(statistics.rows) > 0


def test_a_row_draws_its_likely_range_and_a_margin_the_stricter_interval() -> None:
    (aspect, *_) = kairo_bundle().aspects
    report = build_code_only_report(aspect, assembled_at="2026-10-31T00:00:00+00:00")
    held = {
        (one.contrast.variant_key, one.name, one.reading): (one, comparison_change(aspect, one))
        for family in aspect.multiple_comparisons.families
        for one in family.comparisons
    }
    ranged = 0
    drawn = [
        cell
        for row in _table(report, "comparisons").rows
        if (cell := row["change"]).low is not None and cell.high is not None
    ]
    for cell in drawn:
        if cell.margin is None:
            # The range a row draws is one of the bundle's likely ranges, never the stricter interval.
            ranged += any(
                luck is not None
                and luck.range is not None
                and any(
                    cell.low == pytest.approx(luck.range[0] * by) for by in (0.001, 1.0, 100.0, 1_000.0, 1_000_000.0)
                )
                for _, luck in held.values()
            )
    assert ranged == sum(cell.margin is None for cell in drawn) > 0


def test_a_comparison_with_no_figure_says_so_and_keeps_the_engine_s_range() -> None:
    (aspect, *_) = kairo_bundle().aspects
    comparisons = aspect.multiple_comparisons
    (family, *others) = comparisons.families
    (index, bare), *_ = [
        (at, one)
        for at, one in enumerate(family.comparisons)
        if one.verdict == "not_separated" and one.interval is not None and comparison_change(aspect, one) is not None
    ]
    stripped = bare.model_copy(update={"test": "welch", "case_values": None, "paired_values": None})
    held = [stripped if at == index else one for at, one in enumerate(family.comparisons)]
    # A quick comparison's: a campaign's row holds the figure that calls it, paired or not.
    quick = family.model_copy(update={"comparisons": held, "decided_by": None})
    changed = comparisons.model_copy(update={"families": [quick, *others]})
    bundle = aspect.model_copy(update={"multiple_comparisons": changed, "floor_contrasts": []})
    rows = _table(build_code_only_report(bundle, assembled_at="2026-10-31T00:00:00+00:00"), "comparisons").rows
    unread = [row for row in rows if row["luck"].value == LUCK_UNKNOWN]
    undecided = [str(row["verdict"].value) for row in unread if str(row["verdict"].value).startswith("undecided")]
    assert undecided and all(re.match(r"undecided \(\S+ to \S+", said) for said in undecided), undecided
    assert all(
        row["range"].value is None and row["change"].low is None for row in unread if row["change"].margin is None
    )


@pytest.mark.parametrize(
    ("asks", "cases", "dearer", "uneven", "said"),
    [
        (_COST_TOO, 20, 13, 0.0, "No clear difference between fast and base on any reading the question asks."),
        (
            _COST_TOO,
            20,
            13,
            0.001,
            "No clear difference between fast and base on every reading but cost; Production cost: fast costs 44% more "
            "than base (likely, not shown: luck alone would do this 7% of the time).",
        ),
        (_COST_TOO, 5, 4, 0.0, "Only 5 cases, too few to tell fast from base on any reading the question asks."),
        (
            _COST_TOO,
            6,
            6,
            0.003,
            "Only 6 cases, too few to tell fast from base on every reading but cost; Production cost: fast costs 2.9× as "
            "much as base (likely, not shown: luck alone would do this 6% of the time).",
        ),
        ((), 20, 14, 0.0, "No clear difference between fast and base on the pass rate."),
        ((), 5, 5, 0.0, "Only 5 cases, too few to tell fast from base on the pass rate."),
    ],
    ids=[
        "luck would give the cost gap over half the time",
        "luck would give it 7% of the time",
        "too few cases for a gap luck would often give",
        "too few cases but for the cost, which luck would give 6% of the time",
        "a question that asks nothing of cost",
        "too few cases, and nothing asked of cost",
    ],
)
def test_the_opening_line_names_a_cost_gap_luck_is_unlikely_to_give(
    asks: tuple[MeritAxis, ...], cases: int, dearer: int, uneven: float, said: str
) -> None:
    """The arms pass the same ``cases``, and the candidate costs more on ``dearer`` of them, by amounts ``uneven`` apart, and
    less on the rest. Its luck is the figure that calls it, over every comparison the campaign is decided on. A cost
    decides only where the question asks about it (owner ruling, 2026-12-24); elsewhere it is a lead, and the line speaks
    for the pass rate alone."""
    trials = []
    for arm in ("base", "fast"):
        run, results = run_of(arm), []
        for index in range(cases):
            cost = 0.002 if arm == "base" else 0.0029 + uneven * (index % 3) if index < dearer else 0.0011
            usage = [RoleUsage(role="candidate", model=arm, cost_usd=cost, call_count=1)]
            results.append(result_of(run, index, cost_usd=cost, usage=usage))
        trials.append((run, results))
    _, bundle, _ = aspect_bundle(trials, merit_axes=asks)
    labels = dict(zip([board.variant_key for board in bundle.scoreboard], ("base", "fast"), strict=True))
    assert aspect_verdict(bundle, arm_labels=labels).text.startswith(said)


def test_the_engine_s_decisions_are_the_bundle_s_whatever_the_words_say() -> None:
    (aspect, *_) = kairo_bundle().aspects
    report = build_code_only_report(aspect, assembled_at="2026-10-31T00:00:00+00:00")
    decided = [one for family in aspect.multiple_comparisons.families for one in family.comparisons]
    typed = [verdict for verdict in report.verdicts if verdict.kind == "contrast"]
    # A drop shown worse and shown inside the margin accepted fails no build (owner ruling, 2026-12-24).
    called = ["equivalent" if one.within_margin else one.verdict for one in decided]
    assert [verdict.outcome for verdict in typed] == called
    assert [verdict.shown_worse for verdict in typed].count(True) == 1, "the pass rate's drop, and no cost"
    assert [verdict.p_adjusted for verdict in typed] == [one.p_adjusted for one in decided]


async def test_a_row_under_a_margin_keeps_the_interval_the_margin_is_read_on() -> None:
    page = await page_of("steady", planned=1)
    (matrix,) = [block for block in page.blocks if isinstance(block, TableBlock) and block.name == "scorecard"]
    (reading,) = page.readings.readings
    (cell,) = [cell for cell in matrix.rows[0].values() if cell.margin is not None]
    assert reading.within_interval is not None
    assert (cell.low, cell.high) == pytest.approx(reading.within_interval)
    assert str(cell.flag).startswith("no worse than the margin")


@pytest.mark.parametrize(
    ("luck", "spend", "multiple", "said"),
    [
        (0.055, False, None, "v2 likely worse than v1, not shown (luck alone would do this 6% of the time)"),
        (0.46, False, None, "no clear difference between v2 and v1 (luck alone would do this 46% of the time)"),
        (0.72, False, None, "no clear difference between v2 and v1 (luck alone would do this 72% of the time)"),
        (0.0004, True, 2.6, "v2 costs 2.6× as much as v1 (shown: luck alone would do this under 0.1% of the time)"),
        (0.06, True, 1.27, "v2 costs 27% more than v1 (likely, not shown: luck alone would do this 6% of the time)"),
        (0.3, True, 1.27, "no clear difference between v2 and v1 (luck alone would do this 30% of the time)"),
    ],
)
def test_a_sentence_names_both_arms_and_the_figure(luck: float, spend: bool, multiple: float | None, said: str) -> None:
    called = luck <= 0.05
    assert luck_clause(luck, "v2", "v1", called=called, better=False, up=True, spend=spend, multiple=multiple) == said


def test_a_range_reaching_one_point_worse_says_one_point() -> None:
    said = [
        interval_words("v2", low, 6.0, amount=lambda size: f"{abs(size):.0f}", unit=" points") for low in (-1.0, -3.0)
    ]
    assert said == [
        "The interval allows v2 to be as much as 1 point worse or 6 better.",
        "The interval allows v2 to be as much as 3 points worse or 6 better.",
    ]
