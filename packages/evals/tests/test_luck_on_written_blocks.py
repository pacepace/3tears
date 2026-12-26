"""A written report's figure keys and blocks say how likely luck is (``threetears.evals.analysis.report.keys.luck``).

Contracts held here, on a stored input whose contrasts are given luck figures:

- a ``.luck`` key prints only in the luck words: its share, ``|said`` or ``|tag``, and refuses every other filter;
- a contrast's and a reading's ``.verdict`` say the direction as strongly as the luck supports, and keep that an arm is
  within its margin; with no luck held, an undecided contrast says so;
- every block that draws a gap (a forest, bars, a dot strip, a table, a gate matrix of readings; from contrasts,
  readings, figures less the control's, or two arms compared) says that gap's one luck, with a verdict that agrees with
  it, and never that two arms cannot be told apart; no row is bold for having the largest gap;
- a change chart and a table draw the likely range, which holds zero exactly where the luck beside it is over 10%; only
  a chart with a margin on it draws the strict interval, and says what it is;
- a delta over the shared cases is drawn from the shared cases' own level, not from a mean over other trials;
- a gap with no luck figure says none is held, and why where it was withheld, never "the same";
- a judged reading better down is said so wherever a direction is said;
- charts name an arm by its name alone, print a level's value at its row's end, start a share at zero, say one unit once
  in the head, and head no interval nobody drew;
- prose names an arm by its name alone, and by its tag too only where another arm reads alike.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import pytest

from packages.evals.tests.report_doc_support import snapshot_of, strict_only
from packages.evals.tests.retired_wording_support import RETIRED_UNDECIDED
from packages.evals.tests.fixtures.report_inputs.dataset import report_input_of
from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.report.block_spec import block_look, complete_chart
from threetears.evals.analysis.report.blocks import ChartBlock, TableBlock
from threetears.evals.analysis.report.chart_svg import chart_drawing
from threetears.evals.analysis.report.charts import (
    BarsChart,
    DotIntervalChart,
    ForestChart,
    GateMatrixChart,
    drawn_head,
)
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import figure_filters, render, resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import change_luck, contrast_levels
from threetears.evals.analysis.report.luck_words import (
    LUCK_HEADER,
    LUCK_UNKNOWN,
    LUCK_WITHHELD,
    SO_HEADER,
)
from threetears.evals.analysis.report.parts.model import PageChart
from threetears.evals.analysis.report.parts.resolve import resolve_chart
from threetears.evals.analysis.report.parts.words import explains_strict_intervals
from threetears.evals.analysis.report.words import written_reason
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.kernel.chart_query import PlannedChart

_QWEN, _OTHER, _CONTROL = "qwen3.8-flash", "1017", "September"
_CHARACTER, _COST = "persona.holds_character", "production_replicating_cost"


def _held(lucks: Mapping[tuple[str, str], float | None], **changed: Any) -> ReportInput:
    """The stored Kairo input, each named contrast given its luck, called worse where that is 5% or less, as the campaign's
    test would, and any other field in ``changed``."""
    stored = report_input_of("r5")

    def called(luck: float | None) -> str:
        return "regressed" if luck is not None and luck <= SIGNIFICANCE_ALPHA else "not_separated"

    contrasts = [
        contrast.model_copy(
            update={
                "luck": lucks[contrast.arm, contrast.measure],
                "verdict": called(lucks[contrast.arm, contrast.measure]),
                **changed,
            }
        )
        if (contrast.arm, contrast.measure) in lucks
        else contrast
        for contrast in stored.contrasts
    ]
    return stored.model_copy(update={"contrasts": contrasts})


def _drawn(held: ReportInput, kind: str, **query: Any) -> PageChart:
    asked = {"aspect": "", "measures": [], "arms": [], "strata": [], "limit": 0, "transform": "none"}
    chart = PlannedChart.model_validate(
        {
            "kind": kind,
            "title": "",
            "query": {**asked, "small_multiples_by": "none", **query},
            "reference": [],
            "emphasis": "",
        }
    )
    forms = PageForms.of(held)
    spec, faults = complete_chart(chart, held, "block", forms=forms)
    assert not faults, faults
    return resolve_chart(spec, block_look(held, fact_arms(held)), title="", fallback_title="", forms=forms)


@pytest.mark.parametrize("kind", ["forest", "table"])
@pytest.mark.parametrize(
    ("source", "strict", "head"),
    [
        ("contrasts", False, "Likely range (adjusted for 16 comparisons)"),
        ("contrasts", True, "Interval it is called on (adjusted for 16 comparisons)"),
        ("readings", False, "Likely range (adjusted for 16 comparisons)"),
        ("readings", True, "Range the margin is read on"),
    ],
)
def test_a_chart_and_a_table_of_changes_head_their_ranges_alike(
    source: str, strict: bool, head: str, kind: str
) -> None:
    """By what they are and no level: a stored input holds no likely range, so its changes are shown by the intervals its
    calls and its margins are read on."""
    held = ReportInput.model_validate(snapshot_of("prototype3/kairo").report_input)
    asked = {"measures": [_COST]} if source == "contrasts" else {}
    drawn = _drawn(strict_only(held) if strict else held, kind, source=source, **asked).chart
    heads = [column.header for column in drawn.columns] if isinstance(drawn, TableBlock) else drawn.values_table()[0]
    assert head in heads and not any("%" in one for one in heads), heads


def _rows(drawn: PageChart) -> dict[str, Any]:
    """A change chart's rows, by arm."""
    assert isinstance(drawn.chart, ChartBlock)
    data = drawn.chart.data
    assert isinstance(data, ForestChart | BarsChart | DotIntervalChart)
    rows = data.rows if data.rows is not None else [row for panel in data.panels or [] for row in panel.rows or []]
    assert rows
    return {row.id or "": row for row in rows}


def _said(text: str, held: ReportInput) -> str:
    return render(text, {}, forms=PageForms.of(held))


# --- the keys ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("luck", "share", "said", "tag", "verdict"),
    [
        (0.00000145, "under 0.1%", "under 0.1% of the time", "shown", "shown worse"),
        (0.055, "6%", "6% of the time", "likely, not shown", "likely worse, not shown"),
        (0.17, "17%", "17% of the time", "could be chance", "no clear difference"),
        (1.0, "100%", "almost always", "could be chance", "no clear difference"),
    ],
)
def test_a_luck_key_prints_in_the_luck_words_alone_and_the_verdict_agrees(
    luck: float, share: str, said: str, tag: str, verdict: str
) -> None:
    held = _held({(_QWEN, _CHARACTER): luck})
    key = f"contrast.{_QWEN}.{_CHARACTER}"
    line = f"{{{key}.luck}}; {{{key}.luck|said}}; {{{key}.luck|tag}}; {{{key}.verdict}}"

    assert _said(line, held) == f"{share}; {said}; {tag}; {verdict}"


def test_a_luck_key_refuses_every_other_filter_and_no_other_figure_takes_its_own() -> None:
    held = _held({(_QWEN, _CHARACTER): 0.055})
    key = f"contrast.{_QWEN}.{_CHARACTER}"

    assert figure_filters(resolve(f"{key}.luck", held), forms=PageForms.of(held)) == ("pct", "said", "tag")
    assert not {"said", "tag"} & set(figure_filters(resolve(f"{key}.delta", held), forms=PageForms.of(held)))
    with pytest.raises(UnresolvableReference, match="is no luck figure"):
        _said(f"{{{key}.p_adjusted|said}}" if held.contrasts[4].p_adjusted else f"{{{key}.delta|said}}", held)


def test_a_verdict_reads_its_measures_better_direction() -> None:
    held = _held({(_QWEN, _COST): 0.0001})
    assert _said(f"{{contrast.{_QWEN}.{_COST}.verdict}}", held) == "costs 28% more (shown)", "a cost says what it did"


def test_an_equivalent_contrast_keeps_that_it_is_within_the_margin() -> None:
    held = _held({(_QWEN, _CHARACTER): 0.6}, verdict="equivalent")
    said = _said(f"{{contrast.{_QWEN}.{_CHARACTER}.verdict}}", held)
    assert said == "no worse than the margin", "what its margin's own test shows, whatever luck would do"


def test_an_undecided_contrast_with_no_luck_says_no_figure_is_held() -> None:
    held = _held({(_QWEN, _CHARACTER): None}, verdict="not_separated")
    assert _said(f"{{contrast.{_QWEN}.{_CHARACTER}.verdict}}", held) == "undecided, no luck figure"


def test_a_reading_s_verdict_reads_the_luck_of_the_pass_rates_contrast() -> None:
    aspect = report_input_of("r5").aspects[0].id
    key = f"{{aspects.{aspect}.reading.{_QWEN}.verdict}}"

    assert _said(key, _held({(_QWEN, "passed"): 0.03})) == "shown worse, within the margin"
    assert _said(key, _held({(_QWEN, "passed"): 0.055})) == "no worse than the margin"
    assert _said(key, _held({})) == "worse", "the pipeline's reading where no luck is held (owner ruling, 2026-12-24)"


def test_a_stored_reason_never_teaches_the_retired_phrase() -> None:
    stored = "its interval reaches zero, so v2 and v1 are not separated"
    said = written_reason(stored)
    assert said is not None and "reaches zero" in said
    assert not RETIRED_UNDECIDED.search(said)


def test_a_change_running_against_its_contrast_reads_no_luck() -> None:
    held = _held({(_QWEN, _CHARACTER): 0.055})
    ours = change_luck(held, _QWEN, _CONTROL, _CHARACTER, -0.05)
    theirs = change_luck(held, _CONTROL, _QWEN, _CHARACTER, 0.05)

    assert ours is not None and theirs is not None
    assert (ours.said, theirs.said) == ("likely worse, not shown", "likely better, not shown"), (
        "one luck, read from each arm's side"
    )
    assert change_luck(held, _QWEN, _CONTROL, _CHARACTER, 0.05) is None
    assert change_luck(held, _QWEN, _OTHER, _CHARACTER, -0.05) is None, "no contrast is between two candidates"


# --- the blocks ----------------------------------------------------------------------------------------------------

_LUCKS = {(_QWEN, _CHARACTER): 0.0001, (_OTHER, _CHARACTER): 0.055}

#: A range that agrees with each luck: clear of zero under 10%, across it past that.
_RANGES = {0.0001: (-0.10, -0.02), 0.055: (-0.09, -0.005), 0.4: (-0.09, 0.02)}


def _ranged(lucks: Mapping[tuple[str, str], float], **changed: Any) -> ReportInput:
    """The stored input, each named contrast given its luck and the range that agrees with it."""
    held = _held(lucks, **changed)
    contrasts = [
        contrast.model_copy(update={"luck_range": _RANGES[contrast.luck]}) if contrast.luck in _RANGES else contrast
        for contrast in held.contrasts
    ]
    return held.model_copy(update={"contrasts": contrasts})


@pytest.mark.parametrize("kind", ["forest", "diverging_bars", "dot_interval"])
def test_a_change_charts_rows_say_their_luck_and_none_is_picked_out(kind: str) -> None:
    for other, verdict, tag in (
        (0.0001, "shown worse (luck under 0.1%)", "shown"),
        (0.055, "likely worse, not shown (luck 6%)", "likely, not shown"),
        (0.4, "no clear difference (luck 40%)", "could be chance"),
    ):
        held = _held({**_LUCKS, (_OTHER, _CHARACTER): other})
        row = _rows(_drawn(held, kind, source="contrasts", measures=[_CHARACTER]))[_OTHER]

        assert row.note.endswith(f", {verdict}"), row.note
        assert row.short_note.endswith(f"({tag})")
        assert row.strong is None and getattr(row, "muted", None) is None, "bold would pick out the largest gap"


def test_a_change_too_few_cases_apart_to_tell_counts_them_in_two_short_lines_at_the_row_s_end() -> None:
    """A row's end holds two lines, and the whole reason ran the first past the chart's card on a narrow page. It counts the
    cases and gives the luck; the values table says the reason whole."""
    held = _held({(_OTHER, _CHARACTER): 0.6}, baseline_n_cases=20, apart_on=2, needs_cases=6)
    drawn = _drawn(held, "forest", source="contrasts", measures=[_CHARACTER])
    note = _rows(drawn)[_OTHER].note
    assert note.endswith(", only 2 of 20 cases differed (luck 60%)"), note
    assert isinstance(drawn.chart, ChartBlock)
    printed = re.findall(r"<tspan[^>]*>([^<]*)</tspan>", chart_drawing(drawn.chart) or "")
    counted = [line for line in printed if "only 2 of" in line or "differed" in line]
    # The longest of today's two lines at a row's end, on the narrowest page that draws them, holds 28 letters.
    assert counted and max(map(len, counted)) <= 28, counted
    assert "only 2 of 20 cases differed, too few to tell" in [row[-1] for row in drawn.chart.values_table()[1]]


@pytest.mark.parametrize("kind", ["forest", "diverging_bars", "dot_interval"])
def test_a_change_charts_values_table_prints_luck_and_verdict_in_columns_of_their_own(kind: str) -> None:
    drawn = _drawn(_held(_LUCKS), kind, source="contrasts", measures=[_CHARACTER])
    assert isinstance(drawn.chart, ChartBlock) and drawn.chart.data is not None
    heads, body = drawn.chart.values_table()

    assert heads[-2:] == [LUCK_HEADER, SO_HEADER], heads
    assert [row[-2:] for row in body] == [
        ["under 0.1% of the time", "shown worse"],
        ["6% of the time", "likely worse, not shown"],
    ]


def test_every_source_drawing_one_gap_says_its_one_luck() -> None:
    held = _held({**_LUCKS, (_QWEN, "passed"): 0.055})
    contrasts = _rows(_drawn(held, "diverging_bars", source="contrasts", measures=[_CHARACTER]))
    figures = _rows(_drawn(held, "diverging_bars", source="judged", measures=[_CHARACTER]))
    readings = _rows(_drawn(held, "forest", source="readings"))
    compared = _drawn(
        held, "diverging_bars", source="compare", measures=[_CHARACTER], arms=[_QWEN, _CONTROL], strata=["overall"]
    )

    assert {arm: row.read.so for arm, row in contrasts.items()} == {arm: row.read.so for arm, row in figures.items()}
    assert next(iter(_rows(compared).values())).read.so == contrasts[_QWEN].read.so == "shown worse"
    assert readings[_QWEN].read.so == "no worse than the margin"
    assert readings[_OTHER].read.said == LUCK_UNKNOWN, "a row with none beside one that has it"


def test_a_table_of_contrasts_says_each_luck_and_colours_the_verdict_that_is_shown() -> None:
    drawn = _drawn(_held(_LUCKS), "table", source="contrasts", measures=[_CHARACTER])
    assert isinstance(drawn.chart, TableBlock)

    assert [column.header for column in drawn.chart.columns][-2:] == [LUCK_HEADER, SO_HEADER]
    assert [(row["luck"].value, row["so"].value, row["so"].status) for row in drawn.chart.rows] == [
        ("under 0.1% of the time", "shown worse", "bad"),
        ("6% of the time", "likely worse, not shown", "neutral"),
    ]


def test_a_table_row_with_no_luck_says_it_was_not_measured() -> None:
    held = _held({(_QWEN, _CHARACTER): None}, verdict="not_separated")
    drawn = _drawn(held, "table", source="contrasts", measures=[_CHARACTER], arms=[_QWEN])
    assert isinstance(drawn.chart, TableBlock)
    (row,) = drawn.chart.rows
    assert (row["luck"].value, row["so"].value) == (LUCK_UNKNOWN, "undecided")


def test_a_gate_matrix_of_readings_says_the_luck_in_its_pill_and_its_reasons() -> None:
    drawn = _drawn(_held({(_QWEN, "passed"): 0.055}), "gate_matrix", source="readings")
    assert isinstance(drawn.chart, ChartBlock) and isinstance(drawn.chart.data, GateMatrixChart)
    cell = drawn.chart.data.rows[0].cells[0]

    assert cell.status == "neutral" and cell.label.startswith("Likely worse, not shown"), cell
    assert "Luck alone would do this 6% of the time" in (cell.reasons or [])


# --- the range beside the luck -------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["forest", "diverging_bars", "dot_interval"])
def test_a_change_chart_draws_the_range_its_luck_agrees_with(kind: str) -> None:
    held = _ranged({(_QWEN, _CHARACTER): 0.0001, (_OTHER, _CHARACTER): 0.4}, interval=(-0.12, 0.05))
    drawn = _drawn(held, kind, source="contrasts", measures=[_CHARACTER])
    rows = _rows(drawn)

    assert (rows[_QWEN].lo, rows[_QWEN].hi) == pytest.approx((-10.0, -2.0))
    assert (rows[_OTHER].lo, rows[_OTHER].hi) == pytest.approx((-9.0, 2.0))
    assert isinstance(drawn.chart, ChartBlock) and drawn_head(drawn.chart.data) == "Likely range"
    assert "Likely range" in drawn.chart.values_table()[0]
    assert not [note for note in drawn.notes if explains_strict_intervals(note)]


def test_a_table_prints_the_likely_range_and_never_the_strict_interval_under_its_head() -> None:
    held = _ranged({(_QWEN, _CHARACTER): 0.055, (_OTHER, _CHARACTER): 0.2}, interval=(-0.12, 0.05))
    drawn = _drawn(held, "table", source="contrasts", measures=[_CHARACTER])
    assert isinstance(drawn.chart, TableBlock)
    (at,) = [column.key for column in drawn.chart.columns if column.header == "Likely range"]
    first, second = [row[at].value for row in drawn.chart.rows]

    assert first == "-9 to -0.5 pts", "the range"
    assert second is None, "a change with luck and no range has a dash, not the other interval"


def test_a_chart_with_its_margin_drawn_keeps_the_strict_interval_and_says_what_it_is() -> None:
    aspect = report_input_of("r5").aspects[0].id
    held = _ranged({(_QWEN, "passed"): 0.055})
    chart = {
        "kind": "forest",
        "title": "",
        "query": {
            **{"source": "readings", "aspect": aspect, "measures": [], "arms": [], "strata": [], "limit": 0},
            **{"transform": "none", "small_multiples_by": "none"},
        },
        "reference": [{"kind": "margin"}],
        "emphasis": "",
    }
    forms = PageForms.of(held)
    spec, faults = complete_chart(PlannedChart.model_validate(chart), held, "block", forms=forms)
    assert not faults, faults
    drawn = resolve_chart(spec, block_look(held, fact_arms(held)), title="", fallback_title="", forms=forms)
    row, reading = _rows(drawn)[_QWEN], held.aspects[0].readings[0]

    assert reading.within_interval is not None
    assert (row.lo, row.hi) == pytest.approx(tuple(float(end) for end in reading.within_interval))
    (note,) = [note for note in drawn.notes if explains_strict_intervals(note)]
    # A margin is read at its own level, beside what is called (owner ruling, 2026-12-24), so it allows for no others.
    assert "because the margin is read by a test of its own" in note and "allows for" not in note


def test_two_arms_compared_draw_the_range_from_the_first_arms_side() -> None:
    held = _ranged({(_QWEN, _CHARACTER): 0.0001})
    drawn = _drawn(
        held, "diverging_bars", source="compare", measures=[_CHARACTER], arms=[_CONTROL, _QWEN], strata=["overall"]
    )
    (row,) = _rows(drawn).values()
    assert (row.lo, row.hi) == pytest.approx((2.0, 10.0)) and row.read.so == "shown better"


def test_a_delta_over_shared_cases_is_drawn_from_their_own_level() -> None:
    plain = _rows_text(_drawn(_ranged(_LUCKS), "forest", source="contrasts", measures=[_CHARACTER]))
    # Each arm ran 299 cases, and the comparison holds 20 of them: two arms' own figures read different cases.
    noted = {"baseline": 0.7, "baseline_n_cases": 20}
    shared = _rows_text(_drawn(_ranged(_LUCKS, **noted), "forest", source="contrasts", measures=[_CHARACTER]))
    held = _ranged(_LUCKS, **noted)
    contrast = held.contrasts[4]

    assert "70.0%, over the 20 cases both ran" in shared and "70.0%" not in plain
    assert contrast_levels(held, contrast) == pytest.approx((0.7, 0.7 + float(contrast.delta or 0.0)))


def _rows_text(drawn: PageChart) -> str:
    assert isinstance(drawn.chart, ChartBlock) and isinstance(drawn.chart.data, ForestChart)
    return drawn.chart.data.zero_label or ""


def test_a_luck_withheld_for_unequal_repeats_says_so() -> None:
    held = _held({(_QWEN, _CHARACTER): None}, luck_withheld="repeats", verdict="not_separated")
    chart = _drawn(held, "forest", source="contrasts", measures=[_CHARACTER])
    table = _drawn(held, "table", source="contrasts", measures=[_CHARACTER], arms=[_QWEN])

    assert f"No luck figure for {_QWEN}: the two ran different numbers of repeats." in chart.notes
    assert isinstance(table.chart, TableBlock)
    assert table.chart.rows[0]["luck"].value == LUCK_WITHHELD["repeats"].short


def test_a_judged_reading_better_down_is_said_so_everywhere() -> None:
    held = _held({(_QWEN, _CHARACTER): 0.0001})
    judged = held.judged[_CHARACTER].model_copy(update={"instrument": "claims", "higher_is_better": False})
    unknown = judged.model_copy(update={"higher_is_better": None})
    key = f"{{contrast.{_QWEN}.{_CHARACTER}.verdict}}"

    def with_judged(one: Any) -> ReportInput:
        return held.model_copy(update={"judged": {**held.judged, _CHARACTER: one}})

    assert _said(key, with_judged(judged)) == "shown better", "fewer false claims"
    assert _said(key, with_judged(unknown)) == "shown lower", "a claim reading whose direction is not held"
    assert _said(key, held) == "shown worse", "a rubric's score"


# --- the chart's own furniture -------------------------------------------------------------------------------------


def test_a_level_strip_prints_each_value_from_zero_with_no_letter() -> None:
    drawn = _drawn(report_input_of("r5"), "dot_interval", source="judged", measures=[_CHARACTER])
    assert isinstance(drawn.chart, ChartBlock) and isinstance(drawn.chart.data, DotIntervalChart)
    data = drawn.chart.data
    rows = _rows(drawn)

    assert data.domain is not None and data.domain[0] == 0.0
    assert all(row.note and row.note.endswith("%") for row in rows.values())
    assert [row.label for row in rows.values()] == [_CONTROL, _QWEN, _OTHER], "no letter before the name"


def test_one_unit_is_said_once_in_the_head_and_no_level_heads_a_chart_with_no_interval() -> None:
    held = report_input_of("r5")
    bare = {
        arm: stat.model_copy(update={"ci": None, "half_width": None, "sem": None})
        for arm, stat in held.measures[_COST].per_arm.items()
    }
    measures = {**held.measures, _COST: held.measures[_COST].model_copy(update={"per_arm": bare})}
    drawn = _drawn(held.model_copy(update={"measures": measures}), "dot_interval", source="measures", measures=[_COST])
    assert isinstance(drawn.chart, ChartBlock)

    assert drawn_head(drawn.chart.data) == "$ per 1,000 replies"
    assert not any("in dollars" in note for note in drawn.notes)
    assert "Value, $ per 1,000 replies" in drawn.chart.values_table()[0]


def test_a_chart_whose_changes_hold_no_luck_says_so_and_never_the_retired_phrase() -> None:
    held = _held({(_QWEN, _CHARACTER): None, (_OTHER, _CHARACTER): None}, verdict="not_separated")
    drawn = _drawn(held, "forest", source="contrasts", measures=[_CHARACTER])
    rows = _rows(drawn)

    assert "No luck figure is held for these changes." in drawn.notes
    assert all(row.note.endswith(", undecided") and row.read is None for row in rows.values())
    assert not any(RETIRED_UNDECIDED.search(text) for text in [*drawn.notes, *(row.note for row in rows.values())])


def test_a_phone_s_chart_prints_the_short_note_and_a_wide_one_the_whole() -> None:
    drawn = _drawn(_held(_LUCKS), "forest", source="contrasts", measures=[_CHARACTER])
    assert isinstance(drawn.chart, ChartBlock)
    pictures = re.findall(r'<svg[^>]*viewBox="0 0 ([\d.]+)[^>]*>(.*?)</svg>', chart_drawing(drawn.chart) or "", re.S)

    assert {float(width) < 480 for width, _ in pictures} == {True, False}, "the page draws both"
    for width, picture in pictures:
        printed = re.sub(r"<title>.*?</title>", "", picture)
        assert ("(shown)" in printed) is (float(width) < 480), width


# --- the arm's name ------------------------------------------------------------------------------------------------


def test_prose_tags_an_arm_only_where_another_reads_alike() -> None:
    held = report_input_of("r5")
    line = f"{{arm:{_QWEN}}} against {{arm:{_CONTROL}}}"
    assert _said(line, held) == "qwen3.8-flash against September"

    alike = [arm.model_copy(update={"short_name": "Fast"}) if arm.role != "control" else arm for arm in held.arms]
    said = _said(f"{{arm:{_QWEN}}}, {{arm:{_OTHER}}}, {{arm:{_CONTROL}}}", held.model_copy(update={"arms": alike}))
    assert said == "Fast (A), Fast (B), September"
