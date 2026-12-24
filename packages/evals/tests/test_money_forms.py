"""Money reads by one rule everywhere (owner ruling, 2026-12-24): cents under $100, whole dollars from it, never one
decimal. Contracts held here:

- :func:`~threetears.evals.kernel.numbers.spell_dollars` is the rule, decided on the amount as rounded ($99.996 reads
  ``$100``); an amount cents would write as nothing reads ``under $0.01``, never ``$0.00``;
- every figure-key money family, the options table's cost column, a table's money, a chart's notes, its ticks and its
  values table read by it, on r1 to r5 and Kairo round 2, the expectation computed from each input's own figures; a
  change reads by it with its sign, whatever its interval;
- a family with an amount under a cent is drawn per 1,000 more of what it counts (:func:`~threetears.evals.analysis.
  report.cost_unit.money_ruler`), its count stated and never stacked beside its own unit's; a total is never scaled; a
  change chart scales by the amounts it compares;
- a cost per 1,000 times the declared monthly volume reaches the monthly figure beside it, within the price's rounding,
  and a printed gap or multiple agrees with the two costs beside it to their rounding;
- the options table states each arm's cost per run (or per 1,000) beside its pass rate, with its price source, the
  provider that served it and its priced share; a partly priced arm says ``n of m calls priced`` in place of a
  smaller total, an arm none of whose calls were priced says ``unpriced``, never ``$0``, and the unanswered mark stays;
- what is set or quoted rather than read, a cap or a call's price, keeps two significant figures under ten cents
  (:func:`~threetears.evals.kernel.numbers.spell_limit_dollars`);
- Discodon's two call shapes: ``dollars_text(cost)`` reads by the rule, ``format_number(cost, prefix="$")`` keeps the
  number rule;
- the kit's money format and the package spell each kit money case alike (``kit_money`` in the number format cases,
  which the kit's own reading in headless Chromium pins too); a chart naming the removed per-1,000 format (``usdpk``)
  is refused.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Collection, Iterable, Iterator
from pathlib import Path
from typing import Any, get_args

import pytest
from pydantic import ValidationError
from threetears.evals.analysis import ABSENT, UNPRICED, dollars_text, format_number
from threetears.evals.analysis.analyst.snapshot import frozen_input
from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.report.block_spec import block_look, complete_chart
from threetears.evals.analysis.report.blocks import ChartBlock, TableBlock, TableCell
from threetears.evals.analysis.report.charts import BarRow, BarsChart, GateMatrixChart, LatticeChart
from threetears.evals.analysis.report.cost_unit import MoneyRuler, money_ruler
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import (
    Figure,
    cost_ruler,
    criterion_ruler,
    format_figure,
    render,
    resolve,
)
from threetears.evals.analysis.report.doc_page.prose import unit_faults
from threetears.evals.analysis.report.forms import ColumnMoney, PageForms
from threetears.evals.analysis.report.gates import gate_check
from threetears.evals.analysis.report.keys.luck import printed_change
from threetears.evals.analysis.report.keys.reads import money_set
from threetears.evals.analysis.report.parts.full_results import every_table
from threetears.evals.analysis.report.parts.look import figure_text, quantity
from threetears.evals.analysis.report.parts.model import PageChart
from threetears.evals.analysis.report.parts.resolve import resolve_chart
from threetears.evals.analysis.report.parts.tables import arms_key
from threetears.evals.analysis.report.rows import PriceStep, query_rows
from threetears.evals.analysis.report_input import Criterion, Pricing, ReportInput, Unanswered
from threetears.evals.kernel.chart_query import ChartQuery, PlanChartKind, PlannedChart
from threetears.evals.kernel.numbers import CENT, spell_dollars, spell_limit_dollars

from packages.evals.tests.analyst_support import KAIRO, fixture_inputs, fixture_snapshots
from packages.evals.tests.figure_support import figure_number

#: r1 to r5, and Kairo round 2 frozen from its bundle.
INPUTS: dict[str, ReportInput] = {
    **{name: held for name, held in fixture_inputs().items() if name in ("r1", "r2", "r3", "r4", "r5")},
    KAIRO: frozen_input(fixture_snapshots("s")[KAIRO]),
}

#: An amount of money as a page prints it: its sign, its digits and the per-1,000 mark where it has one.
_AMOUNT = re.compile(r"([+\-]?)(?:under )?\$(\d[\d,]*)(?:\.(\d+))?(/1000)?")

#: The number format cases every renderer reads.
_CASES = Path(__file__).resolve().parent / "fixtures" / "number-format-cases.json"


def _by_the_rule(texts: Iterable[str]) -> bool:
    """Whether every amount in some texts reads by the one money rule: exactly two decimals under $100, whole dollars
    from it, an exact zero ``$0``, never ``$0.00`` and never the retired per-1,000 mark."""
    return not [found.group(0) for text in texts for found in _AMOUNT.finditer(text) if not _reads_right(found)]


def _reads_right(found: re.Match[str]) -> bool:
    whole, fraction = int(found.group(2).replace(",", "")), found.group(3)
    if found.group(4):
        return False
    if fraction is None:
        return whole == 0 or whole >= 100
    return len(fraction) == 2 and whole < 100 and (whole > 0 or int(fraction) > 0)


def _written_places(found: re.Match[str]) -> int:
    """How many decimals a spelled amount states: its rounding is half the last."""
    return len(found.group(3) or "")


def _amount(text: str) -> float:
    """The dollars one spelled amount reads, as a reader takes it off the page."""
    found = _AMOUNT.search(text)
    assert found is not None, text
    value = float(found.group(2).replace(",", "") + "." + (found.group(3) or "0"))
    value /= 1000 if found.group(4) else 1
    return -value if found.group(1) == "-" else value


def _arms(held: ReportInput, family: str) -> dict[str, Figure]:
    """Each arm's figure in one key family, where the input states one."""
    figures: dict[str, Figure] = {}
    for arm in held.arms:
        try:
            figures[arm.id] = resolve(family.format(arm=arm.id), held)
        except UnresolvableReference:
            # NOSILENT: an arm the input states no such figure for is no member of the family's set.
            continue
    return figures


# --- the rule -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "reads"),
    [
        (16.23, "$16.23"),
        (4576.23, "$4,576"),
        (994.5, "$995"),
        (1.755, "$1.76"),
        (0.001755 * 1000, "$1.76"),
        (15.525, "$15.53"),
        (15.524999999999999, "$15.53"),
        (99.99, "$99.99"),
        (99.996, "$100"),
        (100.0, "$100"),
        (0.302, "$0.30"),
        (1.6, "$1.60"),
        (-1.2, "-$1.20"),
        (0.005, "$0.01"),
        (0.0049, "under $0.01"),
        (-0.0001, "-under $0.01"),
        (0.0, "$0"),
        (-0.0, "$0"),
        (None, UNPRICED),
        (math.nan, ABSENT),
    ],
)
def test_money_reads_cents_under_100_dollars_and_whole_dollars_from_it(amount: float | None, reads: str) -> None:
    """The owner's rule and its edges: decided on the amount as rounded, so $99.996 reads ``$100`` and never
    ``$100.00``; one that cents would write as nothing says so, and only an exact zero reads ``$0``."""
    assert spell_dollars(amount) == reads


def test_a_change_carries_its_sign_and_a_zero_none() -> None:
    said = [spell_dollars(amount, signed=True) for amount in (0.4924, 120.4, -3.0, 0.001, -0.001, 0.0)]
    assert said == ["+$0.49", "+$120", "-$3.00", "+under $0.01", "-under $0.01", "$0"]


def test_amounts_beside_each_other_each_read_by_their_own_size() -> None:
    """The rule is per amount, never per set: ``$4.69`` sits beside ``$135`` in a column, a key family and a chart."""
    rows = PageForms.off_page().money_columns([{"cost": ColumnMoney(value=135.2)}, {"cost": ColumnMoney(value=4.69)}])
    assert [row["cost"].text for row in rows] == ["$135", "$4.69"]
    drawn = quantity("usd_per_1k", [135.2, 4.69])
    assert [figure_text(value * drawn.factor, drawn) for value in (135.2, 4.69)] == ["$135", "$4.69"]


def test_what_is_set_or_quoted_keeps_two_figures_under_ten_cents() -> None:
    """A cap is typed back and a call's price compared, so $0.012 and $0.0041 never read alike; from ten cents one
    reads as every amount does."""
    said = [spell_limit_dollars(amount) for amount in (0.0041, 0.012, 0.0996, 0.5, 1.5, 131.0, 0.0)]
    assert said == ["$0.0041", "$0.012", "$0.10", "$0.50", "$1.50", "$131", "$0"]


def test_a_planted_family_under_a_cent_reads_per_a_thousand_times_more_in_every_key() -> None:
    """A cost per 1,000 of $0.008 beside one of $0.11: every key of ``cost_per_1k.*`` moves to per 1,000,000, where
    both read in dollars, never one of them as under a cent."""
    held = INPUTS["r4"]
    arms = list(held.measures["cost_per_1k"].per_arm)
    moved = _costing(held, {arm: (0.008 if index == 0 else 0.11) for index, arm in enumerate(arms)})
    texts = [format_figure(resolve(f"cost_per_1k.{arm}", moved), ("usd",), forms=PageForms.of(moved)) for arm in arms]
    assert {text.split(" ")[0] for text in texts} == {"$8.00", "$110"}, texts
    assert all("per 1,000,000 " in text for text in texts), texts


# --- every key family, column and chart, on every fixture ----------------------------------------------------

#: The money key families held per arm, each with the filter it is cited with.
_FAMILIES = (
    ("cost_per_1k.{arm}", ("usd",)),
    ("cost_per_1k.{arm}", ("usd_per_1k",)),
    ("scoreboard.{arm}.reply_cost_usd", ()),
    ("cost_per_month.{arm}", ("usd",)),
)


@pytest.mark.parametrize("name", sorted(INPUTS))
@pytest.mark.parametrize(("family", "filters"), _FAMILIES)
def test_every_key_of_a_money_family_reads_by_the_rule_on_its_familys_scale(
    name: str, family: str, filters: tuple[str, ...]
) -> None:
    held = INPUTS[name]
    figures = _arms(held, family)
    if not figures:
        pytest.skip(f"{name} states no {family}")
    first = next(iter(figures.values()))
    under = min((abs(float(f.value)) for f in figures.values() if isinstance(f.value, float) and f.value), default=1)
    # A family that counts something and holds an amount under a cent reads per 1,000 of it with ``usd`` too, its count
    # said with the amount: as ``usd_per_1k`` reads it.
    counted = filters == ("usd_per_1k",) or (bool(first.per) and under < CENT and filters in ((), ("usd",)))
    factor = 1000.0 if counted and first.scale == "usd" else 1.0
    values = {arm: float(figure.value) * factor for arm, figure in figures.items() if isinstance(figure.value, float)}
    if counted and min((abs(value) for value in values.values() if value), default=1) < CENT:
        # Per 1,000 a family under a cent moves its ruler to per 1,000,000.
        values = {arm: value * 1000 for arm, value in values.items()}
    forms = PageForms.of(held)
    texts = {arm: format_figure(figure, filters, forms=forms) for arm, figure in figures.items()}
    for arm, text in texts.items():
        assert text.startswith(spell_dollars(values[arm])), (arm, text)
    assert _by_the_rule(texts.values()), texts


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_the_arms_key_cost_column_reads_by_the_rule_on_one_scale(name: str) -> None:
    held = INPUTS[name]
    table = arms_key(held, block_look(held, fact_arms(held)), forms=PageForms.of(held)).table
    column = next((column for column in table.columns if column.key == "cost_per_1k"), None)
    if column is None:
        pytest.skip(f"{name} states no cost")
    costs = _arms(held, "cost_per_1k.{arm}")
    per_run = [float(figure.value) / 1000 for figure in costs.values() if isinstance(figure.value, float)]
    count = 1
    while min((cost * count for cost in per_run if cost), default=1) < CENT and count < 1_000_000:
        count *= 1000
    cells = [str(row["cost_per_1k"].value) for row in table.rows if row["cost_per_1k"].value is not None]
    assert cells == [spell_dollars(cost * count) for cost in per_run]
    assert ("per 1,000" in column.header) == (count > 1)


def test_a_values_tables_column_reads_by_the_rule_and_is_never_padded() -> None:
    """A gate matrix's costs in its values table read as its cells do, each by its own size, its thousands grouped."""
    matrix = GateMatrixChart.model_validate(
        {
            "columns": [{"label": "A"}],
            "rows": [
                {"label": str(at), "cells": [{"status": "neutral", "label": "", "cost": cost}]}
                for at, cost in enumerate([0.008, 0.11, 1239, 1e-9])
            ],
            "cost_fmt": "usd",
        }
    )
    assert [row[1] for row in matrix.values_table()[1]] == ["$0.01", "$0.11", "$1,239", "under $0.01"]


def _money_cells(table: TableBlock) -> dict[str, list[tuple[TableCell, str]]]:
    """Each figure type's money cells, with the text a reader is shown: a column's, by its key; in a table of arms
    across (a slice per row, each row one measure across the arms), every row's on one measure, by the measure."""
    across = any(column.key.startswith("arm:") for column in table.columns)
    cells: dict[str, list[tuple[TableCell, str]]] = {}
    for row in table.rows:
        measure = row["measure"].text if "measure" in row else ""
        for key, cell in row.items():
            if cell.is_number and cell.unit == "usd":
                cells.setdefault(f"measure:{measure}" if across else key, []).append((cell, cell.text))
    return cells


def _query(source: str, measures: list[str]) -> ChartQuery:
    """A chart's query over some measures, every other field at its plain value."""
    return ChartQuery.model_validate(
        {
            "source": source,
            "aspect": "",
            "measures": measures,
            "arms": [],
            "strata": [],
            "limit": 0,
            "transform": "none",
            "small_multiples_by": "none",
        }
    )


def _planned(kind: PlanChartKind, query: ChartQuery) -> PlannedChart:
    """A block as the doc page plans one: a kind and a query, no title, line or emphasis."""
    return PlannedChart(kind=kind, title="", query=query, reference=[], emphasis="")


def _engine_tables(held: ReportInput) -> list[TableBlock]:
    look = block_look(held, fact_arms(held))
    tables = list(every_table(held, look, forms=PageForms.of(held)))
    for key, measure in held.measures.items():
        if measure.unit in ("usd", "usd_per_1k", "usd_per_1m") and measure.per_arm:
            spec, faults = complete_chart(
                _planned("table", _query("measures", [key])), held, "block", forms=PageForms.of(held)
            )
            assert not faults, faults
            drawn = resolve_chart(spec, look, title="", fallback_title="t", forms=PageForms.of(held))
            assert isinstance(drawn.chart, TableBlock)
            tables.append(drawn.chart)
    return tables


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_every_engine_tables_money_reads_by_the_rule(name: str) -> None:
    held = INPUTS[name]
    checked = 0
    for table in _engine_tables(held):
        for key, cells in _money_cells(table).items():
            for cell, text in cells:
                assert isinstance(cell.value, int | float)
                assert text.split(" (")[0] == spell_dollars(float(cell.value)), (table.name, key)
                assert _by_the_rule([text]), (table.name, key, text)
            checked += 1
    if not checked:
        pytest.skip(f"{name}'s tables state no money")


def test_r1s_tasks_table_reads_each_tasks_cost_across_the_arms() -> None:
    """One task's cost across the arms, each to cents under $100; its count is written as the page writes every count,
    "per 1,000 conversations", never the input label's "1k"."""
    held = INPUTS["r1"]
    (tasks,) = [
        table
        for table in every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
        if table.name == "tasks"
    ]
    rows = {tuple(cell.text for cell in list(row.values())[:3]): list(row.values())[3:] for row in tasks.rows}
    cells = rows["Billing & account Q&A", "400", "Cost per 1,000 conversations"]
    assert [cell.text for cell in cells] == [spell_dollars(float(str(cell.value))) for cell in cells]
    assert len(cells) == 4 and all(re.fullmatch(r"\$\d+\.\d\d", cell.text) for cell in cells), cells


def test_a_cost_still_under_a_cent_at_the_rulers_cap_reads_there_with_no_mark() -> None:
    """r1 at a millionth of its cost stays under a cent even per 1,000,000 conversations: its Full results column reads
    at that count, to the cent, and never with the per-1,000 mark beside it."""
    held = _measures_shrunk(INPUTS["r1"], frozenset({"cost_per_1k"}), 1e6)
    (arms,) = [
        table
        for table in every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
        if table.name == "arms_by_measure"
    ]
    (column,) = [column for column in arms.columns if column.key == "cost_per_1k"]
    assert column.header == "Cost per 1,000,000 conversations"
    assert [row["cost_per_1k"].text for row in arms.rows] == ["$0.08", "$0.03", "$0.01", "$0.01"]


def test_r2s_cost_reads_in_its_tables_as_its_key_reads_in_prose() -> None:
    """r2's brisk-s.low.r1 costs $0.302 per 1,000 calls, beside arms of $0.03 and $3.48: its key and every table read
    ``$0.30``, exactly two decimals under $100 (owner ruling, 2026-12-24), and its 4,000,000 calls a month cost ``$1,208``, in whole dollars from $100
    by the same rule: the month is worked out from the cost, not from its rounded text."""
    held = INPUTS["r2"]
    said = format_figure(resolve("cost_per_1k.brisk-s.low.r1", held), ("usd",), forms=PageForms.of(held))
    assert said == "$0.30"
    month = format_figure(resolve("cost_per_month.brisk-s.low.r1", held), ("usd",), forms=PageForms.of(held))
    assert month == "$1,208"
    found = [
        text
        for table in _engine_tables(held)
        for cells in _money_cells(table).values()
        for cell, text in cells
        if cell.value == pytest.approx(0.302)
    ]
    assert found and set(found) == {said}


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_a_charts_notes_read_by_the_rule_and_its_ticks_in_the_kits_own(name: str) -> None:
    held = INPUTS[name]
    costs = [figure_number(figure) for figure in _arms(held, "cost_per_1k.{arm}").values()]
    if not costs:
        pytest.skip(f"{name} states no cost")
    drawn = quantity("usd_per_1k", costs)
    notes = [figure_text(cost * drawn.factor, drawn) for cost in costs]
    assert notes == [spell_dollars(cost * drawn.factor) for cost in costs]
    assert drawn.fmt == "usd"


def test_a_planted_chart_under_a_cent_draws_a_thousand_times_over_its_ticks_and_notes_alike() -> None:
    """A chart of $0.008 and $0.11 per 1,000 draws them per 1,000,000, as $8.00 and $110."""
    drawn = quantity("usd_per_1k", [0.008, 0.11])
    assert (drawn.factor, drawn.counted, drawn.fmt) == (1000.0, 1_000_000, "usd")
    notes = [figure_text(value * drawn.factor, drawn) for value in (0.008, 0.11)]
    assert notes == ["$8.00", "$110"]


def test_a_cost_scatter_labels_its_money_in_its_axis_form() -> None:
    """A cost-against-quality scatter over r5's cost per reply: drawn per 1,000 replies, its money reads $1.89-class,
    never 1,000 times that."""
    held = INPUTS["r5"]
    spec, faults = complete_chart(
        _planned("scatter_frontier", _query("measures", ["production_replicating_cost", "delivered_items"])),
        held,
        "block",
        forms=PageForms.of(held),
    )
    assert not faults, faults
    drawn = resolve_chart(
        spec, block_look(held, fact_arms(held)), title="", fallback_title="t", forms=PageForms.of(held)
    )
    assert isinstance(drawn.chart, ChartBlock)
    _, rows = drawn.chart.values_table()
    costs = {
        arm: float(stat.mean) * 1000
        for arm, stat in held.measures["production_replicating_cost"].per_arm.items()
        if stat.mean is not None
    }
    spelled = {spell_dollars(cost) for cost in costs.values()}
    texts = [cell for row in rows for cell in row if "$" in cell]
    assert texts and all(text.split(" ")[0] in spelled for text in texts), texts
    assert all(float(text.split(" ")[0].lstrip("$")) < 10 for text in texts), texts


# --- deltas follow their amounts ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_a_money_change_reads_by_the_rule_on_its_amounts_scale(name: str) -> None:
    held = INPUTS[name]
    checked = 0
    for contrast in held.contrasts:
        measure = held.measures.get(contrast.measure)
        if measure is None or measure.unit not in ("usd", "usd_per_1k", "usd_per_1m") or contrast.interval is None:
            continue
        figure = resolve(f"contrast.{contrast.arm}.{contrast.measure}.delta", held)
        change = printed_change(held, contrast)
        assert change is not None, contrast
        text = format_figure(figure, forms=PageForms.of(held))
        # Everything the page prints of the measure, on the one ruler: where that moves past the measure's own count,
        # the change reads per that many with the count said.
        own = {"usd": 1, "usd_per_1k": 1000, "usd_per_1m": 1_000_000}[measure.unit]
        printed = money_set(held, contrast.measure)
        if money_ruler(printed.amounts, per=own, beside=printed.beside).counted > own:
            ruler = money_ruler(printed.amounts, per=own, start=1000, beside=printed.beside)
            assert text == f"{ruler.spell(change, signed=True)} {ruler.words(figure.per)}"
        else:
            assert text == spell_dollars(change, signed=True)
        checked += 1
    if not checked:
        pytest.skip(f"{name} holds no money contrast with an interval")


def test_the_kairo_cost_contrast_reads_to_the_cent() -> None:
    held = INPUTS[KAIRO]
    text = format_figure(
        resolve("contrast.1017.production_replicating_cost.delta", held), ("usd_per_1k",), forms=PageForms.of(held)
    )
    assert text.startswith("+$0.49 "), text


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_a_cost_gap_reads_by_the_rule_on_the_scale_of_the_costs_it_compares(name: str) -> None:
    held = INPUTS[name]
    costs = {arm: figure_number(figure) for arm, figure in _arms(held, "cost_per_1k.{arm}").items()}
    if len(costs) < 2:
        pytest.skip(f"{name} states fewer than two costs")
    first, second = list(costs)[:2]
    figure = resolve(f"cost.gap.{first}.{second}.per_1k", held)
    text = format_figure(figure, ("usd",), forms=PageForms.of(held))
    gap = figure_number(figure)
    ruler = cost_ruler(held)
    if ruler.counted > 1000:
        assert text == f"{ruler.spell(gap, signed=True)} {ruler.words(figure.per)}"
    else:
        assert text == spell_dollars(gap, signed=True)


def test_a_printed_gap_and_multiple_agree_with_the_two_costs_beside_them() -> None:
    """A reader divides what is printed: $16.23 beside $4.82 is 3.4 times, and $11.41 apart."""
    held = INPUTS["r4"]
    arms = list(held.measures["cost_per_1k"].per_arm)
    moved = _costing(held, {arm: (16.23 if index == 0 else 4.82) for index, arm in enumerate(arms)})
    dear, cheap = arms[:2]

    def said(key: str) -> str:
        return format_figure(resolve(key, moved), forms=PageForms.of(moved))

    assert (said(f"cost_per_1k.{dear}"), said(f"cost_per_1k.{cheap}")) == ("$16.23", "$4.82")
    assert said(f"cost.gap.{dear}.{cheap}.per_1k") == "+$11.41"
    assert said(f"cost.gap.{dear}.{cheap}.multiple").startswith("3.4")


# --- the monthly figure reconciles -------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(name for name, held in INPUTS.items() if held.meta.volume_per_month))
def test_a_cost_per_1000_times_the_volume_reaches_the_monthly_figure_within_the_prices_rounding(name: str) -> None:
    held = INPUTS[name]
    volume = float(held.meta.volume_per_month or 0)
    checked = 0
    for arm in _arms(held, "cost_per_1k.{arm}"):
        price_text = render(f"{{cost_per_1k.{arm}|usd_per_1k}}", {}, forms=PageForms.of(held))
        month_text = render(f"{{cost_per_month.{arm}|usd}}", {}, forms=PageForms.of(held))
        per = 1000 if "per 1,000,000" in price_text else 1
        price, month = _AMOUNT.search(price_text), _AMOUNT.search(month_text)
        assert price is not None and month is not None
        a_month = volume / 1000 / per
        rounding = sum(10.0 ** -_written_places(one) / 2 * by for one, by in ((price, a_month), (month, 1.0))) + 1e-9
        assert abs(_amount(price_text) * a_month - _amount(month_text)) <= rounding, arm
        checked += 1
    assert checked


# --- the arms key: each cost with its pricing ----------------------------------------------------------------------


def _priced(held: ReportInput, pricing: dict[str, Pricing], unanswered: str = "") -> ReportInput:
    """The input with each named arm's scoreboard row carrying the pricing given, and one arm's lost calls counted."""
    rows = dict(held.scoreboard)
    for arm, priced in pricing.items():
        rows[arm] = rows[arm].model_copy(update={"pricing": priced})
    if unanswered:
        counted = {"candidate": Unanswered(retried=0, lost=3, calls=894, share=3 / 897)}
        rows[unanswered] = rows[unanswered].model_copy(update={"unanswered": counted})
    return held.model_copy(update={"scoreboard": rows})


def _row(table: TableBlock, held: ReportInput, arm: str) -> dict[str, TableCell]:
    return table.rows[[one.id for one in held.arms].index(arm)]


def test_the_arms_key_shows_the_price_source_provider_and_priced_share_beside_the_cost() -> None:
    held = INPUTS["r5"]
    arms = [arm.id for arm in held.arms]
    pricing = {
        arm: Pricing(sources=["openrouter:reported"], providers=["DeepInfra"], calls=897, priced_calls=897)
        for arm in arms
    }
    moved = _priced(held, pricing, unanswered=arms[1])
    table = arms_key(moved, block_look(moved, fact_arms(moved)), forms=PageForms.of(moved)).table
    keys = [column.key for column in table.columns]
    assert keys.index("cost_per_1k") < keys.index("served_by") < keys.index("priced_by")
    for arm in arms:
        row = _row(table, moved, arm)
        assert row["priced_by"].value == "openrouter:reported"
        assert row["served_by"].value == "DeepInfra"
        assert "all 897 calls priced" in (row["cost_per_1k"].flag or "")
    assert "3 calls unanswered" in (_row(table, moved, arms[1])["cost_per_1k"].flag or "")


def test_a_partly_priced_arm_says_how_many_calls_were_priced_and_shows_no_smaller_total() -> None:
    held = INPUTS["r5"]
    arms = [arm.id for arm in held.arms]
    pricing = {arm: Pricing(sources=["openrouter:reported"], calls=897, priced_calls=897) for arm in arms}
    pricing[arms[0]] = Pricing(sources=["openrouter:reported"], calls=897, priced_calls=850)
    moved = _priced(held, pricing, unanswered=arms[0])
    table = arms_key(moved, block_look(moved, fact_arms(moved)), forms=PageForms.of(moved)).table
    cell = _row(table, moved, arms[0])["cost_per_1k"]
    assert cell.value == "850 of 897 calls priced"
    assert "$" not in cell.text
    assert "unanswered" in (cell.flag or "")


def test_an_arm_none_of_whose_calls_were_priced_reads_unpriced() -> None:
    held = INPUTS["r5"]
    arms = [arm.id for arm in held.arms]
    key = "production_replicating_cost"
    measure = held.measures[key]
    per_arm = {arm: stat for arm, stat in measure.per_arm.items() if arm != arms[0]}
    rows = dict(held.scoreboard)
    rows[arms[0]] = rows[arms[0]].model_copy(
        update={"reply_cost_usd": None, "pricing": Pricing(sources=[], calls=897, priced_calls=0)}
    )
    moved = held.model_copy(
        update={
            "measures": {**held.measures, key: measure.model_copy(update={"per_arm": per_arm})},
            "scoreboard": rows,
        }
    )
    table = arms_key(moved, block_look(moved, fact_arms(moved)), forms=PageForms.of(moved)).table
    assert _row(table, moved, arms[0])["cost_per_1k"].value == UNPRICED


# --- the single-value helpers -----------------------------------------------------------------


def test_format_number_reads_every_number_format_case_as_it_did() -> None:
    cases = json.loads(_CASES.read_text(encoding="utf-8"))
    for case in cases["cases"]:
        assert format_number(case["value"]) == case["expected"], case["why"]
    for case in cases["prefixed"]["cases"]:
        assert format_number(case["value"], prefix=case["prefix"]) == case["expected"], case


#: Discodon's two money call shapes and what each reads.
_DISCODON_SHAPES = (
    (0.0, "$0", "$0"),
    (0.000160, "under $0.01", "$0.00016"),
    (0.0123, "$0.01", "$0.0123"),
    (0.302, "$0.30", "$0.302"),
    (0.5, "$0.50", "$0.5"),
    (1.6, "$1.60", "$1.6"),
    (7560.0, "$7,560", "$7560"),
    (-1.2, "-$1.20", "-$1.2"),
)


@pytest.mark.parametrize(("amount", "dollars", "prefixed"), _DISCODON_SHAPES)
def test_discodons_two_call_shapes_read_by_their_own_rules(amount: float, dollars: str, prefixed: str) -> None:
    """Discodon's ``dollars_text(cost)`` reads by the one money rule: one amount, one spelling on a page; ``format_number(cost, prefix="$")`` keeps the number rule."""
    assert dollars_text(amount) == dollars == spell_dollars(amount)
    assert format_number(amount, prefix="$") == prefixed
    assert dollars_text(None) == UNPRICED


def _costing(held: ReportInput, per_1k: dict[str, float]) -> ReportInput:
    """The input with each arm's cost per 1,000 (its cost_per_1k measure's mean) as given."""
    measure = held.measures["cost_per_1k"]
    per_arm = {arm: stat.model_copy(update={"mean": per_1k[arm]}) for arm, stat in measure.per_arm.items()}
    return held.model_copy(
        update={"measures": {**held.measures, "cost_per_1k": measure.model_copy(update={"per_arm": per_arm})}}
    )


def test_an_arms_key_whose_costs_are_a_cent_or_more_a_run_reads_per_1000_as_the_charts_do() -> None:
    """r4 with each arm costing $0.05 to $0.09 a reply: the column reads per 1,000 replies, as every chart of the page
    states a cost."""
    held = INPUTS["r4"]
    arms = [arm.id for arm in held.arms]
    planted = _costing(held, {arm: 50.0 + 10 * index for index, arm in enumerate(arms)})
    table = arms_key(planted, block_look(planted, fact_arms(planted)), forms=PageForms.of(planted)).table
    (column,) = [column for column in table.columns if column.key == "cost_per_1k"]
    assert column.header == "Cost per 1,000 replies"
    cells = [str(row["cost_per_1k"].value) for row in table.rows]
    assert cells == [spell_dollars(50.0 + 10 * index) for index in range(len(arms))]
    assert cells[0] == "$50.00"


def test_an_arms_key_under_a_cent_per_1000_runs_reads_per_1000000() -> None:
    held = INPUTS["r3"]
    table = arms_key(held, block_look(held, fact_arms(held)), forms=PageForms.of(held)).table
    (column,) = [column for column in table.columns if column.key == "cost_per_1k"]
    assert column.header == "Cost per 1,000,000 turns"
    assert all("/1000" not in str(row["cost_per_1k"].value) for row in table.rows)


def test_r3s_price_per_1000_moves_its_ruler_and_stacks_no_mark() -> None:
    """r3's least cost is $0.0013 per 1,000 turns: its usd_per_1k keys read per 1,000,000 turns, never
    $180.00/1000 per 1,000."""
    held = INPUTS["r3"]
    text = format_figure(
        resolve("measure.cost_per_1m.atlas-m.zero.mean", held), ("usd_per_1k",), forms=PageForms.of(held)
    )
    assert text.startswith("$180 per 1,000,000 "), text
    assert "/1000" not in text


# --- a partly priced arm ---------------------------------------------------------------------------------------------


def _part_priced_control() -> tuple[ReportInput, str, str]:
    held = INPUTS["r5"]
    control, candidate = (arm.id for arm in held.arms[:2])
    pricing = {arm.id: Pricing(sources=["openrouter:reported"], calls=897, priced_calls=897) for arm in held.arms}
    pricing[control] = Pricing(sources=["openrouter:reported"], calls=897, priced_calls=850)
    return _priced(held, pricing), control, candidate


def test_no_uplift_is_read_against_a_partly_priced_control() -> None:
    moved, control, candidate = _part_priced_control()
    assert moved.arms[0].role == "control"
    table = arms_key(moved, block_look(moved, fact_arms(moved)), forms=PageForms.of(moved)).table
    flag = _row(table, moved, candidate)["cost_per_1k"].flag or ""
    assert "no uplift: the control has 850 of 897 calls priced" in flag
    assert "%" not in flag


def test_a_partly_priced_arms_cost_keys_say_so_beside_the_amount() -> None:
    moved, control, candidate = _part_priced_control()
    assert format_figure(resolve(f"cost_per_1k.{control}", moved), ("usd",), forms=PageForms.of(moved)).endswith(
        " (850 of 897 calls priced)"
    )
    assert "calls priced" not in format_figure(
        resolve(f"cost_per_1k.{candidate}", moved), ("usd",), forms=PageForms.of(moved)
    )
    assert "850 of 897 calls priced" in format_figure(
        resolve(f"cost.uplift.{candidate}", moved), forms=PageForms.of(moved)
    )


def test_a_partly_priced_arms_bar_says_so_beside_its_cost() -> None:
    moved, control, _ = _part_priced_control()
    spec, faults = complete_chart(
        _planned("bars", _query("measures", ["production_replicating_cost"])), moved, "block", forms=PageForms.of(moved)
    )
    assert not faults, faults
    drawn = resolve_chart(
        spec, block_look(moved, fact_arms(moved)), title="", fallback_title="t", forms=PageForms.of(moved)
    )
    assert isinstance(drawn.chart, ChartBlock)
    data = drawn.chart.data
    assert isinstance(data, BarsChart) and data.rows is not None
    notes = {row.id: row.note or "" for row in data.rows}
    assert notes[control].endswith(" (850 of 897 calls priced)")
    assert all("calls priced" not in note for arm, note in notes.items() if arm != control)


# --- every chart and table kind that draws money, on sets under a cent -------------------------------------------------

#: The stat fields a planted set under a cent scales, as stored.
_STAT_NUMBERS = ("mean", "half_width", "sem", "p50", "p95", "change")


def _shrunk(node: Any, keys: frozenset[str], by: float) -> Any:
    """A report input's document with every figure of the money measures ``keys`` (each arm's stats wherever they sit,
    and each contrast on them) divided by ``by``."""
    if isinstance(node, list):
        return [_shrunk(item, keys, by) for item in node]
    if not isinstance(node, dict):
        return node
    shrunk: dict[str, Any] = {}
    for name, value in node.items():
        if name in keys and isinstance(value, dict) and "per_arm" not in value and "mean" in value:
            shrunk[name] = _stat_shrunk(value, by)
        else:
            shrunk[name] = _shrunk(value, keys, by)
    if shrunk.get("measure") in keys:
        for field in ("delta", "threshold"):
            if isinstance(shrunk.get(field), int | float):
                shrunk[field] = shrunk[field] / by
        if isinstance(shrunk.get("interval"), list):
            shrunk["interval"] = [end / by for end in shrunk["interval"]]
    return shrunk


def _stat_shrunk(stat: dict[str, Any], by: float) -> dict[str, Any]:
    out = dict(stat)
    for field in _STAT_NUMBERS:
        if isinstance(out.get(field), int | float):
            out[field] = out[field] / by
    if isinstance(out.get("ci"), list):
        out["ci"] = [end / by for end in out["ci"]]
    return out


def _measures_shrunk(held: ReportInput, keys: frozenset[str], by: float) -> ReportInput:
    data = held.model_dump(mode="json", by_alias=True)
    for key in keys:
        measure = data["measures"][key]
        measure["per_arm"] = {arm: _stat_shrunk(stat, by) for arm, stat in measure["per_arm"].items()}
        measure["by_aspect"] = {
            aspect: {arm: _stat_shrunk(stat, by) for arm, stat in figures.items()}
            for aspect, figures in measure.get("by_aspect", {}).items()
        }
    return ReportInput.model_validate(_shrunk(data, keys, by))


def _sliced(held: ReportInput, key: str, *, gate: bool) -> ReportInput:
    """The input with every arm's overall figure on a money measure copied into each of its slices (tasks and strata),
    so a heatmap over them draws money; with ``gate``, a budget gate on it too, so a gate scatter draws it."""
    data = held.model_dump(mode="json", by_alias=True)
    overall = data["measures"][key]["per_arm"]
    for part in ("tasks", "strata"):
        for item in data.get(part) or []:
            for arm, figures in item["per_arm"].items():
                if arm in overall:
                    figures[key] = dict(overall[arm])
    if gate:
        means = [stat["mean"] for stat in overall.values() if stat.get("mean") is not None]
        data["criteria"].append(
            {
                "id": "cost_budget",
                "kind": "gate",
                "measure": key,
                "statistic": "mean",
                "direction": "lower_is_better",
                "threshold": sorted(means)[len(means) // 2],
                "scope": "overall",
                "label": "Cost budget",
            }
        )
    return ReportInput.model_validate(data)


def _under_a_cent() -> dict[str, tuple[ReportInput, str, str, str]]:
    """Each planted input whose money is under a cent where its unit states it, with the money measure, what it counts,
    the words its own unit's ruler reads (which no scaled chart may print) and the words it must read instead."""
    r2 = _measures_shrunk(_sliced(INPUTS["r2"], "cost_per_1k", gate=True), frozenset({"cost_per_1k"}), 1000.0)
    r5 = _measures_shrunk(
        _sliced(INPUTS["r5"], "production_replicating_cost", gate=False),
        frozenset({"production_replicating_cost", "cost_usd"}),
        1000.0,
    )
    rows = {
        arm: row.model_copy(
            update={
                "reply_cost_usd": row.reply_cost_usd / 1000 if row.reply_cost_usd is not None else None,
                "test_cost_usd": row.test_cost_usd / 10_000 if row.test_cost_usd is not None else None,
            }
        )
        for arm, row in r5.scoreboard.items()
    }
    r5 = r5.model_copy(update={"scoreboard": rows})
    # Two money measures on different rulers: the cost per reply under a cent per 1,000, the blended cost not.
    # Both money measures in every slice, so a slice's change chart draws two money measures on two rulers.
    both = _sliced(_sliced(INPUTS["r5"], "production_replicating_cost", gate=False), "cost_usd", gate=False)
    two_rulers = _measures_shrunk(both, frozenset({"production_replicating_cost"}), 1000.0)
    per_reply = {
        arm: row.model_copy(update={"reply_cost_usd": row.reply_cost_usd / 1000 if row.reply_cost_usd else None})
        for arm, row in two_rulers.scoreboard.items()
    }
    two_rulers = two_rulers.model_copy(update={"scoreboard": per_reply})
    r1 = _measures_shrunk(INPUTS["r1"], frozenset({"cost_per_1k"}), 1000.0)
    # Under a cent even per 1,000,000: the ruler's cap, where the set reads with no mark beside the count.
    capped = _measures_shrunk(INPUTS["r1"], frozenset({"cost_per_1k"}), 1e6)
    # r2 at the cap too, where its cells name the count they are over: the text pass reads those cells as well, which
    # r2 per 1,000 never reaches (#1019 item 2: dropping the counted cells from it passed the sweep), and its gate's
    # reason quotes a figure and a threshold an order of magnitude apart on its criterion's ruler.
    r2_capped = _measures_shrunk(_sliced(INPUTS["r2"], "cost_per_1k", gate=True), frozenset({"cost_per_1k"}), 1e5)
    return {
        "r1 under a cent even per 1,000,000 conversations": (
            capped,
            "cost_per_1k",
            "per 1k conversations",
            "per 1,000,000 conversations",
        ),
        "r1 under a cent per 1,000 conversations": (
            r1,
            "cost_per_1k",
            "per 1k conversations",
            "per 1,000,000 conversations",
        ),
        # Its blended cost reads per 1,000 replies, rightly; only the cost per reply's own words would be stale.
        "r5 with two money measures on different rulers": (
            two_rulers,
            "production_replicating_cost",
            "production replicating cost, per 1,000 replies",
            "per 1,000,000 replies",
        ),
        "r2 under a cent per 1,000 calls": (r2, "cost_per_1k", "per 1k calls", "per 1,000,000 calls"),
        "r2 under a cent even per 1,000,000 calls": (r2_capped, "cost_per_1k", "per 1k calls", "per 1,000,000 calls"),
        "r5 under a cent per 1,000 replies": (
            r5,
            "production_replicating_cost",
            "per 1,000 replies",
            "per 1,000,000 replies",
        ),
    }


UNDER_A_CENT = _under_a_cent()


def _queries(held: ReportInput, key: str) -> list[ChartQuery]:
    """Every query a money chart can be asked on an input: each source over every measure, over the money one alone,
    and over the money one against each other measure either way round (a scatter's and a gate scatter's two axes),
    each also over two arms (two arms compared); the scoreboard over its own money, and prices over each gain axis."""
    sources = get_args(ChartQuery.model_fields["source"].annotation)
    arms = [arm.id for arm in held.arms]
    others = [other for other in [*held.measures, *held.judged] if other != key]
    queries = []
    for source in sources:
        if source == "scoreboard":
            # The scoreboard's own money: its cost per reply and its trials' total, which counts nothing.
            named = [["reply_cost_usd"], ["test_cost_usd"]]
        elif source == "prices":
            named = [[other] for other in others]
        else:
            named = [[key], *([key, other] for other in others), *([other, key] for other in others)]
        for measures in ([], *named):
            queries.append(_query(source, measures))
            queries.append(ChartQuery.model_validate({**_query(source, measures).model_dump(), "arms": arms[:2]}))
    return queries


def _drawn_money(held: ReportInput, key: str) -> list[tuple[str, PageChart]]:
    """Every chart and table of every kind the page draws money on, on the input, as the page draws it."""
    look = block_look(held, fact_arms(held))
    drawn = []
    seen: set[str] = set()
    for kind in get_args(PlanChartKind):
        for query in _queries(held, key):
            spec, faults = complete_chart(_planned(kind, query), held, "block", forms=PageForms.of(held))
            if faults:
                continue
            try:
                page = resolve_chart(spec, look, title="", fallback_title="t", forms=PageForms.of(held))
            except UnresolvableReference:
                # NOSILENT: a kind the input cannot draw over this query is no chart of money; the sweep reads on.
                continue
            label = f"{kind}/{query.source}/{','.join(query.measures) or 'all'}/{len(query.arms)}"
            if _draws_money(page) and label not in seen:
                seen.add(label)
                drawn.append((label, page))
    # The Full results tables, every one the input holds, with the cost column of the page's one cost rule.
    for table in every_table(held, look, forms=PageForms.of(held)):
        page = PageChart(title="", chart=table, notes=[])
        if _draws_money(page):
            drawn.append((f"full/{table.name}/all/0", page))
    return drawn


def _draws_money(page: PageChart) -> bool:
    """Whether a drawn chart or table states some amount of money among the values it draws."""
    if isinstance(page.chart, TableBlock):
        return any("$" in cell.text for row in page.chart.rows for cell in row.values())
    _, rows = page.chart.values_table()
    return any("$" in cell for row in rows for cell in row)


def _texts(node: Any, skip: frozenset[str] = frozenset()) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            if key not in skip:
                yield from _texts(value, skip)
    elif isinstance(node, list):
        for value in node:
            yield from _texts(value, skip)


#: The chart fields carrying a drawn value's own text (the kit contract's text fields).
_VALUE_TEXTS = frozenset(
    {
        "value_text",
        "lo_text",
        "hi_text",
        "values_text",
        "x_text",
        "y_text",
        "from_text",
        "to_text",
        "cost_text",
        "latency_text",
        "low_text",
        "high_text",
        "detail_text",
        "matrix_text",
    }
)


def _value_texts(node: Any) -> Iterator[tuple[str, str]]:
    """Every value's own text in a chart's data, with the field carrying it."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _VALUE_TEXTS:
                yield from ((key, text) for text in _texts(value))
            else:
                yield from _value_texts(value)
    elif isinstance(node, list):
        for value in node:
            yield from _value_texts(value)


def _page_texts(page: PageChart) -> list[str]:
    if isinstance(page.chart, TableBlock):
        headers = [column.header for column in page.chart.columns]
        return [*headers, *(cell.text for row in page.chart.rows for cell in row.values()), *page.notes]
    data = page.chart.data.model_dump(mode="json") if page.chart.data is not None else {}
    _, rows = page.chart.values_table()
    return [*_texts(data), *(cell for row in rows for cell in row), *page.notes]


#: The kit's money format, with its sign for a change.
_MONEY_FMT = re.compile(r"\+?usd")

#: The fields of a chart's data that hold the format of the numbers beside them, by the numbers' field names.
_FORMATTED = {
    "fmt": ("value",),
    "x_fmt": ("x",),
    "y_fmt": ("y",),
    "cost_fmt": ("cost",),
    "detail_fmt": ("detail",),
}

#: The words a stated count of what money counts reads in: ``per 1,000,000 replies``.
_COUNT = re.compile(r"per ([\d,]+) ")

#: The fields that name a chart's parts in words: where a code key must never show.
_NAMING = ("title", "subtitle", "x_title", "y_title", "label", "group", "row_header", "cost_unit")


def _formats(node: Any) -> Iterator[str]:
    """The field of every money format in a chart's data, wherever a panel overrides it."""
    if isinstance(node, dict):
        for name, value in node.items():
            if name in _FORMATTED and isinstance(value, str) and _MONEY_FMT.fullmatch(value):
                yield name
            else:
                yield from _formats(value)
    elif isinstance(node, list):
        for value in node:
            yield from _formats(value)


def _numbers(node: Any, fields: tuple[str, ...]) -> Iterator[float]:
    """Every number a chart's data holds in the named fields, wherever they sit, but in a panel drawn in another
    format (a pass rate's beside a cost's), whose numbers are no money."""
    if isinstance(node, dict):
        own = node.get("fmt")
        if isinstance(own, str) and not _MONEY_FMT.fullmatch(own) and "value" in fields:
            return
        for name, value in node.items():
            if name in fields and isinstance(value, int | float) and not isinstance(value, bool):
                yield float(value)
            elif name in fields and isinstance(value, list):
                yield from (float(one) for one in value if isinstance(one, int | float))
            else:
                yield from _numbers(value, fields)
    elif isinstance(node, list):
        for value in node:
            yield from _numbers(value, fields)


def _naming(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for name, value in node.items():
            if name in _NAMING and isinstance(value, str):
                yield value
            else:
                yield from _naming(value)
    elif isinstance(node, list):
        for value in node:
            yield from _naming(value)


def _stored(held: ReportInput, keys: Collection[str]) -> list[float]:
    """Every money figure the input states of some keys, as stored: each statistic wherever it sits, each contrast,
    each two arms' difference within a place, and each step's price along every frontier."""
    return [*_stored_of(held, keys), *(value for value, _ in _tails(held))]


def _stored_of(held: ReportInput, keys: Collection[str]) -> list[float]:
    """Every money figure the input states of some keys, as stored: each statistic wherever it sits, each contrast,
    and each two arms' difference within a place."""
    data = held.model_dump(mode="json", by_alias=True)
    found: list[float] = []
    places: list[dict[str, float]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            means: dict[str, float] = {}
            for name, value in node.items():
                if name in keys and isinstance(value, dict) and "mean" in value:
                    found.extend(float(value[f]) for f in _STAT_NUMBERS if isinstance(value.get(f), int | float))
                    found.extend(float(end) for end in value.get("ci") or [])
                elif isinstance(value, dict):
                    for key in keys:
                        stat = value.get(key)
                        if isinstance(stat, dict) and isinstance(stat.get("mean"), int | float):
                            means[name] = float(stat["mean"])
                if node.get("measure") in keys and name in ("delta", "threshold") and isinstance(value, int | float):
                    found.append(float(value))
                if node.get("measure") in keys and name == "interval" and isinstance(value, list):
                    found.extend(float(end) for end in value if isinstance(end, int | float))
                walk(value)
            if len(means) > 1:
                places.append(means)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    for key in keys:
        measure = held.measures.get(key)
        if measure is not None:
            stats = [*measure.per_arm.values(), *(stat for by in measure.by_aspect.values() for stat in by.values())]
            for stat in stats:
                found.extend(float(getattr(stat, f)) for f in _STAT_NUMBERS if getattr(stat, f) is not None)
                found.extend(float(end) for end in stat.ci or ())
                if stat.mean is not None and stat.half_width is not None:
                    found.extend((float(stat.mean - stat.half_width), float(stat.mean + stat.half_width)))
            places.append({arm: float(stat.mean) for arm, stat in measure.per_arm.items() if stat.mean is not None})
    for means in places:
        found.extend(
            first - second for at, first in enumerate(means.values()) for second in list(means.values())[at + 1 :]
        )
        found.extend(
            second - first for at, first in enumerate(means.values()) for second in list(means.values())[at + 1 :]
        )
    return found


def _tails(held: ReportInput) -> list[tuple[float, int]]:
    """The money figures the input states of no one measure, each with the count it is stated per (0 for a total):
    each step's price along every frontier, each arm's cost per reply and its run's total, and each arm's cost by the
    package's one cost rule."""
    found: list[tuple[float, int]] = []
    for gain in [*held.measures, *held.judged]:
        try:
            rows = query_rows(_query("prices", [gain]), held)
        except UnresolvableReference:
            # NOSILENT: a measure no frontier is priced on states no price.
            continue
        for row in rows:
            if isinstance(row.item, PriceStep):
                opened = (row.item.open_from,) if row.item.open_from is not None else ()
                # A price per point is per 1,000 of what the cost counts, whatever the measure's own unit.
                ends = (*(row.interval or ()), *opened)
                found.extend((value, 1000) for value in (float(row.item.value), *(float(end) for end in ends)))
    for arm in held.arms:
        board = held.scoreboard.get(arm.id)
        if board is not None:
            # A reply's cost is per reply; a run's total counts nothing per anything (0: never scaled).
            found.extend(
                (float(v), own) for v, own in ((board.reply_cost_usd, 1), (board.test_cost_usd, 0)) if v is not None
            )
        try:
            # The arm's cost by the package's one cost rule, a figure the Full results table states.
            figure = resolve(f"cost_per_1k.{arm.id}", held)
        except UnresolvableReference:
            # NOSILENT: an input that holds no cost for the arm states none.
            continue
        if isinstance(figure.value, float):
            found.append((figure.value, 1000))
    return found


#: The count each money unit states its figures per.
_OWN = {"usd": 1, "usd_per_1k": 1000, "usd_per_1m": 1_000_000}


def _owned(held: ReportInput) -> list[tuple[float, int]]:
    """Every money figure and line the input states, each with the count it is stated per (0 for a total, which is
    never scaled): a text's amount reads one of these at the count it names over the figure's own."""
    found = [
        (value, _OWN[measure.unit])
        for key, measure in held.measures.items()
        if measure.unit in _OWN
        for value in _stored_of(held, {key})
    ]
    lines = [
        (float(criterion.threshold), _OWN[str(figure.scale)])
        for criterion in held.criteria
        for figure in (resolve(f"criteria.{criterion.id}.threshold", held),)
        if figure.scale in _OWN
    ]
    return [*found, *lines, *_tails(held)]


def _reason_ruler(held: ReportInput, reason: str) -> tuple[Criterion, MoneyRuler] | None:
    """The money criterion a gate's reason is about, by its reader name, and the ruler it states money on; None for a
    reason on no money criterion."""
    for criterion in held.criteria:
        line = resolve(f"criteria.{criterion.id}.threshold", held)
        if line.scale in ("usd", "usd_per_1k", "usd_per_1m") and (criterion.label or criterion.id) in reason:
            return criterion, criterion_ruler(held, criterion, line)[0]
    return None


#: A tip's line comparing the control's level with an arm's: ``September $1.89 · qwen3.8-flash $2.43``.
_LEVELS = re.compile(r"^.+? ([+\-]?\$[\d,.]+) · .+? ([+\-]?\$[\d,.]+)$")


def _descriptive_rows(node: Any) -> Iterator[tuple[float, float, float, float]]:
    """Each change row whose tip compares two levels: the control's level, the arm's, the row's value, and how far
    the levels' own rounding may leave their difference from it."""
    if isinstance(node, dict):
        tip = node.get("tip")
        value = node.get("value")
        if isinstance(tip, list) and isinstance(value, int | float):
            for line in tip:
                if isinstance(line, str) and (found := _LEVELS.match(line)):
                    levels = [_AMOUNT.fullmatch(found.group(at)) for at in (1, 2)]
                    rounding = sum(10.0 ** -_written_places(one) / 2 for one in levels if one is not None)
                    yield _amount(found.group(1)), _amount(found.group(2)), float(value), rounding + 1e-9
        for child in node.values():
            yield from _descriptive_rows(child)
    elif isinstance(node, list):
        for child in node:
            yield from _descriptive_rows(child)


def _reconciles(value: float, stored: list[float], scale: float, places: int | None = None) -> bool:
    """Whether a drawn value is a stored figure times the scale: exactly for a number the chart's data holds, and to
    half the last decimal written for an amount a text spells (``places``), which reads to its own figures."""
    if value == 0:
        return True
    if places is None:
        return any(math.isclose(value / scale, one, rel_tol=1e-6, abs_tol=1e-12) for one in stored)
    return any(abs(value - one * scale) <= 10.0**-places / 2 + abs(value) * 1e-9 for one in stored)


@pytest.mark.parametrize("name", sorted(UNDER_A_CENT))
def test_every_kind_that_draws_money_under_a_cent_moves_its_ruler_and_states_it(name: str) -> None:
    """Every chart and table kind that draws a set under a cent, scatter, gate scatter, both heatmaps and prices
    included: it moves the ruler (no per-1,000 mark beside a chart's count), never
    states two counts nor its own unit's count beside the moved one, states the drawn count, and draws each value at
    that count times the figure stored; its notes and tips read by the one money rule; its words name no code key."""
    held, key, stale, moved = UNDER_A_CENT[name]
    own = {"usd": 1, "usd_per_1k": 1000, "usd_per_1m": 1_000_000}[held.measures[key].unit or "usd"]
    money = {name for name, measure in held.measures.items() if measure.unit in ("usd", "usd_per_1k", "usd_per_1m")}
    stored = _stored(held, {*money, "reply_cost_usd"})
    drawn = _drawn_money(held, key)
    reasons = {
        reason
        for arm in held.arms
        for task in (None, *(one.id for one in held.tasks))
        for reason in (lambda check: (*check.fails, *check.borders))(gate_check(held, arm.id, task=task))
    }
    kinds = {label.split("/")[0] for label, _ in drawn}
    expected = {"bars", "table", "dot_interval", "diverging_bars", "scatter_frontier", "heatmap", "diff_heatmap"}
    expected |= {"gate_scatter", "gate_matrix", "lattice"} if name.startswith("r2") else set()
    expected = {"full", "gate_matrix"} if name.startswith("r1") else expected
    assert expected <= kinds, sorted(expected - kinds)
    checked = 0
    for label, page in drawn:
        texts = _page_texts(page)
        joined = " | ".join(texts)
        totals = "test_cost_usd" in label
        assert "/1000" not in joined, (label, joined[:400])
        spelled = [abs(_amount(found.group(0))) for text in texts for found in _AMOUNT.finditer(text)]
        if "/prices/" not in label and ("under $" in joined or any(0 < amount < 0.01 for amount in spelled)):
            # A price per point is per 1,000 of what the cost counts: its own count, which is no stale one. A chart of
            # fewer points may hold no amount under a cent, so it keeps its own count, rightly.
            assert stale not in joined, (label, joined[:600])
        # No count stacked on another: one text states one count (said again for each item it lists, at most), and
        # never the same count twice in a row.
        stacked = [
            text
            for text in texts
            if len(set(_COUNT.findall(text))) > 1 or re.search(r"(per [\d,]+ [\w ]+?), \1(?!\w)", text)
        ]
        assert not stacked, (label, stacked[:3])
        words = [
            *page.notes,
            *(
                _naming(page.chart.data.model_dump(mode="json"))
                if isinstance(page.chart, ChartBlock) and page.chart.data is not None
                else []
            ),
        ]
        assert not [text for text in words if re.search(r"\busd\b|\b\w+_usd\b", text, re.I)], (label, words)
        under = "under $" in joined or moved in joined
        if under and not totals and (key in label or label.split("/")[2] == "all" or "reply_cost_usd" in label):
            # A chart states the count it moved its ruler to; a table either does, or writes each amount as a figure
            # key spells it alone (a computed table prints it as prose citing it does): plain dollars, the per-1,000
            # mark retired.
            amounts = [text for text in texts if "$" in text]
            stated = [text for text in amounts if any(_amount(found.group(0)) for found in _AMOUNT.finditer(text))]
            keyed = bool(stated) and not any("/1000" in text for text in stated)
            assert moved in joined or (isinstance(page.chart, TableBlock) and keyed), (label, joined[:600])
        if not isinstance(page.chart, ChartBlock) or page.chart.data is None:
            continue
        dump = page.chart.data.model_dump(mode="json")
        formats = set(_formats(dump))
        if formats:
            amounts = [text for text in _texts(dump) if "$" in text]
            assert _by_the_rule(amounts), (label, amounts[:6])
            for text in (text for text in _texts(dump) if text in reasons):
                # A gate's reason, which a tip quotes, on its criterion's own ruler: each amount that ruler times a
                # figure stored or its line.
                found = _reason_ruler(held, text)
                if found is None:
                    continue
                criterion, ruler = found
                line = [float(criterion.threshold)]
                off = [
                    one
                    for one in _AMOUNT.finditer(text)
                    if not _reconciles(
                        _amount(one.group(0)), [*stored, *line], ruler.scale, places=_written_places(one)
                    )
                ]
                assert not off, (label, text, ruler.scale)
            for row in _descriptive_rows(dump):
                # A tip comparing two levels states levels that differ by the bar, on the chart's one ruler.
                low, high, value, rounding = row
                assert abs((high - low) - value) <= rounding, (label, row)
            checked += 1
        counts = {int(count.replace(",", "")) for text in texts for count in _COUNT.findall(text)}
        # A price per point is per 1,000 of what the cost counts, whatever the measure's own unit.
        here = 1000 if "/prices/" in label else own
        scale = (max(counts) / here) if counts and not totals else 1.0
        if any(source in label for source in ("/levers/", "/settle/", "/configs/")) and label.startswith(
            ("diverging", "forest", "dot_interval")
        ):
            # A lever's effect is a mean over the configs it moves between, which no stored figure states one by one.
            continue
        for field in sorted(formats):
            values = list(_numbers(dump, _FORMATTED[field]))
            # An axis that names its own count (a scatter's two axes may sit on two rulers) is read at it.
            axis = dump.get(f"{field[0]}_title") if field in ("x_fmt", "y_fmt") else None
            named = _COUNT.findall(axis) if isinstance(axis, str) else []
            here_scale = int(named[0].replace(",", "")) / here if named and not totals else scale
            strays = [value for value in values if not _reconciles(value, stored, here_scale)]
            assert not strays, (label, field, here_scale, strays[:4])
    assert checked, "the control: the rule's check reads some chart"
    read = 0
    owned = _owned(held)
    for label, page in drawn:
        levers = any(source in label for source in ("/levers/", "/settle/"))
        if levers or ("/configs/" in label and label.startswith(("diverging", "forest", "dot_interval"))):
            # A lever's effect is a mean over the configs it moves between, which no stored figure states one by one.
            continue
        read += _amounts_reconcile(label, page, owned, "test_cost_usd" in label)
    assert read, "the control: the text check reads some amount"


def _column_texts(page: PageChart) -> list[tuple[str, str]]:
    """Every text a chart or table shows a reader, each with the words naming its count (its row's or its column's
    head, empty for none): a table's cells and heads, a chart's data, its values table and its lines."""
    if isinstance(page.chart, TableBlock):
        heads: dict[str, str] = {}
        before = ""
        for column in page.chart.columns:
            # An interval's column, headed by its level alone, reads on the figure's column beside it.
            heads[column.key] = column.header if _COUNT.findall(column.header) or not before else before
            before = heads[column.key]
        # A row naming its measure in words (a slices table's measure cell) reads at the count those words name.
        cells = []
        for row in page.chart.rows:
            words = " ".join(cell.text for cell in row.values() if "$" not in cell.text)
            for key, cell in row.items():
                cells.append((cell.text, words if _COUNT.findall(words) else heads[key]))
        named = [(column.header, "") for column in page.chart.columns]
        return [*cells, *named, *((note, "") for note in page.notes)]
    data = page.chart.data.model_dump(mode="json") if page.chart.data is not None else {}
    headers, rows = page.chart.values_table()
    table = [(cell, headers[at] if at < len(headers) else "") for row in rows for at, cell in enumerate(row)]
    # A value's own text (a point's ``x_text``) names no count, so it reads at its axis title's, never the chart's largest.
    heads = {"x_text": str(data.get("x_title") or ""), "y_text": str(data.get("y_title") or "")}
    valued = [(text, heads.get(field, "")) for field, text in _value_texts(data)]
    return [
        *((text, "") for text in _texts(data, skip=_VALUE_TEXTS)),
        *valued,
        *table,
        *((n, "") for n in page.notes),
    ]


def _amounts_reconcile(label: str, page: PageChart, owned: list[tuple[float, int]], totals: bool) -> int:
    """Every amount of money a chart or table shows, in any of its texts, read back by value: a figure the input
    stores or a criterion's line, times the count its own text names (else its column's head or row, else the one the
    chart or table names) over the count the figure is stated per, to the rounding of the decimals it is written to.
    A text naming no count reads figures as stored. Returns how many it read."""
    texts = _column_texts(page)
    counts = [int(count.replace(",", "")) for text, _ in texts for count in _COUNT.findall(text)]
    default = max(counts) if counts and not totals else None
    read = 0
    for text, head in texts:
        if "$" not in text:
            continue
        named = _COUNT.findall(text) or _COUNT.findall(head)
        count = int(named[0].replace(",", "")) if named and not totals else default
        for found in _AMOUNT.finditer(text):
            value = _amount(found.group(0))
            # Never two scales on one amount: a count named over it, and the per-1,000 mark on it.
            assert not (found.group(4) and (named or default)), (label, text, "stacked")
            rounding = 10.0 ** -_written_places(found) / 2 + abs(value) * 1e-9
            # A figure too small to show at the decimals written is no reading of a zero: a zero reads a zero.
            near = [
                abs(one) * (count / per if count and per else 1.0) for one, per in owned if (one == 0) == (value == 0)
            ]
            if "under" in found.group(0):
                assert any(0 < one < 0.005 for one in near), (label, text, count)
                read += 1
                continue
            assert any(abs(abs(value) - one) <= rounding and (value == 0 or one >= rounding) for one in near), (
                label,
                text,
                count,
            )
            read += 1
    return read


def test_a_chart_of_totals_under_a_cent_is_never_scaled_and_says_under_a_cent() -> None:
    """A run's trials' cost counts nothing per anything: drawn as stored, never a thousand times over, so its ruler
    cannot move: what is under a cent says so, in the kit's ``usd``, its bars' notes and its values table alike, and no
    count is named, since the set states none."""
    held, *_ = UNDER_A_CENT["r5 under a cent per 1,000 replies"]
    spec, faults = complete_chart(
        _planned("bars", _query("scoreboard", ["test_cost_usd"])), held, "block", forms=PageForms.of(held)
    )
    assert not faults, faults
    page = resolve_chart(
        spec, block_look(held, fact_arms(held)), title="", fallback_title="t", forms=PageForms.of(held)
    )
    assert isinstance(page.chart, ChartBlock) and isinstance(page.chart.data, BarsChart)
    rows = page.chart.data.rows or []
    stored: dict[str, float] = {}
    for arm, board in held.scoreboard.items():
        assert board.test_cost_usd is not None, arm
        stored[arm] = board.test_cost_usd
    ids = [row.id for row in rows if row.id is not None]
    assert rows and len(ids) == len(rows)
    assert all(row.value == pytest.approx(stored[key]) for row, key in zip(rows, ids, strict=True))
    assert min(stored.values()) < CENT, "the control: the planted set is under a cent"
    assert page.chart.data.fmt == "usd"
    _, table = page.chart.values_table()
    assert [line[1] for line in table] == [spell_dollars(stored[key]) for key in ids]
    assert any(line[1] == "under $0.01" for line in table)
    assert not any("per 1,000" in note for note in page.notes)


def test_a_counted_set_stops_at_a_million_and_a_total_is_never_scaled() -> None:
    """A set still under a cent at 1,000,000 of what it counts reads there; a total reads as stored, naming no count."""
    counted = money_ruler([0.0000000012, 0.0000000030], per=1, start=1000)
    assert (counted.counted, counted.spell(0.0000000012)) == (1_000_000, "under $0.01")
    total = money_ruler([0.0004, 0.008], per=0)
    assert (total.scale, total.counted, total.words("replies")) == (1.0, 0, "")
    assert total.spell(0.008) == "$0.01"


@pytest.mark.parametrize(
    ("costs", "beside", "counted", "said"),
    [
        # All under ten cents: a cent is a fifth of what is printed, and $0.045 and $0.044 would read a cent apart.
        ([0.045, 0.044], [], 1_000_000, ["$45.00", "$44.00"]),
        ([0.099], [], 1_000_000, ["$99.00"]),
        ([0.045, 0.10], [], 1000, ["$0.05", "$0.10"]),
        # One small amount beside a large one is told apart by cents, until cents cannot print it at all.
        ([0.03, 3.48], [], 1000, ["$0.03", "$3.48"]),
        ([0.01, 3.48], [], 1000, ["$0.01", "$3.48"]),
        ([0.009, 3.48], [], 1_000_000, ["$9.00", "$3,480"]),
        # All under a dollar, and a change, or an end of its range, would read "under $0.01".
        ([0.45, 0.451], [0.001], 1_000_000, ["$450", "$451"]),
        ([0.45, 0.47], [0.02, 0.004, 0.036], 1_000_000, ["$450", "$470"]),
        ([0.45, 0.47], [0.02, 0.01, 0.03], 1000, ["$0.45", "$0.47"]),
        # Beside costs of dollars the same change is nothing, and an exact zero moves nothing.
        ([4.82, 4.821], [0.001], 1000, ["$4.82", "$4.82"]),
        ([0.45, 1.20], [0.001], 1000, ["$0.45", "$1.20"]),
        ([0.45, 0.45], [0.0], 1000, ["$0.45", "$0.45"]),
        # A change too small to print even per 1,000,000 would read the same there.
        ([0.45, 0.45], [0.000004], 1000, ["$0.45", "$0.45"]),
    ],
)
def test_the_count_moves_where_cents_say_too_little(
    costs: list[float], beside: list[float], counted: int, said: list[str]
) -> None:
    """The one owner of a cost's scale: per 1,000, or per 1,000,000 where an amount is under a cent, where all are
    under ten cents, or where, all under a dollar, a change printed beside them would read under a cent."""
    ruler = money_ruler(costs, per=1000, start=1000, beside=beside)
    assert (ruler.counted, [ruler.spell(cost) for cost in costs]) == (counted, said)
    assert money_ruler(costs, per=0, beside=beside).scale == 1.0, "a total is never scaled"


@pytest.mark.parametrize(
    ("prose", "said"),
    [
        # With no count typed, the amount says the count its page moved to.
        ("It costs {A}.", "It costs $8.00 per 1,000,000 calls."),
        # Typed right after it, in any spelling, the amount prints alone, on that count.
        ("It costs {A} per 1k calls.", "It costs $0.01 per 1k calls."),
        ("It costs {A|usd_per_1k} per 1,000 calls.", "It costs $0.01 per 1,000 calls."),
        ("It costs {B} more a thousand calls.", "It costs $0.02 more a thousand calls."),
        ("It costs {A} per million calls.", "It costs $8.00 per million calls."),
        ("It costs {A} a call.", "It costs under $0.01 a call."),
        # Typed elsewhere in the sentence, each amount says that count, once.
        ("Per 1,000 calls they cost {A} and {B}.", "Per 1,000 calls they cost $0.01 per 1,000 calls and $0.02."),
        # A count of something else, or in another sentence, says nothing of it.
        ("It fails 3 per 1,000 users at {A}.", "It fails 3 per 1,000 users at $8.00 per 1,000,000 calls."),
        ("Read per 1,000 calls. It costs {A}.", "Read per 1,000 calls. It costs $8.00 per 1,000,000 calls."),
    ],
)
def test_a_cost_is_written_on_the_count_its_prose_types_and_never_says_a_second(prose: str, said: str) -> None:
    """A stored report that typed its own unit after a cost key read "$8.00 per 1,000,000 calls per 1k calls" once its
    page counted per 1,000,000."""
    held = INPUTS["r2"]
    arms = [arm.id for arm in held.arms]
    held = _costing(held, {arm: 0.008 * (index + 1) for index, arm in enumerate(arms)})
    text = prose.replace("{A", f"{{cost_per_1k.{arms[0]}").replace("{B", f"{{cost_per_1k.{arms[1]}")
    forms = PageForms.of(held)
    assert render(text, {}, forms=forms) == said
    # The page's ledger holds the amounts printed, and none the typed count replaced.
    assert all(issued.text in said for issued in forms.ledger)


#: Each spelling of a count a cost is written on, and the two amounts, $0.30 and $0.33 per 1,000, on it.
_COUNT_SPELLED = {
    **dict.fromkeys(["1,000", "1 000", "1\u00a0000", "1\u202f000", "1\u2009000", "1k", "1 K", "thousand"], 1_000),
    **dict.fromkeys(["1,000,000", "1 000 000", "1\u00a0000\u00a0000", "1\u202f000\u202f000"], 1_000_000),
    **dict.fromkeys(["1\u2009000\u2009000", "1000000", "1m", "1 M", "million", "1 million", "one million"], 1_000_000),
}


@pytest.mark.parametrize("cheap", [False, True], ids=["page-per-1,000", "page-per-1,000,000"])
@pytest.mark.parametrize("spelled", list(_COUNT_SPELLED), ids=ascii)
def test_a_typed_count_sets_the_amount_before_or_after_it_whichever_way_the_page_counts(
    spelled: str, cheap: bool
) -> None:
    """ "Per million calls they cost {A}" printed $0.30 for $300 on a page counting per 1,000, and "{A} per 1 000 000
    calls", its zeros spaced, printed the amount per 1,000."""
    held = INPUTS["r2"]
    a, b, *_ = arms = [arm.id for arm in held.arms]
    # Beside a cost of $3.00 the page counts per 1,000; one of half a cent moves it to per 1,000,000.
    held = _costing(held, {arm: 0.005 if cheap else 3.0 for arm in arms} | {a: 0.30, b: 0.33})
    counted = _COUNT_SPELLED[spelled]
    first, second = ("$0.30", "$0.33") if counted == 1_000 else ("$300", "$330")
    forms = PageForms.of(held)

    after = f"They cost {{cost_per_1k.{a}}} per {spelled} calls."
    assert render(after, {}, forms=forms) == f"They cost {first} per {spelled} calls."
    before = f"Per {spelled} calls they cost {{cost_per_1k.{a}}} and {{cost_per_1k.{b}}}."
    # The amount says its count unless the page's own bare amounts are already on it.
    said = "" if counted == 1_000 and not cheap else f" per {counted:,} calls"
    assert render(before, {}, forms=forms) == f"Per {spelled} calls they cost {first}{said} and {second}."
    assert not [why for _, why in unit_faults([("text", before)], held, forms=forms) if "states a count" in why]


@pytest.mark.parametrize("cheap", [False, True], ids=["page-per-1,000", "page-per-1,000,000"])
@pytest.mark.parametrize(
    "quantity",
    ["10,000", "1 000 000 000", "ten thousand", "1,000 million", "half a million", "hundred thousand", "500"],
)
def test_a_count_no_cost_is_written_on_never_sets_the_amount_and_is_a_fault(quantity: str, cheap: bool) -> None:
    held = INPUTS["r2"]
    a, *_ = arms = [arm.id for arm in held.arms]
    held = _costing(held, {arm: 0.005 if cheap else 3.0 for arm in arms} | {a: 0.30})
    forms = PageForms.of(held)
    own = "$300 per 1,000,000 calls" if cheap else "$0.30"
    for prose in (f"It costs {{A}} per {quantity} calls.", f"Per {quantity} calls it costs {{A}}."):
        text = prose.replace("{A}", f"{{cost_per_1k.{a}}}")
        assert render(text, {}, forms=forms) == prose.replace("{A}", own)
        (why,) = [why for _, why in unit_faults([("text", text)], held, forms=forms)]
        assert "states a count of calls that" in why


def test_two_counts_in_one_sentence_are_a_fault_unless_each_cost_has_its_own_after_it() -> None:
    held = INPUTS["r2"]
    a, b, *_ = arms = [arm.id for arm in held.arms]
    held = _costing(held, dict.fromkeys(arms, 3.0) | {a: 0.30, b: 0.33})
    forms = PageForms.of(held)
    first, second = f"{{cost_per_1k.{a}}}", f"{{cost_per_1k.{b}}}"
    settled = f"It costs {first} per 1k calls, and the other {second} per million calls."
    assert render(settled, {}, forms=forms) == "It costs $0.30 per 1k calls, and the other $330 per million calls."
    assert not list(unit_faults([("text", settled)], held, forms=forms))
    unsettled = f"Per 1k calls it costs {first}, and per million calls {second}."
    assert len(list(unit_faults([("text", unsettled)], held, forms=forms))) == 2


def test_an_interval_on_a_count_its_prose_types_prints_its_ends_alone() -> None:
    held = INPUTS["r5"]
    key = "contrast.1017.production_replicating_cost.interval"
    forms = PageForms.of(held)
    assert render(f"{{{key}}} a reply.", {}, forms=forms) == "+under $0.01 a reply."
    assert render(f"{{{key}}} per million replies.", {}, forms=forms) == "+$174 to +$811 per million replies."


def test_the_kit_money_cases_read_as_the_package_spells_them() -> None:
    """Each ``kit_money`` case of the number format cases: the package writes in a chart's notes and values table
    what the kit draws on its ticks (the same cases, read by the kit in headless Chromium)."""
    cases = json.loads(_CASES.read_text(encoding="utf-8"))["kit_money"]["cases"]
    assert {case["fmt"].lstrip("+").split(":")[0] for case in cases} == {"usd"}
    for case in cases:
        assert spell_dollars(case["value"], signed=case["fmt"].startswith("+")) == case["expected"], case["why"]
        drawn = BarsChart(rows=[BarRow(label="a", value=case["value"])], domain=(0, 1), fmt=case["fmt"])
        assert drawn.table([])[1][0][1] == case["expected"], case["why"]


@pytest.mark.parametrize("fmt", ["usdpk", "usdpk:2", "+usdpk:3"])
def test_a_stored_chart_naming_the_removed_per_thousand_format_is_refused_on_read(fmt: str) -> None:
    """The per-1,000 mark is removed, no shim (2026-11-11): a chart a report stored with ``usdpk`` in a format field is
    refused on read, as any format the kit does not name is."""
    stored = {"rows": [{"label": "a", "value": 0.008}], "domain": [0, 0.01], "fmt": fmt}
    with pytest.raises(ValidationError, match="fmt"):
        BarsChart.model_validate(stored)
    with pytest.raises(ValidationError, match="tick_fmt"):
        BarsChart.model_validate({**stored, "fmt": "usd:4", "tick_fmt": fmt})


def test_a_change_chart_scales_by_its_amounts_never_by_an_interval_end_near_zero() -> None:
    """r5's cost contrasts with one interval end planted within a cent of zero: the chart is drawn on the measure's
    own ruler (per 1,000 replies), as its amounts are, never per 1,000,000 because of the end."""
    held = INPUTS["r5"]
    contrasts = [
        c.model_copy(update={"interval": (0.0000001, c.interval[1])})
        if c.measure == "production_replicating_cost" and c.interval
        else c
        for c in held.contrasts
    ]
    planted = held.model_copy(update={"contrasts": contrasts})
    spec, faults = complete_chart(
        _planned("diverging_bars", _query("contrasts", ["production_replicating_cost"])),
        planted,
        "block",
        forms=PageForms.of(planted),
    )
    assert not faults, faults
    page = resolve_chart(
        spec, block_look(planted, fact_arms(planted)), title="", fallback_title="t", forms=PageForms.of(planted)
    )
    joined = " | ".join(_page_texts(page))
    assert "per 1,000,000" not in joined
    assert "per 1,000 replies" in joined


def _part_priced(held: ReportInput) -> tuple[ReportInput, str]:
    """The input with its first arm's cost counting only part of its calls."""
    arm = held.arms[0].id
    return _priced(held, {arm: Pricing(sources=["openrouter:reported"], calls=897, priced_calls=850)}), arm


def test_a_lattice_tile_says_a_partly_priced_cost_beside_it() -> None:
    moved, arm = _part_priced(INPUTS["r3"])
    spec, faults = complete_chart(_planned("lattice", _query("configs", [])), moved, "block", forms=PageForms.of(moved))
    assert not faults, faults
    page = resolve_chart(
        spec, block_look(moved, fact_arms(moved)), title="", fallback_title="t", forms=PageForms.of(moved)
    )
    assert isinstance(page.chart, ChartBlock) and isinstance(page.chart.data, LatticeChart)
    tips = {cell.id: " ".join(cell.tip or []) for row in page.chart.data.rows for cell in row.cells}
    assert "850 of 897 calls priced" in tips[arm], tips[arm]
    assert all("calls priced" not in tip for other, tip in tips.items() if other != arm)


def test_a_task_matrix_cell_says_a_partly_priced_cost_beside_it() -> None:
    moved, arm = _part_priced(INPUTS["r1"])
    spec, faults = complete_chart(
        _planned("gate_matrix", _query("tasks", [])), moved, "block", forms=PageForms.of(moved)
    )
    assert not faults, faults
    page = resolve_chart(
        spec, block_look(moved, fact_arms(moved)), title="", fallback_title="t", forms=PageForms.of(moved)
    )
    assert isinstance(page.chart, ChartBlock) and isinstance(page.chart.data, GateMatrixChart)
    column = [one.label for one in page.chart.data.columns].index(block_look(moved, fact_arms(moved)).arm(arm).name)
    costed = [row.cells[column] for row in page.chart.data.rows if row.cells[column].cost is not None]
    assert costed and all("850 of 897 calls priced" in (cell.reasons or []) for cell in costed)
    others = [cell for row in page.chart.data.rows for at, cell in enumerate(row.cells) if at != column]
    assert all("850 of 897 calls priced" not in (cell.reasons or []) for cell in others)


def test_r2s_cost_gate_under_a_cent_reads_its_reason_and_line_on_the_criterions_ruler() -> None:
    """The gate's reason and its row's line: both figures on the criterion's ruler, moved per 1,000,000 calls, the
    count named once."""
    held, *_ = UNDER_A_CENT["r2 under a cent per 1,000 calls"]
    assert "Cost budget, per 1,000,000 calls $1.00 > $0.30" in gate_check(held, "atlas-m.off.r0").fails
    spec, faults = complete_chart(
        _planned("gate_matrix", _query("measures", [])), held, "block", forms=PageForms.of(held)
    )
    assert not faults, faults
    page = resolve_chart(
        spec, block_look(held, fact_arms(held)), title="", fallback_title="t", forms=PageForms.of(held)
    )
    assert isinstance(page.chart, ChartBlock) and isinstance(page.chart.data, GateMatrixChart)
    details = [row.detail or "" for row in page.chart.data.rows]
    assert any(detail.endswith("$0.30 per 1,000,000 calls") for detail in details), details


def test_a_partly_priced_arms_cost_in_the_full_results_says_so_beside_it() -> None:
    moved, arm = _part_priced(INPUTS["r1"])
    (table,) = [
        one
        for one in every_table(moved, block_look(moved, fact_arms(moved)), forms=PageForms.of(moved))
        if one.name == "arms_by_measure"
    ]
    cost = next(
        column.key for column in table.columns if column.key.startswith("measure:cost") or column.key == "cost_per_1k"
    )
    flags = {row["arm"].value: row[cost].flag for row in table.rows}
    look = block_look(moved, fact_arms(moved))
    assert flags[look.arm(arm).name] == "850 of 897 calls priced", flags
    assert all(flag is None or "calls priced" not in flag for name, flag in flags.items() if name != look.arm(arm).name)


def test_a_task_matrix_cell_without_a_gate_never_repeats_its_cost_among_its_reasons() -> None:
    held = fixture_inputs()["r1 without its gates"]
    spec, faults = complete_chart(
        _planned("gate_matrix", _query("tasks", ["cost_per_1k", "latency_s"])), held, "block", forms=PageForms.of(held)
    )
    assert not faults, faults
    page = resolve_chart(
        spec, block_look(held, fact_arms(held)), title="", fallback_title="t", forms=PageForms.of(held)
    )
    assert isinstance(page.chart, ChartBlock) and isinstance(page.chart.data, GateMatrixChart)
    ungated = [cell for row in page.chart.data.rows for cell in row.cells if cell.status == "neutral" and cell.cost]
    assert ungated, "the control: r1's matrix has ungated cells with a cost"
    for cell in ungated:
        # Its other measure's words, but never the cost it prints in its cost slot.
        assert cell.reasons and not any("$" in reason for reason in cell.reasons), cell.reasons
