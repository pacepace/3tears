"""The plain table: the rows a chart query selects, laid out as a table block, for any source.

A row per selected row, in the input's order (the arms in the chart's order), columns by source:

==============  ===================================================================================================
source          columns
==============  ===================================================================================================
readings        the arm, its change in points with its interval, how often luck alone would do this, and what the
                change comes to by it (the pipeline's reading where the input holds no luck)
contrasts       the arm, the measure (naming the aspect where two aspects' contrasts share it), the change (a
                rate's in points) with its interval, how often luck alone would do this, and what it comes to by it
                (the strict test's verdict where the input holds no luck)
measures,       wide: a row per arm, a column per measure holding its figure (its mean, else the statistic a
judged,         criterion on it reads) with its interval; money stated per 1,000 of what it counts (per 1,000
                replies for money per reply)
configs
scoreboard      the arm, the figure by its reader name, its value (a count by cause as its total; money per 1,000
                replies where cents say too little of it per reply; the calls answered and unanswered in words,
                never summed)
floors          the floor, the arm, its status, the largest drop its interval allows, its margin
strata, tasks   wide: a row per slice and arm, a column per measure holding its figure with its interval
examples        the trial, the case, the stratum or task, the arm, the outcome, the reason
cells           wide: a row per cell (its row level and column level) and arm, a column per measure holding its
                figure, then its cases
confusion       the axis, the arm, the true label, the predicted label, the share of the row (or the count)
human_pref      the slice, the share of ratings preferring the control with its interval
prices          the step along the price frontier (from one option to the next), its price per point with its
                interval: a month's at the declared volume, else per 1,000 of what the cost counts
bar_reads       the aspect, the measure, the arm, its value with the interval its bar was read on, the bar, the status
compare         the place, each arm's mean, the first less the second, its interval, level and basis (in reader
                names: a paired one names the candidate and the measure, never their ids)
settle          the arm, the line (and place), the size at which four runs in five settle it as a page prints its
                interval (two-sided), then the same one-sided against a line, each with what it counts (cases, else
                the trials or observations a figure's count is): four columns, so it reads in a narrow frame
levers          the setting (or the two an interaction crosses), the move, the effect (or difference), its interval,
                level, and an interaction's verdict
==============  ===================================================================================================

**A change is read by its luck.** Wherever the input holds how often luck alone would give the change a row prints
(:mod:`~threetears.evals.analysis.report.keys.luck`), whatever source drew it, a compare row's and a setting's effect
included, the row says that figure and what the change comes to by it, so its verdict never disagrees with its luck. A
contrast or a reading with none says it was not measured and keeps the strict test's answer.

**Wide, so paired figures sit side by side.** An arm's pass rate, cost and latency are one row, each in its
measure's column headed by its reader name, rather than three rows a reader pairs by eye.

**An interval is a column of its own.** Every column whose figures carry an interval is followed by one spelling
each interval's ends, headed by what a change's range is (``Likely range``) and, for what each arm did by itself, by the
chart's interval level (``95% interval``), so a reader without the glyph (the Markdown page, a values table) reads the
interval and what it is too.

**A source's own column no row fills is left out** (:func:`_filled`): a source's fixed columns are every figure its
rows can hold, and one that is a dash in every row (a settle table's one-sided size where every row is between arms,
an interaction's verdict on a table of effects alone) says nothing a reader needs. The label column stays whatever it
holds, and so does a measure's column the query names: a dash there says the input holds no figure of it.

An arm is the kit's chip (its tag and name); every number is spelled by the package's number rule, an absent one a dash;
a row an analysis computed (compare, settle, levers) prints each figure as its key reads it, so the table and prose
citing the key read alike.
Money reads by its one rule (:func:`~threetears.evals.kernel.numbers.spell_dollars`), per 1,000 more of what it counts
where cents say too little of the column. A query's arms keep the rows of those
arms, on sources whose rows are of no one arm too.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Iterator, Sequence

from threetears.evals.analysis.quantities import MONEY, is_money
from threetears.evals.analysis.report.blocks import CellValue, TableBlock, TableCell, TableColumn, bare_columns
from threetears.evals.analysis.report.charts import OPEN_ABOVE
from threetears.evals.analysis.report.cost_unit import MoneyRuler, per_count, priced_in_part
from threetears.evals.analysis.report.luck_words import (
    LUCK_UNKNOWN,
    LUCK_WITHHELD,
    UNDECIDED,
    UNDECIDED_NO_LUCK,
    likely_range_head,
    not_judged,
)
from threetears.evals.analysis.report.number_forms.printed import ColumnMoney
from threetears.evals.analysis.report.parts.charting import (
    ChartContext,
    Drawn,
    KindResolver,
    computed_notes,
    contrast_groups,
    contrast_words,
    figure_interval,
    figure_kind,
    measure_words,
    money_words,
    scoreboard_words,
    slice_name,
    stat_interval,
    stat_value,
)
from threetears.evals.analysis.report.keys.luck import (
    ChangeLuck,
    change_luck,
    contrast_luck,
    contrast_said,
    printed_change,
    reading_luck,
    reading_said,
)
from threetears.evals.analysis.report.keys.reads import cost_basis, money_set
from threetears.evals.analysis.report.keys.resolve import figure_unit
from threetears.evals.analysis.report.parts.look import Quantity, in_change_form, quantity, quantity_of
from threetears.evals.analysis.report.parts.cost_sources import cost_parts, cost_source_notes
from threetears.evals.analysis.report.parts.model import WRITER_SECTION
from threetears.evals.analysis.report.parts.resolve_changes import (
    compare_basis,
    lever_label,
    narrow_notes,
    strict_ranges,
)
from threetears.evals.analysis.report.parts.resolve_magnitudes import price_notes, settle_label, settle_notes
from threetears.evals.analysis.analyst.cited import CitedFigure
from threetears.evals.analysis.analyst.compare import ComparisonRow
from threetears.evals.analysis.analyst.levers import EffectRow, InteractionRow
from threetears.evals.analysis.analyst.settle import SettleRow
from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import (
    BarRead,
    Cell,
    ConfusionTable,
    Contrast,
    Example,
    FloorRead,
    PreferenceRow,
    Reading,
    ReportInput,
    ScoreboardRow,
    Stat,
    Stratum,
    Task,
    Unanswered,
)
from threetears.evals.analysis.report.parts.tables import unanswered_calls_said
from threetears.evals.analysis.report.rows import OVERALL, PriceStep, lever_arms, lever_place, query_aspect
from threetears.evals.analysis.report.parts.words import (
    PRICE_STEP_TEMPLATE,
    CELL_TEMPLATE,
    SCOREBOARD_NAMES,
    INTERVAL_HEADER,
    CASES_WORD,
    SETTLE_NO_SIZE,
    OVERALL_WORD,
    TABLE_HEADERS,
    TABLE_ORDER,
    luck_status,
)
from threetears.evals.analysis.style import humanize, lever_reader_name

__all__ = ["RESOLVERS"]


#: One table row's cells, by column key, as its reader built them: each money amount left to its table's writer.
_Row = dict[str, TableCell | ColumnMoney]

#: One table row's cells, laid out: every money amount in its column's form.
_LaidRow = dict[str, TableCell]

#: A column a reader lays out beyond its source's fixed ones: its key and its header.
_Laid = list[tuple[str, str]]

#: The prefix a wide table's measure column is keyed by, before the measure's key.
_MEASURE_COLUMN = "measure:"

#: The suffix an interval column is keyed by, after the key of the column whose figures it spells.
_INTERVAL_COLUMN = ":interval"

#: The interval column of a table of the pipeline's own changes, whose head names what it holds.
CHANGE_INTERVAL = f"change{_INTERVAL_COLUMN}"

#: The count a price per point's own unit (``usd_per_1k``) is per, which its column's head names.
_PRICE_PER = 1000


def _arm(context: ChartContext, arm: str) -> TableCell:
    if arm in context.look.arms:
        look = context.look.arm(arm)
        return TableCell(value=look.name, tag=look.tag, color=look.token)
    return TableCell(value=arm or None)


def _number(
    context: ChartContext, value: float | None, unit: str, interval: tuple[float, float] | None = None
) -> TableCell | ColumnMoney:
    """A figure no measure's form decides here, in its unit: money an amount its table writes
    (:meth:`~threetears.evals.analysis.report.forms.PageForms.money_columns`), any other at its unit's own precision."""
    if value is None:
        return TableCell(value=None)
    if is_money(unit):
        low, high = interval if interval is not None else (None, None)
        return ColumnMoney(value=value, low=low, high=high)
    return context.forms.unit_cell(value, unit, interval)


def _decided(
    context: ChartContext,
    key: str,
    kind: str | None,
    value: float,
    interval: tuple[float, float] | None,
    *,
    change: bool,
) -> tuple[TableCell, TableCell | None] | None:
    """A measure's figure and its interval as the page's forms print them, each a cell of its decided text, where the
    forms decide the measure's digits (number policy, rule 1: one precision on the whole page); None for money, which
    its column's one form spells, and for a figure of a measure the page states no form of. ``value`` and ``interval``
    are as the input holds them."""
    forms = context.forms
    try:
        form = forms.measure(key, kind=kind)
    except KeyError:
        # NOSILENT: a figure of a measure the page's forms hold no form of keeps its column's number rule.
        return None
    if form.places is None:
        return None
    said = forms.change(key, value, kind=kind) if change else forms.level(key, value, kind=kind)
    cell = forms.of_measure(TableCell(value=said.text), measure=key, kind=form.kind)
    if interval is None:
        return cell, None
    ends = forms.interval(key, interval[0], interval[1], kind=kind, change=change)
    return cell, forms.of_measure(TableCell(value=ends.text), measure=key, kind=form.kind)


def _words(value: str | None) -> TableCell:
    return TableCell(value=value or None)


def _luck_cells(luck: ChangeLuck | None, otherwise: str | None = None, *, withheld: str | None = None) -> _LaidRow:
    """A change's two luck cells: how often luck alone would do it, and what it comes to, in a pill coloured by its band
    and direction. Where the input holds no luck the first says it was not measured (and why, where it
    was ``withheld``: ``Contrast.luck_withheld``), and the second says ``otherwise``,
    the strict test's own answer (an undecided one as :data:`~threetears.evals.analysis.report.luck_words.UNDECIDED`,
    the cell before it saying what is missing); a row that says neither (``otherwise`` None) leaves both empty. One nothing
    is claimed of says that it is not judged."""
    if luck is not None:
        status = luck_status(luck.better, coloured=luck.coloured)
        return {"luck": _words(luck.figure), "so": TableCell(value=luck.said, status=status)}
    if otherwise is None:
        return {"luck": TableCell(value=None), "so": TableCell(value=None)}
    if (held := not_judged(withheld)) is not None:
        return {"luck": _words(held.short), "so": _words(held.head)}
    said = UNDECIDED if otherwise == UNDECIDED_NO_LUCK else humanize("dimension", otherwise)
    return {"luck": _words(LUCK_UNKNOWN if withheld is None else LUCK_WITHHELD[withheld].short), "so": _words(said)}


def _kept_arms(context: ChartContext, held: Iterator[str]) -> list[str]:
    allowed = set(context.query.arms) or set(context.look.arms)
    return context.arm_order(arm for arm in held if arm in allowed)


def _figure_cell(
    context: ChartContext, key: str, stat: Stat | None, drawn: Quantity, arm: str = ""
) -> tuple[TableCell | ColumnMoney, TableCell | None, str]:
    """A figure's cell, drawn as its column's quantity (``drawn``: every figure the column holds, so its money reads in
    one form), and its measure's name as the table writes it (per 1,000 replies for money per reply drawn so); an
    arm's overall figure carries the interval code computes where the table's level is computed here. A measure the
    page's forms decide prints its decided text, its interval in a cell of its own; money stays a number, which its
    column's one form spells."""
    report_input = context.report_input
    # The column's head names what its money is drawn per, replacing the label's own count (the one owner's words).
    name = money_words(report_input, key, drawn)
    read = stat_value(report_input, key, stat) if stat is not None else None
    if stat is None or read is None:
        return TableCell(value=None), None, name
    if read[1] != "mean":
        interval = None
    else:
        interval = figure_interval(context, key, arm, stat) if arm else stat_interval(stat)
    kind = figure_kind(context, key)
    if drawn.unit != MONEY and (decided := _decided(context, key, kind, read[0], interval, change=False)):
        return decided[0], decided[1], name
    shown = (interval[0] * drawn.factor, interval[1] * drawn.factor) if interval is not None else None
    return _number(context, read[0] * drawn.factor, drawn.unit, shown), None, name


def _column_quantity(context: ChartContext, key: str, stats: Iterable[Stat | None]) -> Quantity:
    """How one measure's column is drawn: from every figure its cells read, with everything else the page prints of the
    measure, so its money reads on one scale here and there."""
    reads = [stat_value(context.report_input, key, stat) for stat in stats if stat is not None]
    held = money_set(context.report_input, key)
    figures = [*(read[0] for read in reads if read is not None), *held.amounts]
    return quantity_of(figure_unit(context.report_input, key), figures, beside=held.beside)


def _readings(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    by_arm = {row.arm: row.item for row in context.rows() if isinstance(row.item, Reading)}
    aspect = query_aspect(context.query.aspect, context.report_input)
    if aspect is None:
        return
    forms, ranged = context.forms, _ranged(_change_lucks(context))
    for arm in context.arm_order(by_arm):
        reading = by_arm[arm]
        luck = reading_luck(context.report_input, aspect.id, reading)
        interval = (luck.range if luck is not None else None) if ranged else reading.within_interval
        # A reading is the pass rate's change, in points already, which the page's forms print at the pass rate's
        # one precision, as every other surface of the page does.
        drawn = forms.chart_quantity("points", change=True, measure=TRIAL_PASS_NAME, kind="trial")
        said = forms.chart_note(float(reading.change), drawn, measure=TRIAL_PASS_NAME, kind="trial")
        row: _Row = {"arm": _arm(context, arm), "change": TableCell(value=said.text)}
        if interval is not None:
            ends = forms.chart_interval(
                float(interval[0]), float(interval[1]), drawn, measure=TRIAL_PASS_NAME, kind="trial"
            )
            row[CHANGE_INTERVAL] = TableCell(value=ends.text)
        row.update(_luck_cells(luck, reading_said(context.report_input, aspect.id, reading)))
        yield row


def _contrasts(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    report_input = context.report_input
    contrasts = [row.item for row in context.rows() if isinstance(row.item, Contrast)]
    ranged = _ranged(_change_lucks(context))
    for group in contrast_groups(context, contrasts):
        key = group.key
        units = {arm: figure_unit(report_input, key, kind=contrast.kind) for arm, contrast in group.by_arm.items()}
        # Each unit's changes on the ruler of the amounts they compare (the measure's means, by the one owner of
        # money's scale), in the changes' own form capped by their widest interval (#993).
        drawn_as = {
            unit: _changes_drawn(report_input, key, unit)
            for unit in set(units.values())
        }
        for arm in context.arm_order(group.by_arm):
            contrast = group.by_arm[arm]
            luck = contrast_luck(report_input, contrast)
            came_to = _luck_cells(
                luck, contrast_said(report_input, contrast), withheld=contrast.luck_withheld
            )
            drawn = drawn_as[units[arm]]
            change_said = printed_change(report_input, contrast)
            interval = (luck.range if luck is not None else None) if ranged else contrast.interval
            decided = (
                _decided(
                    context,
                    key,
                    contrast.kind,
                    change_said,
                    (float(interval[0]), float(interval[1])) if interval is not None else None,
                    change=True,
                )
                if drawn.unit != MONEY and change_said is not None
                else None
            )
            if decided is not None:
                change, ends = decided
                yield {
                    "arm": _arm(context, arm),
                    "measure": _words(contrast_words(report_input, contrast, group.aspect if group.split else None)),
                    "change": change,
                    **({CHANGE_INTERVAL: ends} if ends is not None else {}),
                    **came_to,
                }
                continue
            yield {
                "arm": _arm(context, arm),
                "measure": _words(
                    contrast_words(report_input, contrast, group.aspect if group.split else None).replace(
                        measure_words(report_input, key), money_words(report_input, key, drawn)
                    )
                ),
                "change": _number(
                    context,
                    change_said * drawn.factor if change_said is not None else None,
                    drawn.unit,
                    (float(interval[0]) * drawn.factor, float(interval[1]) * drawn.factor)
                    if interval is not None and change_said is not None
                    else None,
                ),
                **came_to,
            }


def _changes_drawn(report_input: ReportInput, key: str, unit: str) -> Quantity:
    """How a measure's contrasts are drawn: on the ruler of the costs they are between (everything the page prints
    of the measure, by the one owner of money's scale); any other unit's change quantity as it is."""
    held = money_set(report_input, key)
    amounts = quantity_of(unit, held.amounts, beside=held.beside)
    return in_change_form(amounts) if amounts.unit == MONEY else quantity(unit, change=True)


def _wide(
    context: ChartContext, places: list[tuple[_Row, dict[str, Stat]]], laid: _Laid, arms: list[str] | None = None
) -> Iterator[_Row]:
    """Each place's row (its own cells, then a cell per measure it holds a figure on, a dash where it holds none),
    each measure's column added to ``laid`` once, in the order the places first hold it; ``arms`` names the arm each
    place is, where it is an arm's overall figures."""
    keys = list(dict.fromkeys(key for _, figures in places for key in figures))
    columns = {key: _column_quantity(context, key, (figures.get(key) for _, figures in places)) for key in keys}
    named: dict[str, str] = {}
    built: list[_Row] = []
    for index, (own, figures) in enumerate(places):
        row = dict(own)
        for key in keys:
            arm = arms[index] if arms is not None else ""
            cell, interval, name = _figure_cell(context, key, figures.get(key), columns[key], arm)
            named.setdefault(key, name)
            row[f"{_MEASURE_COLUMN}{key}"] = cell
            if interval is not None:
                row[f"{_MEASURE_COLUMN}{key}{_INTERVAL_COLUMN}"] = interval
        built.append(row)
    laid += [(f"{_MEASURE_COLUMN}{key}", named[key]) for key in keys]
    yield from built


def _figures(context: ChartContext, laid: _Laid) -> Iterator[_Row]:
    rows = context.rows()
    figures = {(row.key, row.arm): row.item for row in rows if isinstance(row.item, Stat)}
    arms = context.arm_order(arm for (_, arm) in figures)
    places: list[tuple[_Row, dict[str, Stat]]] = [
        ({"arm": _arm(context, arm)}, {key: stat for (key, on), stat in figures.items() if on == arm}) for arm in arms
    ]
    yield from _wide(context, places, laid, arms)


def _board_where(context: ChartContext) -> str:
    """The figure keys' aspect prefix for the scoreboard the query's rows read
    (:func:`~threetears.evals.analysis.report.rows.query_rows`): the named aspect's where it holds a scoreboard of its
    own, else the input's (no prefix)."""
    aspect = query_aspect(context.query.aspect, context.report_input) if context.query.aspect else None
    return f"aspects.{aspect.id}." if aspect is not None and aspect.scoreboard is not None else ""


def _board_value(context: ChartContext, arm: str, held: object) -> CellValue:
    """One scoreboard figure's cell value: a count, a count by cause as its total, an arm's calls answered and
    unanswered in words (#1250: its roles' records hold no one number, so they are never summed), else None."""
    if isinstance(held, int | float):
        return held
    if not isinstance(held, dict):
        return None
    counts = list(held.values())
    whole = [count for count in counts if isinstance(count, int)]
    if len(whole) == len(counts):
        return sum(whole)
    if all(isinstance(count, Unanswered) for count in counts):
        return unanswered_calls_said(arm, context.report_input, context.forms, _board_where(context))
    return None


def _scoreboard(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    report_input = context.report_input
    boards = {row.arm: row.item for row in context.rows() if isinstance(row.item, ScoreboardRow)}
    keys = list(context.query.measures) or list(SCOREBOARD_NAMES)
    # Each figure drawn from every arm's, so an arm's cost reads per the count the others' do.
    held = {key: {arm: _board_value(context, arm, getattr(boards[arm], key, None)) for arm in boards} for key in keys}
    drawn = {
        key: context.forms.chart_quantity_of(
            figure_unit(report_input, key, source="scoreboard"),
            [float(value) for value in values.values() if isinstance(value, int | float)],
            measure=key,
            kind=figure_kind(context, key),
        )
        for key, values in held.items()
    }
    aspect = context.query.aspect or None
    for arm in context.arm_order(boards):
        for key in keys:
            value = held[key][arm]
            if value is None and not context.query.measures:
                continue
            cell: TableCell | ColumnMoney = context.forms.count_cell(value)
            if drawn[key].unit == MONEY and isinstance(value, int | float):
                # A cost read off part of an arm's calls is a smaller one, so it says so, as every surface of it does.
                flag = priced_in_part(report_input, arm, aspect)
                cell = ColumnMoney(value=value * drawn[key].factor, flag=flag)
            yield {
                "arm": _arm(context, arm),
                "figure": _words(scoreboard_words(report_input, key, drawn[key])),
                "value": cell,
            }


def _floors(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    points = quantity("points", change=True)
    for row in context.rows():
        floor = row.item
        assert isinstance(floor, FloorRead)
        yield {
            "floor": _words(humanize("dimension", floor.floor)),
            "arm": _arm(context, floor.arm),
            "status": _words(floor.status),
            "worst_drop": _number(
                context, float(floor.worst_drop) if floor.worst_drop is not None else None, points.unit
            ),
            "margin": _number(context, float(floor.margin) if floor.margin is not None else None, points.unit),
        }


def _slices(context: ChartContext, laid: _Laid) -> Iterator[_Row]:
    slices = [row.item for row in context.rows() if isinstance(row.item, Stratum | Task)]
    named = set(context.query.measures)
    places: list[tuple[_Row, dict[str, Stat]]] = [
        (
            {"slice": _words(slice_name(context, item)), "arm": _arm(context, arm)},
            {key: stat for key, stat in item.per_arm[arm].items() if not named or key in named},
        )
        for item in slices
        for arm in _kept_arms(context, iter(item.per_arm))
    ]
    yield from _wide(context, [place for place in places if place[1]], laid)


def _examples(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    for row in context.rows():
        example = row.item
        assert isinstance(example, Example)
        yield {
            "trial": _words(example.trial),
            "case": _words(example.case),
            "stratum": _words(
                context.look.reader("stratum", example.stratum, aspect=example.aspect) if example.stratum else None
            ),
            "arm": _arm(context, example.arm or ""),
            "outcome": _words(example.outcome),
            "reason": _words(example.reason),
        }


def _level_names(context: ChartContext) -> dict[str, str]:
    matrix = context.report_input.target_matrix
    factors = [*context.report_input.factors, *((matrix.rows, matrix.columns) if matrix is not None else ())]
    return {level.id: level.name for factor in factors for level in factor.levels if level.name}


def _cells(context: ChartContext, laid: _Laid) -> Iterator[_Row]:
    names = _level_names(context)
    named = set(context.query.measures)
    places: list[tuple[_Row, dict[str, Stat]]] = []
    for row in context.rows():
        cell = row.item
        assert isinstance(cell, Cell)
        place = CELL_TEMPLATE.format(row=names.get(cell.row, cell.row), column=names.get(cell.column, cell.column))
        places += [
            (
                {"cell": _words(place), "arm": _arm(context, arm), "cases": context.forms.count_cell(cell.n_cases)},
                {key: stat for key, stat in cell.per_arm[arm].items() if not named or key in named},
            )
            for arm in _kept_arms(context, iter(cell.per_arm))
        ]
    yield from _wide(context, [place for place in places if place[1]], laid)


def _axis_names(context: ChartContext) -> dict[str, str]:
    """Each declared factor's (or target-matrix axis's) reader name, by id."""
    matrix = context.report_input.target_matrix
    factors = [*context.report_input.factors, *((matrix.rows, matrix.columns) if matrix is not None else ())]
    return {factor.id: factor.name for factor in factors if factor.name}


def _confusion(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    names = _level_names(context)
    axes = _axis_names(context)
    for row in context.rows():
        table = row.item
        assert isinstance(table, ConfusionTable)
        unit = "%" if table.unit == "row_percent" else ""
        for arm in _kept_arms(context, iter(table.per_arm)):
            for expected, shares in zip(table.labels, table.per_arm[arm], strict=True):
                for predicted, share in zip(table.labels, shares, strict=True):
                    yield {
                        "axis": _words(axes.get(row.key) or humanize("dimension", row.key)),
                        "arm": _arm(context, arm),
                        "expected": _words(names.get(expected, expected)),
                        "predicted": _words(names.get(predicted, predicted)),
                        "value": _number(context, float(share), unit),
                    }


def _human_pref(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    for row in context.rows():
        preference = row.item
        assert isinstance(preference, PreferenceRow)
        yield {
            "slice": _words(preference.name or preference.id),
            "prefers_control": _number(context, float(preference.prefers_control), "%", row.interval),
        }


def _bar_reads(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    reads = [row.item for row in context.rows() if isinstance(row.item, BarRead)]
    by_measure = {
        measure: quantity_of(
            figure_unit(context.report_input, measure),
            [
                float(number)
                for read in reads
                if read.measure == measure
                for number in (read.value, read.bar)
                if number is not None
            ],
            beside=[
                float(end) for read in reads if read.measure == measure and read.interval is not None for end in read.interval
            ],
        )
        for measure in dict.fromkeys(read.measure for read in reads)
    }
    for read in reads:
        drawn = by_measure[read.measure]
        interval = read.interval
        yield {
            "aspect": _words(context.look.reader("aspect", read.aspect)),
            "measure": _words(money_words(context.report_input, read.measure, drawn)),
            "arm": _arm(context, read.arm),
            "value": _number(
                context,
                float(read.value) * drawn.factor if read.value is not None else None,
                drawn.unit,
                (float(interval[0]) * drawn.factor, float(interval[1]) * drawn.factor)
                if interval is not None
                else None,
            ),
            "bar": _number(context, float(read.bar) * drawn.factor, drawn.unit),
            "status": _words(read.status),
        }


def _read(figure: CitedFigure | None) -> TableCell:
    """A cited figure's cell: the figure as its key reads it, so the table prints what prose citing the key does."""
    return TableCell(value=figure.reads if figure is not None else None)


def _likely(context: ChartContext, luck: ChangeLuck | None, key: str) -> _LaidRow | None:
    """An analysed row's interval and level cells where the input holds its gap's likely range, which agrees with the
    luck beside it, and what that range is in the level's; None where it holds none and the row prints the analysis's
    own."""
    if luck is None or luck.range is None:
        return None
    ends = context.forms.interval(key, *luck.range, kind=figure_kind(context, key), change=True)
    return {"interval": _words(ends.text), "level": _words(likely_range_head([luck.adjusted]))}


def _compare(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    for row in context.rows():
        item = row.item
        assert isinstance(item, ComparisonRow)
        luck = _compared_luck(context, item, row.key)
        likely = _likely(context, luck, row.key)
        yield {
            "place": _words(str(item.name.value) if item.name is not None else OVERALL_WORD),
            "first": _read(item.first),
            "second": _read(item.second),
            "difference": _read(item.difference),
            **(likely or {"interval": _read(item.interval), "level": _read(item.level)}),
            **_luck_cells(luck),
            "basis": _words(None if likely else compare_basis(context, item, row.key) or None),
        }


def _compared_luck(context: ChartContext, row: ComparisonRow, key: str) -> ChangeLuck | None:
    """The luck of a compare row's difference: held only overall, where the row's two arms are a contrast's."""
    if row.where != OVERALL or not isinstance(row.difference.value, float):
        return None
    first, second = context.query.arms
    return change_luck(context.report_input, first, second, key, row.difference.value)


def _effect_luck(context: ChartContext, row: EffectRow, key: str) -> ChangeLuck | None:
    """The luck of a setting's effect: held only overall, where one of the two arms it is moved between is the
    control."""
    effect = row.figures[0].value
    if lever_place(context.query, context.report_input) is not None or not isinstance(effect, float):
        return None
    start, end = lever_arms(row, context.report_input)
    return change_luck(context.report_input, end, start, key, effect)


def _settle(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    for row in context.rows():
        item = row.item
        assert isinstance(item, SettleRow)
        yield {
            "arm": _arm(context, row.arm),
            "against": _words(settle_label(context, item)),
            **_sizes(item),
        }


def _sizes(row: SettleRow) -> _Row:
    """A settle row's rerun sizes: the size at which four runs in five settle it, as a page prints its interval
    (two-sided), then the same one-sided where the row has a two-sided size apart from it (against a line; a size
    between arms is two-sided already); each figure as its key reads it, with what it counts beside it (distinct cases,
    or, where a figure states no cases, the trials or observations its count is). The half-the-time sizes and how often
    a run of today's size reads the other side are the analysis's to cite, not the table's: a rerun is sized four in
    five, and a column a reader must be warned off is a column the table leaves out.
    """
    counted = CASES_WORD if row.cases else str(row.count_of[0].value) if row.count_of else None

    def size(figure: CitedFigure | None) -> TableCell:
        if figure is None:
            # An estimate exactly on its line has no size that settles it there: the cell says so, never a bare dash.
            return _words(SETTLE_NO_SIZE) if row.settles == "on_the_line" else TableCell(value=None)
        return TableCell(value=f"{figure.reads} {counted}" if counted else figure.reads)

    two_sided = row.cases_needed_two_sided_80
    return {
        "needed": size(two_sided if two_sided is not None else row.cases_needed_80),
        # A row against a criterion's line has both sizes (one on its line, neither); a row between arms has its
        # two-sided one, and so has a reading against a margin or a floor, which no page reads one-sided.
        "needed_one_sided": size(row.cases_needed_80)
        if (two_sided is not None or row.settles == "on_the_line") and not row.against.startswith(_READ_TWO_SIDED)
        else TableCell(value=None),
    }


#: How a settle row against a margin or a floor names its line: a reading's claim, read two-sided alone.
_READ_TWO_SIDED = ("margin:", "floor:")


def _levers(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    for row in context.rows():
        item = row.item
        assert isinstance(item, EffectRow | InteractionRow)
        luck = _effect_luck(context, item, row.key) if isinstance(item, EffectRow) else None
        by_field = {figure.key.rpartition(".")[2]: figure for figure in item.figures}
        if isinstance(item, EffectRow):
            start, end = lever_arms(item, context.report_input)
            moved = PRICE_STEP_TEMPLATE.format(first=_arm(context, start).text, second=_arm(context, end).text)
            what = lever_reader_name(item.setting, context.report_input.lever_names)
        else:
            # The second move's effect less the first's, each move named as the chart names it, so two interactions
            # between the same two contexts read apart by their moves.
            moved, _group = lever_label(context, item)
            names = context.report_input.lever_names
            what = f"{lever_reader_name(item.setting, names)} × {lever_reader_name(item.across, names)}"
        yield {
            "setting": _words(what),
            "move": _words(moved),
            "difference": _read(item.figures[0]),
            **(
                _likely(context, luck, row.key)
                or {"interval": _read(by_field.get("interval")), "level": _read(by_field.get("level"))}
            ),
            **_luck_cells(luck),
            "verdict": _words(item.verdict if isinstance(item, InteractionRow) else None),
        }


def _prices_ruler(context: ChartContext) -> tuple[MoneyRuler | None, int]:
    """How a prices table's prices are drawn, by the page's forms over every price and open end it holds (the one owner
    of money's scale): a month's price (a total) never scaled, a price per point per 1,000 moved per 1,000,000 where
    cents say too little of one. The ruler, None for a table that holds no price, and the count a price's own unit is per (0
    for a month's, 1,000 for a price per point), which its head's words replace."""
    steps = [(row.item, row.interval) for row in context.rows() if isinstance(row.item, PriceStep)]
    own = 0 if any(step.monthly for step, _ in steps) else _PRICE_PER
    amounts = [
        value
        for step, interval in steps
        for value in (step.value, *((step.open_from,) if step.open_from is not None else ()))
    ]
    if not amounts:
        return None, own
    ends = [end for _, interval in steps for end in interval or ()]
    return context.forms.money_ruler_of(amounts, per=own, start=own, beside=ends), own


def _prices(context: ChartContext, _laid: _Laid) -> Iterator[_Row]:
    steps = [(row.item, row.interval) for row in context.rows() if isinstance(row.item, PriceStep)]
    ruler, _own = _prices_ruler(context)
    if ruler is None:
        return

    def dollars(value: float) -> float:
        return value * ruler.scale

    def name(arm: str) -> str:
        return context.look.arm(arm).name if arm in context.look.arms else arm

    for step, interval in steps:
        ends = (dollars(interval[0]), dollars(interval[1])) if interval is not None else None
        row: _Row = {
            "step": _words(PRICE_STEP_TEMPLATE.format(first=name(step.first), second=name(step.second))),
            "per_point": context.forms.money_cell(dollars(step.value), ends),
        }
        if step.open_from is not None and context.level:
            # An interval open above has one end, which no cell's two ends hold: its interval cell is laid out here.
            low = context.forms.money_in(dollars(step.open_from)).text
            row[f"per_point{_INTERVAL_COLUMN}"] = _words(OPEN_ABOVE.format(low=low))
        yield row


def _cost_sources(context: ChartContext, laid: _Laid) -> Iterator[_Row]:
    """cost_sources: a row per source and arm, each figure as the bars print it; no aspect's column where one is read."""
    parts = cost_parts(context)
    per = per_count(cost_basis(context.report_input).noun, 1000)
    laid += [("cost", f"{TABLE_HEADERS['cost']} {per}")]
    if any(part.change for part in parts):
        laid += [("cost_change", TABLE_HEADERS["change"]), ("gap_share", TABLE_HEADERS["gap_share"])]
        laid += [("cost_luck", TABLE_HEADERS["luck"])]
    several = len({part.aspect for part in parts}) > 1
    for part in parts:
        yield {
            "cost_source": _words(part.source),
            "aspect": _words(part.aspect if several else None),
            "arm": _arm(context, part.arm),
            "cost": _words(part.said),
            "cost_change": _words(part.change),
            "gap_share": _words(part.share),
            "cost_luck": _words(part.luck),
        }


#: Each source's rows, and its columns in order: its fixed ones, with the measure columns its reader lays out (a wide
#: table's) where :data:`_MEASURE_COLUMN` stands.
_SOURCES: dict[str, tuple[Callable[[ChartContext, _Laid], Iterator[_Row]], tuple[str, ...]]] = {
    "readings": (_readings, ("arm", "change", "luck", "so")),
    "contrasts": (_contrasts, ("arm", "measure", "change", "luck", "so")),
    "measures": (_figures, ("arm", _MEASURE_COLUMN)),
    "judged": (_figures, ("arm", _MEASURE_COLUMN)),
    "configs": (_figures, ("arm", _MEASURE_COLUMN)),
    "scoreboard": (_scoreboard, ("arm", "figure", "value")),
    "floors": (_floors, ("floor", "arm", "status", "worst_drop", "margin")),
    "strata": (_slices, ("slice", "arm", _MEASURE_COLUMN)),
    "tasks": (_slices, ("slice", "arm", _MEASURE_COLUMN)),
    "examples": (_examples, ("trial", "case", "stratum", "arm", "outcome", "reason")),
    "cells": (_cells, ("cell", "arm", _MEASURE_COLUMN, "cases")),
    "confusion": (_confusion, ("axis", "arm", "expected", "predicted", "value")),
    "human_pref": (_human_pref, ("slice", "prefers_control")),
    "prices": (_prices, ("step", "per_point")),
    "bar_reads": (_bar_reads, ("aspect", "measure", "arm", "value", "bar", "status")),
    "compare": (_compare, ("place", "first", "second", "difference", "interval", "level", "luck", "so", "basis")),
    "settle": (_settle, ("arm", "against", "needed", "needed_one_sided")),
    "levers": (_levers, ("setting", "move", "difference", "interval", "level", "luck", "so", "verdict")),
    "cost_sources": (_cost_sources, ("cost_source", "aspect", "arm", _MEASURE_COLUMN)),
}


def _interval_text(context: ChartContext, cell: TableCell) -> TableCell:
    """A figure's interval as its own cell, its two ends as the figure's cell decided them, the unit once; a dash where
    it carries none."""
    if cell.low is None or cell.high is None:
        return TableCell(value=None)
    return TableCell(value=context.forms.interval_alone(cell).text)


def _with_intervals(
    context: ChartContext, columns: list[TableColumn], rows: list[_LaidRow], header: str
) -> tuple[list[TableColumn], list[_LaidRow]]:
    """The columns, each one whose figures carry an interval followed by its interval column, and the rows with it: a
    row's own interval cell where its reader laid one out (an interval open above, which no cell's two ends hold),
    else its figure's two ends."""
    laid: list[TableColumn] = []
    spelled: list[str] = []
    for column in columns:
        laid.append(column)
        own = f"{column.key}{_INTERVAL_COLUMN}"
        if any(row[column.key].low is not None or own in row for row in rows if column.key in row):
            key = f"{column.key}{_INTERVAL_COLUMN}"
            laid.append(TableColumn(key=key, header=header))
            spelled.append(column.key)
    filled = [
        {
            **row,
            **{
                f"{key}{_INTERVAL_COLUMN}": row.get(f"{key}{_INTERVAL_COLUMN}")
                or (_interval_text(context, row[key]) if key in row else TableCell(value=None))
                for key in spelled
            },
        }
        for row in rows
    ]
    return laid, [{column.key: row[column.key] for column in laid if column.key in row} for row in filled]


#: The sources whose rows an analysis computes, each figure printed as its key reads it (compare, settle, levers).
_AS_KEYED = frozenset({"compare", "settle", "levers"})


def _filled(
    columns: list[TableColumn], rows: list[_LaidRow], *, keep: set[str]
) -> tuple[list[TableColumn], list[_LaidRow]]:
    """The columns some row fills (a value that is not absent), the first, the row's label, and those in ``keep`` (the
    measures a query names) always among them; the rows with only those (this module's columns no row fills)."""
    kept = [
        column
        for at, column in enumerate(columns)
        if at == 0 or column.key in keep or any(row[column.key].value is not None for row in rows if column.key in row)
    ]
    return kept, [{column.key: row[column.key] for column in kept if column.key in row} for row in rows]


def _change_lucks(context: ChartContext) -> list[ChangeLuck]:
    """The luck of each of the pipeline's own changes a table lists, where the input holds one."""
    read = query_aspect(context.query.aspect, context.report_input)
    lucks: list[ChangeLuck | None] = []
    for row in context.rows():
        if isinstance(row.item, Contrast):
            lucks.append(contrast_luck(context.report_input, row.item))
        elif isinstance(row.item, Reading) and read is not None:
            lucks.append(reading_luck(context.report_input, read.id, row.item))
    return [luck for luck in lucks if luck is not None]


def _ranged(lucks: Sequence[ChangeLuck]) -> list[int | None]:
    """How many comparisons each likely range a table of changes prints is adjusted for, as a chart of them draws them:
    wherever the input holds one for a change it lists; empty for none. A change with none then has a dash, never the
    stricter interval under the same head."""
    return [luck.adjusted for luck in lucks if luck.range is not None]


def _table(context: ChartContext) -> Drawn:
    reader, keys = _SOURCES[context.query.source]
    measured: _Laid = []
    rows = list(reader(context, measured))
    if not rows:
        raise context.refuse("it selects no row to lay out")
    columns: list[TableColumn] = []
    for key in keys:
        if key == _MEASURE_COLUMN:
            columns += [TableColumn(key=on, header=header) for on, header in measured]
        else:
            header = TABLE_HEADERS[key]
            if key == "per_point" and context.query.source == "prices":
                # The prices' head names what they are drawn per where the ruler moved (the one owner's words).
                ruler, own = _prices_ruler(context)
                if ruler is not None:
                    header = ruler.label(header, cost_basis(context.report_input).noun, own)
            columns.append(TableColumn(key=key, header=header))
    # Each money column's head names the count it is drawn per, so no amount carries the mark beside it.
    report_input = context.report_input
    money = context.forms.money_columns(rows)
    # Every rate prints its measure's decided text, so no column respells it: a table of what an analysis computes
    # prints each figure as its key reads it (this module's docstring), and every other is recorded as it prints.
    laid = money if context.query.source in _AS_KEYED else context.forms.as_printed(money, bare=bare_columns(columns))
    changes = context.query.source in ("contrasts", "readings")
    lucks = _change_lucks(context) if changes else []
    ranged = _ranged(lucks)
    strict = strict_ranges(context, None, called=bool(lucks)) if changes and not ranged and context.level else None
    headed = (
        likely_range_head(ranged)
        if ranged
        else strict.name
        if strict is not None
        else INTERVAL_HEADER.format(level=context.spec.level).strip()
    )
    columns, filled = _with_intervals(context, columns, laid, label_case(headed))
    columns, filled = _filled(columns, filled, keep={on for on, _header in measured})
    notes = (
        price_notes(context)
        if context.query.source == "prices"
        else settle_notes(context)
        if context.query.source == "settle"
        else narrow_notes(context)
        if context.query.source == "compare"
        else cost_source_notes(context)
        if context.query.source == "cost_sources"
        else computed_notes(context)
    )
    table = TableBlock(
        section=WRITER_SECTION,
        name=context.query.source,
        title=context.title,
        columns=columns,
        rows=filled,
        order=TABLE_ORDER,
        total_rows=len(filled),
    )
    return Drawn(table, notes, strict.read if strict is not None else ())


#: The kinds this module resolves.
RESOLVERS: dict[str, KindResolver] = {"table": _table}
