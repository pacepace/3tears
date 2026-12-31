"""A block over an arm's scoreboard names each figure in words and writes its money as the page does.

Its rows were named by the field each figure is held in (``Reply cost usd``, ``Unread pass checks``) and its cost
printed per reply (``0.003693``), where every other table of the page prints dollars per 1,000 replies. Held here: the
one set of names covers every figure a block may name, a table, a bar's group and a scatter's axis read it, and a cost
reads per the count its row names, saying so where only part of an arm's calls were priced.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from packages.evals.tests.analyst_support import fixture_inputs
from threetears.evals.analysis.analyst.blocks import RenderedBlock, block_render
from threetears.evals.analysis.report.block_spec import block_look, complete_chart
from threetears.evals.analysis.report.blocks import ChartBlock
from threetears.evals.analysis.report.charts import BarsChart, ScatterChart
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.parts.resolve import resolve_chart
from threetears.evals.analysis.report.parts.words import SCOREBOARD_NAMES
from threetears.evals.analysis.report_input import Pricing, ReportInput, ScoreboardRow
from threetears.evals.kernel.chart_query import ChartQuery, PlannedChart

#: The fields of a scoreboard's row that say how a figure of it was read, which are no figure of their own.
_NO_FIGURE = {"every_check", "unread_pass_checks", "pricing", "cost", "state"}


def _query(**fields: Any) -> dict[str, Any]:
    empty: dict[str, Any] = {"aspect": "", "measures": [], "arms": [], "strata": [], "limit": 0}
    return {**empty, "transform": "none", "small_multiples_by": "none", "source": "scoreboard", **fields}


def _held(*, replies: tuple[float, float] = (0.003693, 0.0052), priced: int = 90) -> ReportInput:
    """A two-arm input whose scoreboards hold every figure a block may name, the first arm priced on ``priced`` of its
    90 calls."""
    held = fixture_inputs()["r5"]
    boards: dict[str, ScoreboardRow] = {}
    for index, arm in enumerate(held.arms):
        boards[arm.id] = ScoreboardRow(
            ran=30,
            lost={"infra": 1},
            usable=29,
            passed=20,
            failed={"check": 5, "judged": 4},
            cases=10,
            reply_cost_usd=replies[index % 2],
            test_cost_usd=2.91 if index == 0 else 0.5,
            pricing=Pricing(sources=["reported"], providers=["p"], calls=90, priced_calls=90 if index else priced),
        )
    return held.model_copy(update={"scoreboard": boards, "aspects": []})


def _table(held: ReportInput, **fields: Any) -> RenderedBlock:
    return block_render(held, block_kind="table", query=ChartQuery.model_validate(_query(**fields)), limit=400)


def _first_arm(block: RenderedBlock) -> dict[str, str]:
    first = str(block.rows[0].cells[0])
    return {str(row.cells[1]): str(row.cells[2]) for row in block.rows if str(row.cells[0]) == first}


def _chart(held: ReportInput, kind: str, measures: list[str], aspect: str = "") -> Any:
    query = _query(measures=measures, aspect=aspect)
    planned = PlannedChart.model_validate({"kind": kind, "title": "", "query": query, "reference": [], "emphasis": ""})
    spec, faults = complete_chart(planned, held, "block", forms=PageForms.of(held))
    assert not faults, faults
    drawn = resolve_chart(
        spec, block_look(held, fact_arms(held)), title="", fallback_title="t", forms=PageForms.of(held)
    )
    assert isinstance(drawn.chart, ChartBlock)
    return drawn.chart.data


def test_every_figure_a_scoreboard_holds_has_a_reader_s_name() -> None:
    """A figure a later build adds to the row is named here, or said to be no figure, before a block can print it."""
    assert set(SCOREBOARD_NAMES) | _NO_FIGURE == set(ScoreboardRow.model_fields)
    assert not set(SCOREBOARD_NAMES) & _NO_FIGURE
    assert not any("_" in name or "usd" in name.lower() for name in SCOREBOARD_NAMES.values())


def test_a_scoreboard_table_names_its_rows_in_words_and_prices_a_reply_per_thousand() -> None:
    assert _first_arm(_table(_held())) == {
        "Trials run": "30",
        "Trials lost": "1",
        "Trials usable": "29",
        "Trials passed": "20",
        "Trials failed": "9",
        "Cases": "10",
        "Cost per 1,000 replies": "$3.69",
        "Cost of the trials": "$2.91",
    }


def test_every_arm_s_cost_reads_per_the_count_the_others_do() -> None:
    """One arm's cents would do per reply and the other's would not: both read per 1,000."""
    block = _table(_held(replies=(0.0004, 0.9)), measures=["reply_cost_usd"])
    assert {str(row.cells[1]) for row in block.rows} == {"Cost per 1,000 replies"}
    assert {str(row.cells[2]) for row in block.rows} == {"$0.40", "$900"}


def test_a_cost_priced_on_part_of_an_arm_s_calls_says_so() -> None:
    block = _table(_held(priced=85), measures=["reply_cost_usd"])
    said = [" ".join(str(cell) for cell in row.cells) for row in block.rows]
    assert "85 of 90 calls priced" in said[0]
    assert not any("calls priced" in line for line in said[1:])


def _priced_said(held: ReportInput, aspect: str) -> dict[str, set[str]]:
    """What each surface of one query over the scoreboard's cost says of the calls it priced."""
    surfaces = {
        "table": str(_table(held, measures=["reply_cost_usd"], aspect=aspect).rows),
        "bars": str(_chart(held, "bars", ["reply_cost_usd"], aspect).rows),
        "scatter": str(_chart(held, "scatter_frontier", ["reply_cost_usd", "passed"], aspect).points),
    }
    return {surface: set(re.findall(r"\d+ of \d+ calls priced", said)) for surface, said in surfaces.items()}


def test_every_surface_counts_the_priced_calls_of_the_row_it_draws() -> None:
    """An aspect's own scoreboard has its own pricing, and one with none is drawn off the input's: the count beside a
    cost is that row's, so a table and a chart of one query cannot contradict each other."""
    lead = _held(priced=85)
    bare = fixture_inputs()["r5"].aspects[0]
    own = bare.model_copy(update={"scoreboard": dict(_held(priced=40).scoreboard)})
    assert _priced_said(lead.model_copy(update={"aspects": [own]}), own.id) == dict.fromkeys(
        ("table", "bars", "scatter"), {"40 of 90 calls priced"}
    )
    other = bare.model_copy(update={"id": "manners"})
    assert _priced_said(lead.model_copy(update={"aspects": [bare, other]}), other.id) == dict.fromkeys(
        ("table", "bars", "scatter"), {"85 of 90 calls priced"}
    )


def test_a_cost_cents_say_too_little_of_per_thousand_reads_per_million() -> None:
    block = _table(_held(replies=(0.0000004, 0.0000009)), measures=["reply_cost_usd"])
    assert {str(row.cells[1]) for row in block.rows} == {"Cost per 1,000,000 replies"}


@pytest.mark.parametrize("measures", [["ran", "passed"], ["passed", "failed"]])
def test_bars_over_several_scoreboard_figures_are_grouped_by_their_names(measures: list[str]) -> None:
    data = _chart(_held(), "bars", measures)
    assert isinstance(data, BarsChart)
    rows = [row for panel in data.panels or [] for row in panel.rows or []] + list(data.rows or [])
    assert {row.group for row in rows} == {SCOREBOARD_NAMES[key] for key in measures}


def test_a_scatter_over_the_scoreboard_titles_its_axes_by_their_names() -> None:
    data = _chart(_held(), "scatter_frontier", ["reply_cost_usd", "passed"])
    assert isinstance(data, ScatterChart)
    assert {data.x_title, data.y_title} == {"Cost per 1,000 replies", "Trials passed"}
    assert not any("usd" in str(point).lower() for point in data.points or [])
