"""A written report's figure keys and blocks say how likely luck is (``threetears.evals.analysis.report.keys.luck``).

Contracts held here, on a stored input whose contrasts are given luck figures:

- a ``.luck`` key prints only in the luck words: its share, ``|said`` or ``|tag``, and refuses every other filter;
- a contrast's and a reading's ``.verdict`` say the direction as strongly as the luck supports, and keep that an arm is
  within its margin; with no luck held, an undecided contrast says so;
- every block that draws a gap (a forest, bars, a dot strip, a table, a gate matrix of readings; from contrasts,
  readings, figures less the control's, or two arms compared) says that gap's one luck, with a verdict and a weight that
  agree with it, and never that two arms cannot be told apart;
- the strict interval's caption is there exactly where an interval reaches zero beside a luck under 10%;
- a gap with no luck figure says none is held, never "the same";
- prose names an arm by its name alone, and by its tag too only where another arm reads alike.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import pytest

from packages.evals.tests.fixtures.report_inputs.dataset import report_input_of
from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.report.block_spec import block_look, complete_chart
from threetears.evals.analysis.report.blocks import ChartBlock, TableBlock
from threetears.evals.analysis.report.chart_svg import chart_drawing
from threetears.evals.analysis.report.charts import BarsChart, DotIntervalChart, ForestChart, GateMatrixChart
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import figure_filters, render, resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import change_luck
from threetears.evals.analysis.report.luck_words import LUCK_HEADER, LUCK_UNKNOWN, RETIRED_UNDECIDED, SO_HEADER
from threetears.evals.analysis.report.parts.model import PageChart
from threetears.evals.analysis.report.parts.resolve import resolve_chart
from threetears.evals.analysis.report.words import written_reason
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.kernel.chart_query import PlannedChart

_QWEN, _OTHER, _CONTROL = "qwen3.8-flash", "1017", "September"
_CHARACTER, _COST = "persona.holds_character", "production_replicating_cost"


def _held(lucks: Mapping[tuple[str, str], float | None], **changed: Any) -> ReportInput:
    """The stored Kairo input, each named contrast given its luck and any other field in ``changed``."""
    stored = report_input_of("r5")
    contrasts = [
        contrast.model_copy(update={"luck": lucks[contrast.arm, contrast.measure], **changed})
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
        (0.00000145, "under 0.1%", "under 0.1% of the time", "clear", "clearly worse"),
        (0.055, "6%", "6% of the time", "likely", "likely worse"),
        (0.17, "17%", "17% of the time", "could be chance", "maybe worse"),
        (1.0, "100%", "almost always", "could be chance", "no sign of a difference"),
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
    assert _said(f"{{contrast.{_QWEN}.{_COST}.verdict}}", held) == "clearly costs more", "a cost says what it did"


def test_an_equivalent_contrast_keeps_that_it_is_within_the_margin() -> None:
    held = _held({(_QWEN, _CHARACTER): 0.6}, verdict="equivalent")
    said = _said(f"{{contrast.{_QWEN}.{_CHARACTER}.verdict}}", held)
    assert said == "no sign of a difference, within the margin"


def test_an_undecided_contrast_with_no_luck_says_no_figure_is_held() -> None:
    held = _held({(_QWEN, _CHARACTER): None}, verdict="not_separated")
    assert _said(f"{{contrast.{_QWEN}.{_CHARACTER}.verdict}}", held) == "undecided, no luck figure"


def test_a_reading_s_verdict_reads_the_luck_of_the_pass_rates_contrast() -> None:
    aspect = report_input_of("r5").aspects[0].id
    key = f"{{aspects.{aspect}.reading.{_QWEN}.verdict}}"

    assert _said(key, _held({(_QWEN, "passed"): 0.055})) == "likely worse, within the margin"
    assert _said(key, _held({})) == "within_margin", "the pipeline's reading where no luck is held"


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
    assert (ours.said, theirs.said) == ("likely worse", "likely better"), "one luck, read from each arm's side"
    assert change_luck(held, _QWEN, _CONTROL, _CHARACTER, 0.05) is None
    assert change_luck(held, _QWEN, _OTHER, _CHARACTER, -0.05) is None, "no contrast is between two candidates"


# --- the blocks ----------------------------------------------------------------------------------------------------

_LUCKS = {(_QWEN, _CHARACTER): 0.0001, (_OTHER, _CHARACTER): 0.055}


@pytest.mark.parametrize("kind", ["forest", "diverging_bars", "dot_interval"])
def test_a_change_charts_rows_say_their_luck_and_weigh_by_its_band(kind: str) -> None:
    for other, strong, muted, verdict, tag in (
        (0.0001, True, None, "clearly worse (luck under 0.1%)", "clear"),
        (0.055, None, None, "likely worse (luck 6%)", "likely"),
        (0.4, None, True, "maybe worse (luck 40%)", "could be chance"),
    ):
        held = _held({**_LUCKS, (_OTHER, _CHARACTER): other})
        row = _rows(_drawn(held, kind, source="contrasts", measures=[_CHARACTER]))[_OTHER]

        assert row.note.endswith(f", {verdict}"), row.note
        assert row.short_note.endswith(f"({tag})")
        assert (row.strong, row.muted) == (strong, muted), other


@pytest.mark.parametrize("kind", ["forest", "diverging_bars", "dot_interval"])
def test_a_change_charts_values_table_prints_luck_and_verdict_in_columns_of_their_own(kind: str) -> None:
    drawn = _drawn(_held(_LUCKS), kind, source="contrasts", measures=[_CHARACTER])
    assert isinstance(drawn.chart, ChartBlock) and drawn.chart.data is not None
    heads, body = drawn.chart.values_table()

    assert heads[-2:] == [LUCK_HEADER, SO_HEADER], heads
    assert [row[-2:] for row in body] == [
        ["under 0.1% of the time", "clearly worse"],
        ["6% of the time", "likely worse"],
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
    assert next(iter(_rows(compared).values())).read.so == contrasts[_QWEN].read.so == "clearly worse"
    assert readings[_QWEN].read.so == "likely worse, within the margin"
    assert readings[_OTHER].read.said == LUCK_UNKNOWN, "a row with none beside one that has it"


def test_a_table_of_contrasts_says_each_luck_and_colours_the_verdict_by_it() -> None:
    drawn = _drawn(_held(_LUCKS), "table", source="contrasts", measures=[_CHARACTER])
    assert isinstance(drawn.chart, TableBlock)

    assert [column.header for column in drawn.chart.columns][-2:] == [LUCK_HEADER, SO_HEADER]
    assert [(row["luck"].value, row["so"].value, row["so"].status) for row in drawn.chart.rows] == [
        ("under 0.1% of the time", "clearly worse", "bad"),
        ("6% of the time", "likely worse", "warn"),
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

    assert cell.status == "warn" and cell.label.startswith("Likely worse"), cell
    assert "Luck alone would do this 6% of the time" in (cell.reasons or [])


# --- the interval beside the luck ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("luck", "interval", "explained"),
    [
        (0.0001, (-0.12, 0.02), True),
        (0.055, (-0.12, 0.02), True),
        (0.4, (-0.12, 0.02), False),
        (0.0001, (-0.12, -0.02), False),
    ],
)
@pytest.mark.parametrize("kind", ["forest", "table"])
def test_a_strict_interval_is_explained_exactly_where_it_seems_to_contradict_the_luck(
    kind: str, luck: float, interval: tuple[float, float], explained: bool
) -> None:
    held = _held({(_QWEN, _CHARACTER): luck, (_OTHER, _CHARACTER): 0.4}, interval=interval)
    notes = _drawn(held, kind, source="contrasts", measures=[_CHARACTER]).notes

    assert any("read luck for whether there is a difference" in note for note in notes) is explained, notes
    if explained:
        assert any("allow for every comparison made" in note for note in notes), "its family corrects sixteen"


def test_an_interval_of_a_family_of_one_is_never_said_to_allow_for_others() -> None:
    held = _held({(_QWEN, _CHARACTER): 0.055, (_OTHER, _CHARACTER): 0.4}, interval=(-0.12, 0.02))
    alone = [family.model_copy(update={"family_size": 1}) for family in held.contrast_families]
    drawn = _drawn(
        held.model_copy(update={"contrast_families": alone}), "forest", source="contrasts", measures=[_CHARACTER]
    )
    assert any("come from a stricter test" in note for note in drawn.notes), drawn.notes
    assert not any("every comparison" in note for note in drawn.notes)


def test_a_chart_whose_changes_hold_no_luck_says_so_and_never_the_retired_phrase() -> None:
    held = _held({(_QWEN, _CHARACTER): None, (_OTHER, _CHARACTER): None}, verdict="not_separated")
    drawn = _drawn(held, "forest", source="contrasts", measures=[_CHARACTER])
    rows = _rows(drawn)

    assert "No luck figure is held for these changes." in drawn.notes
    assert all(row.note.endswith(", undecided") and row.read is None and row.muted is None for row in rows.values())
    assert not any(RETIRED_UNDECIDED.search(text) for text in [*drawn.notes, *(row.note for row in rows.values())])


def test_a_phone_s_chart_prints_the_short_note_and_a_wide_one_the_whole() -> None:
    drawn = _drawn(_held(_LUCKS), "forest", source="contrasts", measures=[_CHARACTER])
    assert isinstance(drawn.chart, ChartBlock)
    pictures = re.findall(r'<svg[^>]*viewBox="0 0 ([\d.]+)[^>]*>(.*?)</svg>', chart_drawing(drawn.chart) or "", re.S)

    assert {float(width) < 480 for width, _ in pictures} == {True, False}, "the page draws both"
    for width, picture in pictures:
        printed = re.sub(r"<title>.*?</title>", "", picture)
        assert ("(clear)" in printed) is (float(width) < 480), width


# --- the arm's name ------------------------------------------------------------------------------------------------


def test_prose_tags_an_arm_only_where_another_reads_alike() -> None:
    held = report_input_of("r5")
    line = f"{{arm:{_QWEN}}} against {{arm:{_CONTROL}}}"
    assert _said(line, held) == "qwen3.8-flash against September"

    alike = [arm.model_copy(update={"short_name": "Fast"}) if arm.role != "control" else arm for arm in held.arms]
    said = _said(f"{{arm:{_QWEN}}}, {{arm:{_OTHER}}}, {{arm:{_CONTROL}}}", held.model_copy(update={"arms": alike}))
    assert said == "Fast (A), Fast (B), September"
