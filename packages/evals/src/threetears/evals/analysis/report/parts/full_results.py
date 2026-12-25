"""The Full results tables (GENERATOR §2.11): each a table block of the input's figures.

Each table's rows are in the input's order, and every arm a column or a row in the input's order:

====================  ============================================================================================
table                 rows and cells
====================  ============================================================================================
``arms_by_measure``   an arm per row, its chip first: its pass rate (passes over usable trials beside it), its mean
                      on each judged dimension, its figure on each measure (its mean, else the statistic a
                      criterion on it reads, which the cell names), and, where no measure states a cost, its cost
                      per 1,000 (of what it counts) by the package's one cost rule
``contrasts``         a corrected comparison per row: the candidate, the measure (and the aspect, where the
                      comparisons span several), the change, how often luck alone would do it and what that comes to
                      as a pill, then the interval it is called on, its level and the adjusted p, and the confounds
                      named on it; where no comparison holds a luck figure, its verdict as the pill
``exploratory``       every other comparison with the control, the same way
``strata``            a slice per row and measure: every stratum, then, as its own table, every task, each with its
                      cases and every arm's figure on each measure the slice holds
``gate_matrix_full``  each gate and guardrail at each place it is read (overall, a task, a cell) per row, its line,
                      and every arm's status there as a pill, its figure beside it
``configs``           an arm per row: its level of each factor
``cells``             a target-matrix cell per row and measure: its cases and every arm's figure
====================  ============================================================================================

**More than one aspect.** Where more than one aspect holds a figure, every arm by measure is a row per aspect and arm,
grouped by aspect in the input's order, the aspect named in its own column and every figure that aspect's own (a
measure's ``per_arm`` on the lead aspect, its ``by_aspect`` entry on another; a dash where the aspect did not read it).

**A page lays a table out to be looked things up in** (:func:`laid_out`), the HTML page and the Markdown alike. Every arm
by measure is a table per aspect, the pass rate first and then the measure whose gap luck is least likely to explain,
what the cost is made of under it and what measures the test itself last, turned a figure per row and an arm per column
where the arms are fewer than the figures; the arms table is turned the same way. The comparisons the question was
decided on are a table per aspect; every other is listed by arm, what favours it, what is against it, then, folded, what
could be chance, the least likely by luck first throughout. What each is called sits in a fold of its own at each
comparisons table's end. Rows that say one thing are said in one line: the measures at zero, or alike, in every arm, the
comparisons that show no change at all, and those never tested.
Nothing is left out. The tables themselves stay as built, an arm or a comparison a row in the input's order: the page's
text form, which the editor and a writer eval's judge read, lays them out as they are.

**Every table the input holds** (:func:`every_table`): a report document's full-results appendix. It is each table
above, in that order, where the input holds a row of it: every arm by measure always, the
rest as the input holds contrasts, strata or tasks, gates or guardrails, configurations and cells. Which tables print
is read off the input's rows alone.

**Numbers by the page's forms.** Every figure of a measure is stated in the one form the page decides for it
(:class:`~threetears.evals.analysis.report.forms.PageForms`, built once per page and handed in), asked by its measure
and its role: a rate as a percent, a change in points, money per reply per 1,000 replies, which the measure's name
then says. A figure the input does not hold is a dash.

**A status is said in words.** Every pill's text is its status (``Passes``, ``Regressed``), so Markdown and a screen
reader, which lose the colour, lose nothing.

**The gate matrix reads the gate check.** Each cell is
:func:`~threetears.evals.analysis.report.gates.gate_check` narrowed to the row's place, over the input with that row's
one criterion, so a cell's status is the one the options table, the survivors and every gate chart read: the matrix
is the gate check spelled out, never a second reading of it.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal

from threetears.evals.analysis.report.blocks import TableBlock, TableCell, TableColumn, bare_columns
from threetears.evals.analysis.report.charts import ChartStatus
from threetears.evals.analysis.report.cost_unit import priced_in_part
from threetears.evals.analysis.report.keys.cost_sources import COST_SOURCE_NAMES
from threetears.evals.analysis.report.keys.reads import (
    aspect_costs_per_thousand,
    cost_basis,
    cost_in_measure_unit,
    cost_ruler,
)
from threetears.evals.analysis.report.keys.luck import contrast_luck, printed_change, read_against
from threetears.evals.analysis.report.keys.names import arms_shown, input_check_name
from threetears.evals.analysis.report.keys.resolve import format_figure, held_figure, resolve
from threetears.evals.analysis.report.keys.vocabulary import looks_of
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.report.number_forms.printed import ColumnMoney, MeasureForm
from threetears.evals.analysis.report.luck_words import (
    LUCK_HEADER,
    LUCK_TAGS,
    LUCK_UNKNOWN,
    SO_HEADER,
    WITHIN_MARGIN,
    LuckBand,
    luck_band,
    not_judged,
)
from threetears.evals.analysis.report.parts import appendix_words as words
from threetears.evals.analysis.report.parts.appendix_words import counted, listed
from threetears.evals.analysis.report.parts.charting import measure_words, money_words, stat_value
from threetears.evals.analysis.report.parts.look import GATE_STATUS, PageLook, Quantity
from threetears.evals.analysis.report.parts.model import WRITER_SECTION, PageArmsKey
from threetears.evals.analysis.report.parts.tables import also_graded_cell, pass_rate_cell
from threetears.evals.analysis.report.words import given_name, label_case
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.analysis.report.parts.words import (
    ASPECTS_TABLE_ORDER,
    CONTRAST_VERDICT_WORDS,
    COST_HEADER,
    FULL_RESULTS_HEADERS,
    FULL_RESULTS_TITLES,
    GATE_UNKNOWN,
    GATE_WORDS,
    LINE_TEMPLATES,
    NO_FIGURE,
    NOT_RECORDED,
    OVERALL,
)
from threetears.evals.analysis.report.gates import GateCheck, gate_check
from threetears.evals.analysis.report.unit_once import interval_beside
from threetears.evals.analysis.report_input import (
    Aspect,
    Contrast,
    Criterion,
    Judged,
    Measure,
    PassRule,
    ReportInput,
    Stat,
)
from threetears.evals.analysis.report_margins import (
    aspect_board,
    criterion_figures,
    criterion_places,
    higher_is_better,
    on_aspect,
)
from threetears.evals.analysis.style import humanize, lever_reader_name, unread_trials_said

from threetears.evals.kernel.metrics import MEASURING_SPEND_MEASURES

__all__ = ["LaidTable", "arms_laid", "every_table", "laid_out"]


#: Each corrected comparison's verdict's pill: a separated gain or equivalence good, a regression bad, the rest
#: neutral.
_VERDICT_STATUS: dict[str, ChartStatus] = {"improved": "good", "equivalent": "good", "regressed": "bad"}

#: The criterion kinds the gate check reads.
_GATING = frozenset({"gate", "guardrail"})

#: A slice the strata, tasks and cells tables lay out: its reader name, its cases, each arm's figures by measure.
_Slice = tuple[str, int | None, Mapping[str, Mapping[str, Stat]]]

#: A Full results table's builder: the input, the page's look and its forms in; its tables out.
_TableBuilder = Callable[[ReportInput, PageLook, PageForms], list[TableBlock]]


def _table(
    name: str,
    columns: Sequence[TableColumn],
    rows: Sequence[Mapping[str, TableCell | ColumnMoney]],
    order: str,
    forms: PageForms,
) -> TableBlock:
    """A Full results table, its money written by the page's forms. Every column's head or row names the count its money
    is drawn per, so no amount carries a mark. Every other figure prints its measure's decided text, which no column
    respells; the page's forms record what each rate's and money cell prints."""
    money = forms.money_columns(rows)
    laid = forms.as_printed(money, bare=bare_columns(list(columns)), keep=(_LEVEL, "luck"))
    return TableBlock(
        section=WRITER_SECTION,
        name=name,
        title=_TITLES.get(name) or FULL_RESULTS_TITLES[name],
        columns=list(columns),
        rows=laid,
        order=order,
        total_rows=len(rows),
    )


#: The comparisons table's column holding each interval's level, and the exploratory comparisons' table.
_LEVEL = "level"
_EXPLORATORY = "exploratory"

#: The table stating each aspect's pass rule in words, which the page draws at the head of Method.
PASS_RULES = "pass_rules"

#: The table of the checks no pass is made of, each once over the campaign.
ALSO_GRADED = "also_graded"

#: The titles of the tables only a written page's appendix has.
_TITLES = {
    _EXPLORATORY: words.EXPLORATORY_TITLE,
    PASS_RULES: words.PASS_RULE_TITLE,
    ALSO_GRADED: words.ALSO_GRADED_TITLE,
}


def _column(key: str, header: str | None = None, *, higher: bool | None = None) -> TableColumn:
    """A column by its key, headed by its word unless given a head; ``higher`` says which way its measure is better."""
    return TableColumn(
        key=key,
        header=header or FULL_RESULTS_HEADERS[key],
        better=None if higher is None else "higher" if higher else "lower",
    )


def _figure_column(report_input: ReportInput, forms: PageForms, key: str, *, judged: bool = False) -> TableColumn:
    """The column of one measure's or judged dimension's figures, by its reader name, with which way it is better."""
    kind = "judged" if judged else None
    return _column(
        f"{kind or 'measure'}:{key}",
        _named(report_input, forms, key, kind=kind),
        higher=higher_is_better(report_input, key, kind=kind),
    )


#: The columns of what an arm's cost is made of, each keyed by its source, and the sources in their order.
_SOURCE = "cost_source:"
_SOURCES = tuple(source for source in COST_SOURCE_NAMES if source != "tools")


def _with_sources(
    report_input: ReportInput, forms: PageForms, columns: list[TableColumn], drawn: Callable[[float], float] | None
) -> tuple[list[TableColumn], Callable[[str | None, str], dict[str, TableCell | ColumnMoney]]]:
    """The columns with what the cost is made of after the cost's own, where the input holds it, and a reader of one
    arm's cells of them on one aspect. The cost's column is the measure's the page reads its cost from, else the
    page's own (``drawn`` puts a cost per 1,000 on its ruler); each source is in that column's unit and scale."""
    source = cost_basis(report_input).source
    measured = f"measure:{source}"
    at = next((at for at, column in enumerate(columns) if column.key in (measured, "cost_per_1k")), None)
    if not report_input.cost_sources or at is None:
        return columns, lambda aspect, arm: {}
    by_measure = columns[at].key == measured
    if by_measure and report_input.measures[source].unit not in _DOLLAR_UNITS:
        return columns, lambda aspect, arm: {}

    def amount(per_reply: float) -> float:
        if by_measure:
            return cost_in_measure_unit(report_input, source, per_reply * 1000) * forms.measure(source).factor
        return drawn(per_reply * 1000) if drawn is not None else per_reply * 1000

    lead = next((aspect.id for aspect in report_input.aspects if aspect.id in report_input.cost_sources), None)

    def cells(aspect: str | None, arm: str) -> dict[str, TableCell | ColumnMoney]:
        held = report_input.cost_sources.get(aspect or lead or "", {}).get(arm)
        read: dict[str, TableCell | ColumnMoney] = {}
        for name in _SOURCES:
            part = getattr(held, name) if held is not None else None
            read[f"{_SOURCE}{name}"] = (
                TableCell(value=None)
                if part is None or part.usd is None
                else ColumnMoney(
                    value=amount(float(part.usd)),
                    flag=words.AT_LEAST_THIS if part.unpriced else None,
                    measure=source,
                    kind="measure",
                )
            )
        return read

    added = [
        TableColumn(key=f"{_SOURCE}{name}", header=words.OF_WHICH.format(source=COST_SOURCE_NAMES[name]))
        for name in _SOURCES
    ]
    return [*columns[: at + 1], *added, *columns[at + 1 :]], cells


def _read_as(contrast: Contrast) -> Literal["decides", "lead"] | None:
    """What a comparison is to its campaign (``TableCell.read_as``)."""
    return "lead" if contrast.lead else "decides" if contrast.luck_over is not None else None


def _luck_by_figure(
    report_input: ReportInput,
) -> dict[tuple[str | None, str, str], tuple[float, Literal["decides", "lead"] | None]]:
    """Each comparison's luck and what it is to its campaign, by its aspect, its arm and the column of every arm by measure
    that holds its figure."""
    held: dict[tuple[str | None, str, str], tuple[float, Literal["decides", "lead"] | None]] = {}
    for contrast in report_input.every_contrast:
        if contrast.luck is None:
            continue
        judged = contrast.kind == "judged" or contrast.measure not in report_input.measures
        family = "judged" if judged else "measure"
        column = "pass_rate" if contrast.kind == "trial" else f"{family}:{contrast.measure}"
        held[contrast.aspect, contrast.arm, column] = float(contrast.luck), _read_as(contrast)
    return held


def _with_luck(
    table: TableBlock, report_input: ReportInput, places: Sequence[tuple[Collection[str | None], str]]
) -> TableBlock:
    """Every arm by measure with each figure's luck beside it (``TableCell.luck``), what a page orders its rows by.
    ``places`` is each row's aspect, by every id a comparison there may carry, and its arm."""
    held = _luck_by_figure(report_input)
    if not held:
        return table
    rows = []
    for (aspects, arm), row in zip(places, table.rows, strict=True):
        found = {key: held[aspect, arm, key] for key in row for aspect in aspects if (aspect, arm, key) in held}
        rows.append(
            {
                key: cell.model_copy(update={"luck": found[key][0], "read_as": found[key][1]}) if key in found else cell
                for key, cell in row.items()
            }
        )
    return table.model_copy(update={"rows": rows})


def _chip(look: PageLook, arm: str) -> TableCell:
    """An arm's cell, drawn as its chip; an arm the page has no look for, by its id."""
    if arm not in look.arms:
        return TableCell(value=arm)
    seen = look.arm(arm)
    return TableCell(value=seen.name, tag=seen.tag, color=seen.token)


def _arm_columns(report_input: ReportInput, look: PageLook) -> list[TableColumn]:
    """A column per arm, keyed ``arm:<id>`` and headed by its tag and name, in the input's order."""
    return [_column(f"arm:{arm.id}", look.arm(arm.id).label) for arm in report_input.arms if arm.id in look.arms]


def _levels(form: MeasureForm) -> Quantity:
    """How a measure's levels are drawn on this written page, as its form holds it."""
    if form.levels is None:
        raise ValueError(f"the measure {form.key!r} holds no written page's quantity")
    return form.levels


def _named(report_input: ReportInput, forms: PageForms, key: str, *, kind: str | None = None) -> str:
    """A measure's reader name, with the count its money is drawn per in it (the one owner of money's words: the
    label's own count replaced, never a second), as every chart names it, starting with a capital as every measure
    name does (:func:`~threetears.evals.analysis.report.parts.charting.measure_words`); a judged score with its
    scale (``Outcome (1–5)``), so its two decimals read on a scale a reader knows."""
    form = forms.measure(key, kind=kind)
    named = money_words(report_input, key, _levels(form), kind=kind)
    # A comparison that names its kind ``measure`` is never read as a score, whatever its measure's figures are.
    return f"{named} ({form.scale})" if form.scale and kind != "measure" else named


def _holds(report_input: ReportInput, key: str, stat: Stat | None) -> bool:
    """Whether a figure is one a cell states (:func:`_stated` prints it, never a dash)."""
    return stat is not None and stat_value(report_input, key, stat) is not None


def _stated(
    report_input: ReportInput,
    forms: PageForms,
    key: str,
    stat: Stat | None,
    *,
    kind: str | None = None,
    others: bool = False,
) -> TableCell | ColumnMoney:
    """One figure on a measure or judged dimension as a cell: its mean (else the statistic a criterion on it reads,
    named beside it) in the measure's form, the mean's and any other statistic's alike; a dash where the input holds none, which says the arm recorded none where ``others`` (another arm in
    the same place holds the figure) and the arm holds no entry at all: the control that made no delivery reads ``—
    (not recorded)`` beside a candidate's ``0 items``, two facts a bare dash and a zero would print as one."""
    read = stat_value(report_input, key, stat) if stat is not None else None
    if read is None:
        return TableCell(value=None, flag=NOT_RECORDED if stat is None and others else None)
    value, statistic = read
    form = forms.measure(key, kind=kind)
    flag = statistic if statistic != "mean" else None
    if form.reads_as == "money":
        # An amount, which its column's one money form spells (:func:`_table`), never a form of its own.
        return ColumnMoney(value=value * form.factor, flag=flag, measure=key, kind=form.kind)
    cell = TableCell(value=forms.level(key, value, kind=kind).text, flag=flag)
    # A figure of the measure, which the column rules record the cell under.
    return forms.of_measure(cell, measure=key, kind=form.kind)


# --- arms by measure -------------------------------------------------------------------------------------------------


def _cost(report_input: ReportInput, arm: str, forms: PageForms) -> TableCell | ColumnMoney:
    """The arm's cost by the package's one cost rule (the ``cost_per_1k`` figure), a number drawn per the count the
    column's head names (:func:`~threetears.evals.analysis.report.figure_keys.cost_ruler`), its priced share beside it
    where only part of its calls were priced: a figure of the cost's source, which the column rules record it under."""
    figure = held_figure(f"cost_per_1k.{arm}", report_input)
    if figure is None or not isinstance(figure.value, float):
        return TableCell(value=None)
    # The form is chosen over every arm's cost, a partly priced one's included, where the options table leaves that arm
    # out of its choice: this table prints the partly priced cost, its share beside it, and the options table prints
    # the share in its place, so each column's form fits the numbers it prints.
    return ColumnMoney(
        value=cost_ruler(report_input).drawn(figure.value),
        flag=priced_in_part(report_input, arm),
        measure=cost_basis(report_input).source,
        kind="measure",
    )


def _measure_cell(
    report_input: ReportInput,
    forms: PageForms,
    key: str,
    stat: Stat | None,
    *,
    arm: str,
    aspect: str | None,
    costs: Mapping[str, float],
    others: bool,
) -> TableCell | ColumnMoney:
    """One arm's figure on a measure. Where the measure is the one the page reads its cost from and holds none for the
    arm, the arm's cost is read by the page's one cost rule (``costs``, the cost per 1,000 the options table reads
    too), in the measure's own unit, so the arm states the cost the options table does, with its priced share beside it
    where only part of its calls were priced."""
    cell = _stated(report_input, forms, key, stat, others=others)
    if _holds(report_input, key, stat) or key != cost_basis(report_input).source or arm not in costs:
        return cell
    if key not in report_input.measures or report_input.measures[key].unit not in _DOLLAR_UNITS:
        return cell
    fallback = _stated(
        report_input,
        forms,
        key,
        Stat(mean=cost_in_measure_unit(report_input, key, costs[arm])),
        others=others,
    )
    share = priced_in_part(report_input, arm, aspect)
    return replace(fallback, flag=share) if isinstance(fallback, ColumnMoney) else fallback


#: The units a dollar measure states its means in.
_DOLLAR_UNITS = frozenset({"usd", "usd_per_1k", "usd_per_1m"})


def _read_by_some(report_input: ReportInput, key: str, figures: Iterable[Stat | None]) -> bool:
    """Whether some arm shows a figure of ``key`` in one place (the page's one aspect, or one aspect of several): the
    one rule both shapes of Every arm by measure read an arm's dash by (#1117 item 6). Where some arm shows one, an arm
    with no entry recorded none, ``— (not recorded)``; where none does, the dash is the place's, not read there, and
    stays bare.

    :param report_input: The report input.
    :param key: The measure or judged dimension.
    :param figures: Each arm's entry in that place; None for an arm with none.
    :return: Whether some arm shows a figure there.
    """
    return any(_holds(report_input, key, figure) for figure in figures)


def _arms_by_measure(report_input: ReportInput, look: PageLook, forms: PageForms) -> list[TableBlock]:
    if len(aspects := _measured_aspects(report_input)) > 1:
        return _arms_by_aspect_and_measure(report_input, look, forms, aspects)
    arms = [arm.id for arm in report_input.arms]
    # The scoreboard's own column, drawn where it counts passes: where it counts none, the ``pass_rate`` measure the
    # lead aspect's cell falls back to is already a measure column below, and one figure takes one column.
    board = aspect_board(report_input, None)
    passing = any((row := board.get(arm)) is not None and row.passed is not None and row.usable for arm in arms)

    judged = [key for key, held in report_input.judged.items() if any(arm in held.per_arm for arm in arms)]
    measures = [
        key
        for key, held in report_input.measures.items()
        if any(_holds(report_input, key, held.per_arm.get(arm)) for arm in arms)
    ]
    # The cost the decision reads, where no measure column already states a cost: the one cost rule's figure.
    costed = not any(forms.measure(key).reads_as == "money" for key in measures) and any(
        _cost(report_input, arm, forms).value is not None for arm in arms
    )
    columns = [
        _column("arm"),
        *([_column("pass_rate", higher=True)] if passing else []),
        *(_figure_column(report_input, forms, key, judged=True) for key in judged),
        *(_figure_column(report_input, forms, key) for key in measures),
        *(
            [
                _column(
                    "cost_per_1k",
                    COST_HEADER.format(per=cost_ruler(report_input).words(cost_basis(report_input).noun)),
                    higher=False,
                )
            ]
            if costed
            else []
        ),
    ]
    columns, sources = _with_sources(report_input, forms, columns, cost_ruler(report_input).drawn if costed else None)
    rows = []
    for arm in arms:
        cells: dict[str, TableCell | ColumnMoney] = {"arm": _chip(look, arm), **sources(None, arm)}
        if passing:
            cells["pass_rate"] = pass_rate_cell(report_input, arm, forms=forms)
        # An arm with no entry recorded none where some arm shows a figure in the column (:func:`_read_by_some`).
        for key in judged:
            held = report_input.judged[key].per_arm
            cells[f"judged:{key}"] = _stated(
                report_input,
                forms,
                key,
                held.get(arm),
                kind="judged",
                others=_read_by_some(report_input, key, held.values()),
            )
        for key in measures:
            cells[f"measure:{key}"] = _measure_cell(
                report_input,
                forms,
                key,
                report_input.measures[key].per_arm.get(arm),
                arm=arm,
                aspect=None,
                costs=aspect_costs_per_thousand(report_input, None),
                others=_read_by_some(report_input, key, report_input.measures[key].per_arm.values()),
            )
        if costed:
            cells["cost_per_1k"] = _cost(report_input, arm, forms)
        rows.append(cells)
    table = _table(
        "arms_by_measure",
        columns,
        rows,
        "in the campaign's arm order",
        forms,
    )
    lead = {None, *(aspect.id for aspect in (_measured_aspects(report_input) or report_input.aspects)[:1])}
    return [_with_luck(table, report_input, [(lead, arm) for arm in arms])]


def _measured_aspects(report_input: ReportInput) -> list[Aspect]:
    """The aspects some arm holds a figure on, in the input's order: a usable trial, a measure's or a judged
    dimension's figure."""
    tables: list[Measure | Judged] = [*report_input.measures.values(), *report_input.judged.values()]
    return [
        aspect
        for aspect in report_input.aspects
        if any(row.usable for row in aspect_board(report_input, aspect.id).values())
        or any(on_aspect(report_input, table, aspect.id) for table in tables)
    ]


def _arms_by_aspect_and_measure(
    report_input: ReportInput, look: PageLook, forms: PageForms, aspects: list[Aspect]
) -> list[TableBlock]:
    """Every arm by measure where more than one aspect holds figures: a row per aspect and arm, the aspect named in
    its own column, each figure the aspect's own; the cost column, where no measure states one, by the one cost rule
    read on each aspect, every aspect's cost in one form."""
    arms = [arm.id for arm in report_input.arms]
    places = [(aspect, arm) for aspect in aspects for arm in arms]
    passing = {(aspect.id, arm): pass_rate_cell(report_input, arm, aspect.id, forms=forms) for aspect, arm in places}

    def held(table: Measure | Judged, key: str) -> bool:
        return any(
            _holds(report_input, key, on_aspect(report_input, table, aspect.id).get(arm)) for aspect, arm in places
        )

    judged = [key for key, table in report_input.judged.items() if held(table, key)]
    measures = [key for key, table in report_input.measures.items() if held(table, key)]
    costs = {aspect.id: aspect_costs_per_thousand(report_input, aspect.id) for aspect in aspects}
    # Over every cost this column prints, a partly priced arm's included (:func:`_cost`'s reason).
    ruler = cost_ruler(report_input)
    costed = not any(forms.measure(key).reads_as == "money" for key in measures) and any(
        arm in costs[aspect.id] for aspect, arm in places
    )
    columns = [
        _column("arm"),
        _column("aspect"),
        *([_column("pass_rate", higher=True)] if any(cell.value is not None for cell in passing.values()) else []),
        *(_figure_column(report_input, forms, key, judged=True) for key in judged),
        *(_figure_column(report_input, forms, key) for key in measures),
        *(
            [_column("cost_per_1k", COST_HEADER.format(per=ruler.words(cost_basis(report_input).noun)), higher=False)]
            if costed
            else []
        ),
    ]
    columns, sources = _with_sources(report_input, forms, columns, ruler.drawn)
    keys = {column.key for column in columns}

    def read_there(table: Measure | Judged, key: str, aspect: Aspect) -> bool:
        """Whether some arm holds the figure on ``aspect``: a dash there is an arm's not recorded, not the aspect's
        not read (:func:`_read_by_some`, the rule the one-aspect table reads too)."""
        return _read_by_some(report_input, key, on_aspect(report_input, table, aspect.id).values())

    rows = []
    for aspect, arm in places:
        cells: dict[str, TableCell | ColumnMoney] = {
            "arm": _chip(look, arm),
            "aspect": TableCell(value=given_name(aspect.id, aspect.name)),
            **sources(aspect.id, arm),
        }
        if "pass_rate" in keys:
            cells["pass_rate"] = passing[aspect.id, arm]
        for key in judged:
            dimension = report_input.judged[key]
            cells[f"judged:{key}"] = _stated(
                report_input,
                forms,
                key,
                on_aspect(report_input, dimension, aspect.id).get(arm),
                kind="judged",
                others=read_there(dimension, key, aspect),
            )
        for key in measures:
            measure = report_input.measures[key]
            cells[f"measure:{key}"] = _measure_cell(
                report_input,
                forms,
                key,
                on_aspect(report_input, measure, aspect.id).get(arm),
                arm=arm,
                aspect=aspect.id,
                costs=costs[aspect.id],
                others=read_there(measure, key, aspect),
            )
        if costed:
            cost = costs[aspect.id].get(arm)
            cells["cost_per_1k"] = (
                ColumnMoney(value=ruler.drawn(cost), flag=priced_in_part(report_input, arm, aspect.id))
                if cost is not None
                else TableCell(value=None)
            )
        rows.append(cells)
    table = _table(
        "arms_by_measure", columns, rows, ASPECTS_TABLE_ORDER, forms
    )
    return [_with_luck(table, report_input, [({aspect.id}, arm) for aspect, arm in places])]


# --- the corrected comparisons ---------------------------------------------------------------------------------------


def _change(report_input: ReportInput, forms: PageForms, contrast: Contrast) -> tuple[TableCell, TableCell]:
    """A comparison's change and its interval, in its measure's form (a rate's in points, money in its changes' one
    form), each end kept within how far the measure can move."""
    moved = printed_change(report_input, contrast)
    change = (
        TableCell(value=forms.change(contrast.measure, moved, kind=contrast.kind).text)
        if moved is not None
        else TableCell(value=None)
    )
    if contrast.interval is None:
        interval = TableCell(value=None)
    else:
        low, high = (float(end) for end in contrast.interval)
        interval = TableCell(value=forms.interval(contrast.measure, low, high, kind=contrast.kind, change=True).text)
    # Both are figures of the comparison's measure, which the column rules record them under.
    return (
        forms.of_measure(change, measure=contrast.measure, kind=contrast.kind),
        forms.of_measure(interval, measure=contrast.measure, kind=contrast.kind),
    )


def _level(report_input: ReportInput, forms: PageForms, contrast: Contrast, *, exploratory: bool = False) -> str | None:
    """A comparison's interval level as every surface reads it (:meth:`PageForms.confidence`): its own, else its
    family's (the family on its aspect). An exploratory comparison is in no family, so its own level is stated as it is."""
    if exploratory:
        return forms.confidence(contrast.level).text if contrast.level else None
    family = next(
        (family for family in report_input.contrast_families if family.aspect == contrast.aspect and family.level),
        None,
    )
    level = contrast.level or (family.level if family is not None else None)
    return forms.confidence(level, family, looks_of(report_input, contrast.aspect)).text if level else None


def _called_verdict(contrast: Contrast) -> TableCell:
    """What a comparison was called over its campaign, as its pill: where nothing is claimed of it, that it is not judged,
    and why."""
    if (held := not_judged(contrast.luck_withheld)) is not None:
        return TableCell(value=label_case(held.head), status="neutral", flag=held.why)
    words = CONTRAST_VERDICT_WORDS.get(contrast.verdict) or label_case(humanize("dimension", contrast.verdict))
    return TableCell(value=words, status=_VERDICT_STATUS.get(contrast.verdict, "neutral"))


def _verdict(report_input: ReportInput, contrast: Contrast, look: PageLook) -> TableCell:
    """What a comparison comes to, as its pill: as strongly as its luck supports, with why no more where trials whose pass
    is unknown are the reason; its verdict where the comparison holds no luck, with why it was not
    tested. Either says how many trials it leaves out, where its measure declares no range."""
    read = contrast_luck(report_input, contrast)
    left_out = unread_trials_said(0, sum(contrast.unread_left_out or ()), contrast.failed_left_out or 0)
    if read is None:
        why = arms_shown(contrast.reason, report_input) if contrast.verdict == _UNTESTED and contrast.reason else None
        called = _called_verdict(contrast)
        return called.model_copy(update={"flag": "; ".join(filter(None, (called.flag, why, left_out))) or None})
    flag: str | None
    status: ChartStatus
    if contrast.verdict == "equivalent":
        # On one the campaign is decided on, the words say so already.
        flag, status = None if read.over is not None else WITHIN_MARGIN, "good"
    else:
        flag = None
        sure = read.better is not None and read.told and read.coloured
        status = ("good" if read.better else "bad") if sure else "neutral"
    against = read_against(report_input, contrast)
    if read.unknown is not None and against is not None and not contrast.failed_left_out:
        held_open = read.unknown_said(look.arm(contrast.arm).name, look.arm(against).name)
        flag = "; ".join(one for one in (flag, held_open) if one) or None
    if left_out:
        flag = f"{flag}; {left_out}" if flag else left_out
    # The row's own arm cell names the arm, so the pill says the rest alone.
    said = label_case(read.verdict())
    return TableCell(value=said, status=status, flag=flag)


#: The verdict on a comparison no test could run on.
_UNTESTED = "untested"


def _confound(report_input: ReportInput, confound: str) -> str:
    """A confound as a reader is shown it: its setting by its reader name, without the namespace its id opens with."""
    return lever_reader_name(confound.rpartition(":")[2], report_input.lever_names)


def _range(contrast: Contrast) -> tuple[float, float] | None:
    """The real gaps a comparison's evidence leaves likely, low to high; None where the input holds none."""
    held = contrast.luck_range
    return None if held is None else (float(held[0]), float(held[1]))


def _range_cell(forms: PageForms, contrast: Contrast) -> TableCell:
    held = _range(contrast)
    if held is None:
        return TableCell(value=None)
    said = forms.interval(contrast.measure, *held, kind=contrast.kind, change=True).text
    return forms.of_measure(TableCell(value=said), measure=contrast.measure, kind=contrast.kind)


def _comparisons(
    name: str,
    held: Sequence[Contrast],
    order: str,
    report_input: ReportInput,
    look: PageLook,
    forms: PageForms,
    named: Callable[[Contrast], TableCell] | None = None,
) -> list[TableBlock]:
    """A table of comparisons with the control, one a row in the order given, its arm named by ``named`` where given. Where some hold a luck figure, each says
    how often luck alone would do it, what that comes to and the real gaps the evidence leaves likely, then what it is
    called: the interval, level and p that rests on, and the call."""
    if not held:
        return []
    by_aspect = len({contrast.aspect for contrast in held}) > 1
    lucky = any(contrast_luck(report_input, contrast) is not None for contrast in held)
    ranged = any(_range(contrast) is not None for contrast in held)
    strict = [_column("interval", words.CALLED_INTERVAL if lucky else None), _column(_LEVEL, words.CALLED_LEVEL_HEADER if lucky else None), _column("p_adjusted")]
    luck = [
        _column("luck", LUCK_HEADER),
        _column("verdict", SO_HEADER),
        *([_column("range", words.RANGE_HEADER)] if ranged else []),
        *strict,
        _column("called", words.CALLED_HEADER),
    ]
    columns = [
        _column("arm"),
        _column("measure"),
        *([_column("aspect")] if by_aspect else []),
        _column("change"),
        *(luck if lucky else strict),
        *([] if lucky else [_column("verdict")]),
        _column("confounds"),
    ]
    rows = []
    for contrast in held:
        change, interval = _change(report_input, forms, contrast)
        read = contrast_luck(report_input, contrast)
        cells = {
            "arm": _chip(look, contrast.arm) if named is None else named(contrast),
            "measure": TableCell(value=_named(report_input, forms, contrast.measure, kind=contrast.kind)),
            "change": change,
            "interval": interval,
            _LEVEL: TableCell(value=_level(report_input, forms, contrast, exploratory=name == _EXPLORATORY)),
            "p_adjusted": TableCell(
                value=forms.p(float(contrast.p_adjusted)).text if contrast.p_adjusted is not None else None
            ),
            "verdict": forms.of_measure(
                _verdict(report_input, contrast, look), measure=contrast.measure, kind=contrast.kind
            )
            if lucky else _called_verdict(contrast),
            "confounds": TableCell(
                value=", ".join(_confound(report_input, confound) for confound in contrast.confounds) or None
            ),
        }
        if lucky:
            cells["luck"] = (
                TableCell(value=LUCK_UNKNOWN)
                if read is None
                else TableCell(value=read.figure, luck=None if read.opposed else read.luck, read_as=_read_as(contrast))
            )
            cells["called"] = TableCell(value=words.CALLED_WORDS.get(contrast.verdict, contrast.verdict))
        if ranged:
            cells["range"] = _range_cell(forms, contrast)
        if by_aspect:
            cells["aspect"] = TableCell(
                value=look.reader("aspect", contrast.aspect) if contrast.aspect is not None else None
            )
        rows.append(cells)
    return [_table(name, columns, rows, order, forms)]


def _contrasts(report_input: ReportInput, look: PageLook, forms: PageForms) -> list[TableBlock]:
    return _comparisons("contrasts", report_input.contrasts, "in the pipeline's order", report_input, look, forms)


def _exploratory(report_input: ReportInput, look: PageLook, forms: PageForms) -> list[TableBlock]:
    order = "aspect by aspect, the least likely by luck first"
    held, base = [*report_input.exploratory, *report_input.descriptive], report_input.base_arm

    def pair(contrast: Contrast) -> TableCell:
        other = look.arm(contrast.control).name if contrast.control is not None else ""
        return TableCell(value=words.PAIR_OF.format(arm=look.arm(contrast.arm).name, base=other))

    tables = _comparisons(
        _EXPLORATORY, held, order, report_input, look, forms, named=pair if base is None else None
    )
    if base is not None and base.role == "control":
        return tables
    title = words.PAIRS_TITLE if base is None else words.COMPARED_WITH_TITLE.format(base=look.arm(base.id).name)
    return [table.model_copy(update={"title": title}) for table in tables]


# --- strata, tasks and cells -----------------------------------------------------------------------------------------


def _slices_table(
    name: str,
    slice_header: str,
    slices: Sequence[_Slice],
    report_input: ReportInput,
    look: PageLook,
    forms: PageForms,
) -> TableBlock:
    """A slice per row and measure, its cases, then every arm's figure on the measure there."""
    measures = list(dict.fromkeys(key for _, _, per_arm in slices for figures in per_arm.values() for key in figures))
    several = len(measures) > 1
    columns = [
        _column(name, slice_header),
        *([_column("measure")] if several else []),
        _column("cases"),
        *_arm_columns(report_input, look),
    ]
    arms = [column.key.removeprefix("arm:") for column in columns if column.key.startswith("arm:")]
    rows = []
    for label, cases, per_arm in slices:
        for key in measures:
            if not any(key in per_arm.get(arm, {}) for arm in arms):
                continue
            kind = "judged" if key in report_input.judged and key not in report_input.measures else None
            cells: dict[str, TableCell | ColumnMoney] = {name: TableCell(value=label), "cases": forms.count_cell(cases)}
            if several:
                cells["measure"] = TableCell(value=_named(report_input, forms, key, kind=kind))
            for arm in arms:
                cells[f"arm:{arm}"] = _stated(report_input, forms, key, per_arm.get(arm, {}).get(key), kind=kind)
            rows.append(cells)
    order = "in the input's order, each slice's measures in the order it holds them"
    return _table(name, columns, rows, order, forms)


def _strata(report_input: ReportInput, look: PageLook, forms: PageForms) -> list[TableBlock]:
    tables = []
    if report_input.strata:
        strata = [
            (look.reader("stratum", stratum.id, aspect=stratum.aspect), stratum.n_cases, stratum.per_arm)
            for stratum in report_input.strata
        ]
        tables.append(_slices_table("strata", FULL_RESULTS_HEADERS["stratum"], strata, report_input, look, forms))
    if report_input.tasks:
        tasks = [(look.reader("task", task.id), task.n_cases, task.per_arm) for task in report_input.tasks]
        tables.append(_slices_table("tasks", FULL_RESULTS_HEADERS["task"], tasks, report_input, look, forms))
    return tables


def _cell_name(report_input: ReportInput, cell_id: str) -> str:
    """A target-matrix cell as a reader is shown it: its row's level, then its column's."""
    cell = report_input.cells[cell_id]
    matrix = report_input.target_matrix
    if matrix is None:
        return humanize("dimension", cell_id)
    row = next((level.name or level.id for level in matrix.rows.levels if level.id == cell.row), cell.row)
    column = next((level.name or level.id for level in matrix.columns.levels if level.id == cell.column), cell.column)
    return f"{row} × {column}"


def _cells(report_input: ReportInput, look: PageLook, forms: PageForms) -> list[TableBlock]:
    cells = [(_cell_name(report_input, key), cell.n_cases, cell.per_arm) for key, cell in report_input.cells.items()]
    return [_slices_table("cells", FULL_RESULTS_HEADERS["cell"], cells, report_input, look, forms)] if cells else []


# --- the gate matrix -------------------------------------------------------------------------------------------------


def _places(
    report_input: ReportInput, criterion: Criterion, look: PageLook
) -> Iterator[tuple[str | None, str | None, str]]:
    """Every place a criterion is read at, with its name in the Where column."""
    for task, cell in criterion_places(report_input, criterion):
        if task is not None:
            yield task, cell, look.reader("task", task)
        elif cell is not None:
            yield task, cell, _cell_name(report_input, cell)
        else:
            yield task, cell, OVERALL


def _gate_cell(
    report_input: ReportInput, forms: PageForms, criterion: Criterion, arm: str, task: str | None, cell: str | None
) -> TableCell:
    """One arm against one criterion at one place: the gate check's status in words, the figure beside it; where the
    input holds no figure there, ``Unknown (no figure)``, never a fail: the gate check counts an unknown figure among
    an arm's fails, but a reader of the grid reads what is known at that place, as the rest of the page does."""
    figure = next(
        (held for held in criterion_figures(report_input, criterion, arm) if (held.task, held.cell) == (task, cell)),
        None,
    )
    if figure is None or not math.isfinite(figure.value):
        return TableCell(value=GATE_UNKNOWN, status="neutral", flag=NO_FIGURE)
    checked: GateCheck = gate_check(report_input, arm, task=task, cell=cell, criterion=criterion.id, forms=forms)
    line = resolve(f"criteria.{criterion.id}.threshold", report_input)
    said = format_figure(replace(line, value=figure.value), forms=forms)
    return TableCell(value=GATE_WORDS[checked.status], status=GATE_STATUS[checked.status], flag=said)


def _gate_matrix_full(report_input: ReportInput, look: PageLook, forms: PageForms) -> list[TableBlock]:
    gating = [criterion for criterion in report_input.criteria if criterion.kind in _GATING]
    arm_columns = _arm_columns(report_input, look)
    columns = [_column("where"), _column("criterion"), _column("line"), *arm_columns]
    rows = []
    for criterion in gating:
        line = format_figure(resolve(f"criteria.{criterion.id}.threshold", report_input), forms=forms)
        for task, cell, where in _places(report_input, criterion, look):
            cells = {
                "where": TableCell(value=where),
                "criterion": TableCell(value=look.reader("criterion", criterion.id)),
                "line": TableCell(value=LINE_TEMPLATES[criterion.direction].format(line=line)),
            }
            for column in arm_columns:
                arm = column.key.removeprefix("arm:")
                cells[column.key] = _gate_cell(report_input, forms, criterion, arm, task, cell)
            rows.append(cells)
    return [_table("gate_matrix_full", columns, rows, "each criterion as declared, at each place it is read", forms)]


# --- the configurations ----------------------------------------------------------------------------------------------


def _configs(report_input: ReportInput, look: PageLook, forms: PageForms) -> list[TableBlock]:
    factors = report_input.factors
    columns = [
        _column("arm"),
        *(
            _column(f"factor:{factor.id}", factor.name or lever_reader_name(factor.id, report_input.lever_names))
            for factor in factors
        ),
    ]
    rows = []
    for config in report_input.configs:
        cells = {"arm": _chip(look, config.arm)}
        for factor in factors:
            level = config.levels.get(factor.id)
            named = next((held.name or held.id for held in factor.levels if held.id == level), level)
            cells[f"factor:{factor.id}"] = TableCell(value=named)
        rows.append(cells)
    return [_table("configs", columns, rows, "in the input's order", forms)]


# --- what a pass is --------------------------------------------------------------------------------------------------


def _pass_said(report_input: ReportInput, aspect: Aspect, rule: PassRule, look: PageLook, forms: PageForms) -> str:
    """One aspect's pass rule in a reader's words: what code checks, what must and must not happen, and what the judge
    has to say yes to or score, each by the name the page's tables use, and what of a declared pass was not read."""
    checks = [name for key in rule.checks if (name := input_check_name(key, report_input)) is not None]
    must = [name.removesuffix(" is true") for name in rule.named_checks if name.endswith(" is true")]
    never = [name.removesuffix(" is false") for name in rule.named_checks if name.endswith(" is false")]
    checks += [name for name in rule.named_checks if not name.endswith((" is true", " is false"))]
    judged = {key: measure_words(report_input, key, kind="judged") for key in (*rule.dimensions, *rule.boundary)}

    def scored(key: str) -> bool:
        return key not in report_input.judged or report_input.judged[key].scale != "pass_fail"

    return words.pass_said(
        threshold=rule.threshold,
        checks=checks,
        must=must,
        never=never,
        judged=[judged[key] for key in rule.dimensions if not scored(key)],
        scored=[judged[key] for key in rule.dimensions if scored(key)],
        outside=[_check_said(report_input, key) for key in rule.outside],
        boundary=[judged[key] for key in rule.boundary],
        guardrails=[_check_said(report_input, key) for key in rule.guardrail_checks],
        gaps=words.PassGaps.of(
            [
                (look.arm(arm).name, row)
                for arm, row in aspect_board(report_input, aspect.id).items()
                if arm in look.arms
            ],
            named=lambda key: _check_said(report_input, key),
            count=lambda count: forms.count(count).text,
        ),
    )


def _check_said(report_input: ReportInput, key: str) -> str:
    """What the page's tables call a check or a judged dimension."""
    kind = "judged" if key in report_input.judged else None
    return input_check_name(key, report_input) or measure_words(report_input, key, kind=kind)


def _every_check_said(report_input: ReportInput, aspect: Aspect, look: PageLook, forms: PageForms) -> str:
    """What each arm's trials came to with every check counted, beside a pass its aspect declares, and whether that pass
    was chosen after the results; empty where none is declared."""
    if aspect.pass_rule is None or not aspect.pass_rule.declared:
        return ""
    late = any(
        one.criterion == "pass_rule" and aspect.id in one.aspects for one in report_input.caveats.late_criteria
    )
    counts = [
        (
            look.arm(arm).name,
            forms.count(row.every_check.passed).text,
            forms.count(row.every_check.usable).text,
        )
        for arm, row in aspect_board(report_input, aspect.id).items()
        if row.every_check is not None and arm in look.arms
    ]
    return words.every_check_said(counts, late=late)


def _also_graded(report_input: ReportInput, look: PageLook, forms: PageForms) -> list[TableBlock]:
    """Each check no pass is made of, a row a check over every aspect it was graded on (``ReportInput.also_graded``)."""
    names = {aspect.id: label_case(given_name(aspect.id, aspect.name)) for aspect in report_input.aspects}
    rows = []
    for check in report_input.also_graded:
        row = {
            "check": TableCell(value=label_case(check.held_as or _check_said(report_input, check.check))),
            "aspects": TableCell(value=listed([names[aspect] for aspect in check.aspects])),
        }
        for arm, held in check.arms.items():
            row[f"arm:{arm}"] = also_graded_cell(
                held.passed,
                held.graded,
                held.rate,
                [names[aspect] for aspect in held.missing],
                apart=[names[aspect] for aspect in held.apart],
                forms=forms,
            )
        rows.append(row)
    arms = [column for column in _arm_columns(report_input, look) if any(column.key in row for row in rows)]
    rows = [{column.key: TableCell(value=None) for column in arms} | row for row in rows]
    columns = [
        _column("check", words.ALSO_GRADED_CHECK),
        *arms,
        *([_column("aspects", words.ALSO_GRADED_ON)] if len(names) > 1 else []),
    ]
    shown = {column.key for column in columns}
    rows = [{key: cell for key, cell in row.items() if key in shown} for row in rows]
    rows.sort(key=lambda row: row["check"].text)
    return [_table(ALSO_GRADED, columns, rows, "by the check's name", forms)] if rows else []


def _pass_rules(report_input: ReportInput, look: PageLook, forms: PageForms) -> list[TableBlock]:
    rows = [
        {
            "aspect": TableCell(value=label_case(given_name(aspect.id, aspect.name))),
            "rule": TableCell(
                value=" ".join(
                    filter(
                        None,
                        (
                            _pass_said(report_input, aspect, aspect.pass_rule, look, forms),
                            _every_check_said(report_input, aspect, look, forms),
                        ),
                    )
                )
            ),
        }
        for aspect in report_input.aspects
        if aspect.pass_rule is not None
    ]
    columns = [_column("aspect"), _column("rule", words.PASS_RULE_HEADER)]
    return [_table(PASS_RULES, columns, rows, "in the campaign's aspect order", forms)] if rows else []


#: Each table, to its builder, in the order the appendix lays them out.
_TABLES: dict[str, _TableBuilder] = {
    "arms_by_measure": _arms_by_measure,
    ALSO_GRADED: _also_graded,
    "contrasts": _contrasts,
    _EXPLORATORY: _exploratory,
    "strata": _strata,
    "gate_matrix_full": _gate_matrix_full,
    "configs": _configs,
    "cells": _cells,
    PASS_RULES: _pass_rules,
}


def every_table(report_input: ReportInput, look: PageLook, *, forms: PageForms) -> list[TableBlock]:
    """Every Full results table the input holds a row of, in this module's order (this module's account).

    :param report_input: The report input a report document was written from.
    :param look: The page's look.
    :param forms: The page's forms (:meth:`PageForms.of` over the same input), which state every figure.
    :return: The tables, each with one row at least.
    :raises ValueError: The forms were built from another input.
    """
    forms = forms.checked(report_input)
    return [table for build in _TABLES.values() for table in build(report_input, look, forms) if table.rows]


# --- the layout ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaidPart:
    """One part of a laid-out table: its heading (an aspect's name; empty where the table has one part), the lines that
    say what holds of all of it, its rows (None where its lines say them all), and the lines its alike rows are gathered
    in; the group it sits in, where several parts share one (an arm's); and, where it is a fold of its own inside the
    table's, what that says is inside."""

    heading: str
    table: TableBlock | None
    lead: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    group: str = ""
    fold: str = ""


@dataclass(frozen=True)
class LaidTable:
    """A Full results table as a page lays it out: its title, what is inside and how much in one line, how to read it,
    and its parts."""

    name: str
    title: str
    said: str
    parts: tuple[LaidPart, ...]
    lead: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Figure:
    """One row of a table to lay out: its label, and each arm's cell."""

    key: str
    label: str
    cells: tuple[TableCell, ...]
    better: str | None = None

    @property
    def named(self) -> str:
        """The label with the mark of which way is better, never alone on a line of its own."""
        return f"{self.label}\N{NO-BREAK SPACE}{words.ARROWS[self.better]}" if self.better else self.label

    @property
    def luck(self) -> float | None:
        """The least any arm's gap is put down to luck; None where no comparison holds one."""
        held = [cell.luck for cell in self.cells if cell.luck is not None]
        return min(held) if held else None

    @property
    def lead(self) -> bool:
        """Whether every gap it holds a luck figure of is a lead."""
        held = {cell.read_as for cell in self.cells if cell.luck is not None}
        return held == {"lead"}

    @property
    def alike(self) -> bool:
        """Whether every arm, two at least, prints one figure and no comparison finds more between them; never a part
        of the cost, which stays under it."""
        if self.key.startswith(_SOURCE):
            return False
        if len(self.cells) < 2 or any(cell.value is None for cell in self.cells):
            return False
        told = self.luck is not None and luck_band(self.luck) != "chance"
        return len({cell.text for cell in self.cells}) == 1 and not told


#: The pass rate's columns: the scoreboard's, and the measure an input whose arms count no passes reads it from.
_PASS_COLUMNS = frozenset({"pass_rate", "measure:pass_rate"})

#: An exact zero as a cell prints it, whole, whatever its unit: a figure that only rounds to zero keeps its decimals.
_ZERO = re.compile(r"[$]?0(?:%| .*)?")


def _is_zero(cell: TableCell) -> bool:
    """Whether a cell prints an exact zero (:data:`_ZERO`)."""
    # prose-canary: allow — a results cell's text is the figure the page's forms printed, not anything a model wrote
    return _ZERO.fullmatch(cell.text) is not None


#: A figure with a unit of words after it: ``3.0 items``, ``0.82 share of declared items``.
_WORDED = re.compile(r"([-+<>]? ?[\d.,]+) ([A-Za-z].*)")


def _unit_once(figure: _Figure) -> _Figure:
    """A figure whose every cell writes one unit of words, with that unit in its label once and the cells' numbers
    alone; a label that already says the unit is left as it is. A percent sign and a dollar sign stay on their numbers."""
    read = [None if cell.value is None else _WORDED.fullmatch(cell.figure) for cell in figure.cells]
    units = {found[2] for found in read if found is not None}
    if not units or any(
        found is None and cell.value is not None for found, cell in zip(read, figure.cells, strict=True)
    ):
        return figure
    if len({unit.removesuffix("s") for unit in units}) > 1:
        return figure
    unit = max(units, key=len)
    said = figure.label.casefold()
    return replace(
        figure,
        label=figure.label if unit.casefold() in said else f"{figure.label} ({unit})",
        cells=tuple(
            cell if found is None else cell.model_copy(update={"value": found[1]})
            for found, cell in zip(read, figure.cells, strict=True)
        ),
    )


def _grid(
    table: TableBlock, arms: Sequence[TableCell], figures: Sequence[_Figure], head: str, *, turned: bool | None = None
) -> TableBlock | None:
    """Figures and arms as rows and columns, whichever way gives the fewer columns: a figure per row where the arms are
    fewer, or as ``turned`` says, so two tables of one aspect lie the same way; None for no figure."""
    if not figures:
        return None
    if not (len(arms) < len(figures) if turned is None else turned):
        first = next(column for column in table.columns if column.key == "arm")
        columns = [first, *(TableColumn(key=figure.key, header=figure.named) for figure in figures)]
        rows = [{"arm": arm, **{f.key: f.cells[at] for f in figures}} for at, arm in enumerate(arms)]
        order = table.order
    else:
        heads = [
            TableColumn(key=f"arm:{at}", header=f"{arm.tag} · {arm.text}" if arm.tag else arm.text)
            for at, arm in enumerate(arms)
        ]
        columns = [TableColumn(key="measure", header=head), *heads]
        rows = [
            {"measure": TableCell(value=f.named), **{f"arm:{at}": cell for at, cell in enumerate(f.cells)}}
            for f in figures
        ]
        order = words.FIGURES_LAID_ORDER
    return table.model_copy(update={"columns": columns, "rows": rows, "order": order, "total_rows": len(rows)})


def _labelled(arm: TableCell) -> str:
    """An arm as a line names it: its tag and name."""
    return f"{arm.tag} · {arm.text}" if arm.tag else arm.text


def _by_place(table: TableBlock) -> dict[str, list[dict[str, TableCell]]]:
    """A table's rows by the aspect they are read on, in its order; all under the empty name where it has no aspect."""
    grouped = any(column.key == "aspect" for column in table.columns)
    places: dict[str, list[dict[str, TableCell]]] = {}
    for row in table.rows:
        places.setdefault(row["aspect"].text if grouped else "", []).append(row)
    return places


def _results_laid(table: TableBlock) -> LaidTable:
    """Every arm by measure, a part per aspect (:func:`laid_out`)."""
    columns = [column for column in table.columns if column.key not in ("arm", "aspect")]
    parts = []
    places = _by_place(table)
    for aspect, rows in places.items():
        here = [row for row in rows if any(row[column.key].value is not None for column in columns)]
        away = [_labelled(row["arm"]) for row in rows if row not in here]
        figures = [
            _unit_once(_Figure(column.key, column.header, tuple(row[column.key] for row in here), column.better))
            for column in columns
            if any(row[column.key].value is not None for row in here)
        ]
        alike = [figure for figure in figures if figure.alike and figure.key not in _PASS_COLUMNS]
        zero = [figure for figure in alike if _is_zero(figure.cells[0])]
        same = [figure for figure in alike if figure not in zero]
        kept = [figure for figure in figures if figure not in alike and not figure.key.startswith(_SOURCE)]
        spent = [figure for figure in figures if figure.key.startswith(_SOURCE)]
        ranked = sorted(
            kept,
            key=lambda figure: (
                figure.key not in _PASS_COLUMNS,
                figure.luck is None,
                figure.lead,
                figure.luck or 0.0,
            ),
        )
        # What the cost is made of stays under it, in the order it is listed.
        before = columns[next((at for at, one in enumerate(columns) if one.key.startswith(_SOURCE)), 1) - 1].key
        shown = [one for figure in ranked for one in ([figure, *spent] if figure.key == before else [figure])]
        about = [figure for figure in shown if _about_the_test(figure)]
        shown = [figure for figure in shown if figure not in about]
        notes = [
            *([words.ZERO_NOTE.format(names=", ".join(figure.named for figure in zero))] if zero else []),
            *([words.ALIKE_NOTE.format(names=_figured(same))] if same else []),
            *([words.ARM_NOT_HERE.format(arms=listed(away))] if away and here else []),
        ]
        if here:
            heads, group = [row["arm"] for row in here], label_case(aspect)
            grid = _grid(table, heads, shown, FULL_RESULTS_HEADERS["measure"])
            parts.append(LaidPart("", grid, notes=tuple(notes), group=group))
            if about:
                grid = _grid(table, heads, about, FULL_RESULTS_HEADERS["measure"], turned=len(heads) < len(shown))
                parts.append(LaidPart(words.ABOUT_THE_TEST, grid, group=group))
    arms = counted(len({_labelled(row["arm"]) for row in table.rows}), "arm")
    across = f", across {counted(len(places), 'aspect')}" if len(places) > 1 else ""
    measures = len([column for column in columns if not column.key.startswith(_SOURCE)])
    said = words.RESULTS_SAID.format(measures=counted(measures, "measure"), arms=arms) + across
    held = [cell for row in table.rows for cell in row.values() if cell.luck is not None]
    ordered = words.ORDER_NOTE_DECIDED if any(cell.read_as == "lead" for cell in held) else words.ORDER_NOTE
    lead = [
        *([words.ARROWS_NOTE] if any(column.better for column in columns) else []),
        *([ordered] if held else []),
    ]
    return LaidTable(table.name, table.title, said, tuple(parts), (" ".join(lead),) if lead else ())


def _about_the_test(figure: _Figure) -> bool:
    """Whether a row measures the test rather than the arm: what the measuring itself spent, told by its name too, since
    a campaign that tests a judge names the same key as its subject's own spend."""
    return (
        figure.key.removeprefix("measure:") in MEASURING_SPEND_MEASURES
        and "measuring spend" in figure.label.casefold()
    )


def _figured(figures: Sequence[_Figure]) -> str:
    """Figures alike in every arm, each with the figure it reads."""
    return ", ".join(f"{figure.named} ({figure.cells[0].text})" for figure in figures)


#: The luck a gap is shown at, as the leads' groups print it.
_SHOWN_AT: Final = FixedForms().share(SIGNIFICANCE_ALPHA).text


def _are_leads(rows: Sequence[Mapping[str, TableCell]]) -> bool:
    """Whether every comparison that holds a luck figure is a lead: a campaign is decided on others."""
    return {row["luck"].read_as for row in rows if row["luck"].luck is not None} == {"lead"}


def _likely_by_luck(rows: Sequence[Mapping[str, TableCell]]) -> str:
    """How many of the comparisons that hold a luck figure would read likely or better, and clear, by luck alone if the
    arms were identical, beside how many did; of leads, how many would read 5% or less. A lead beside comparisons that are
    none is left out, as it is of how many read each. Nothing where a campaign is decided on them, whose figure allows for
    how many there are."""
    counted_in = rows if _are_leads(rows) else [row for row in rows if row["luck"].read_as != "lead"]
    held = [row["luck"].luck for row in counted_in if row["luck"].luck is not None]
    bands = [luck_band(luck) for luck in held if luck is not None]

    def about(share: float) -> str:
        count = math.floor(len(held) * share + 0.5)
        return words.ABOUT.format(count=count) if count else words.FEWER_THAN_ONE

    if _are_leads(rows):
        found = sum(luck <= SIGNIFICANCE_ALPHA for luck in held if luck is not None)
        return words.LEADS_BY_LUCK.format(
            compared=len(held),
            expected=about(SIGNIFICANCE_ALPHA),
            edge=_SHOWN_AT,
            found=found,
            have="has" if found == 1 else "have",
        )
    clear = bands.count("clear")
    return words.EXPECTED_BY_LUCK.format(
        compared=len(held),
        likely=about(0.10),
        clear=about(0.01),
        found_likely=clear + bands.count("likely"),
        found_clear=clear,
    )


def _compared(table: TableBlock, rows: Sequence[dict[str, TableCell]], keys: Collection[str]) -> TableBlock | None:
    """Some of a comparisons table's rows, the least likely by luck first, on some of its columns; None for no row."""
    if not rows:
        return None
    columns = [column for column in table.columns if column.key in keys]
    ordered = sorted(rows, key=lambda row: 2.0 if row["luck"].luck is None else row["luck"].luck)
    return table.model_copy(
        update={
            "columns": columns,
            "rows": [{column.key: row[column.key] for column in columns} for row in ordered],
            "order": "the least likely by luck first",
            "total_rows": len(ordered),
        }
    )


def _called(table: TableBlock) -> list[LaidPart]:
    """What a table's comparisons are called, a fold of its own at the table's end: it answers what an automatic gate
    asks, and beside the luck figure its p, which allows for every comparison and look, reads as a contradiction. Nothing is
    decided on a lead, whose one range is in its own table, so it has none. A row whose range is the interval it is called
    on, as a campaign's is, has nothing left to add here, and the fold goes with the last call it would have said; its count
    is of every row tested, those rows among them."""
    if table.name == _EXPLORATORY:
        return []
    tested = [row for row in table.rows if row["interval"].value is not None or row["p_adjusted"].value is not None]
    left = [
        row
        for row in tested
        if "range" not in row or row["range"].value is None or row["range"].value != row["interval"].value
    ]
    calls = (words.CALLED_WORDS["improved"], words.CALLED_WORDS["regressed"])
    if not left or (len(left) < len(tested) and not any(row["called"].value in calls for row in left)):
        return []
    levels = {row[_LEVEL].text for row in left if row[_LEVEL].value is not None}
    keys = {"arm", "measure", "aspect", "interval", "p_adjusted", "called", *([_LEVEL] if len(levels) > 1 else [])}
    decided = any(row["luck"].read_as == "decides" for row in tested)
    lead = words.CALLED_LEAD_DECIDED if decided else words.CALLED_LEAD
    return [
        LaidPart(
            words.CALLED_TITLE,
            _compared(table, left, keys),
            lead=(lead, *(words.CALLED_LEVEL.format(level=level) for level in levels if len(levels) == 1)),
            fold=words.CALLED_SAID.format(called=sum(row["called"].value in calls for row in tested), tested=len(tested)),
        )
    ]


def _confounds_said(rows: Sequence[Mapping[str, TableCell]], *, arms: bool) -> list[str]:
    """What else differed from the control, a line per set of confounds: on which arms, and on which aspects."""
    places: dict[str, list[str]] = {}
    for row in rows:
        named = row["confounds"]
        where = [_labelled(row["arm"])] if arms else [row["aspect"].text] if "aspect" in row else []
        if named.value is not None:
            held = places.setdefault(named.text, [])
            held += [one for one in where if one not in held]
    return [
        words.CONFOUNDS_NOTE.format(on=words.ON.format(places=listed(held)) if held else "", confounds=named)
        for named, held in places.items()
    ]


def _comparisons_laid(table: TableBlock, first: str) -> LaidTable:
    """A comparisons table (:func:`laid_out`): what decided the question a part per aspect; everything else an arm at a
    time, what favours it, what is against it, and, folded, what could be chance. A campaign with no control holds both in
    one table, its pairs on the pass rate and its leads, so what decided it comes first and the lines on leads stand over
    the leads."""
    deciding = [row for row in table.rows if row["luck"].read_as == "decides"]
    parts: list[LaidPart] = []
    lead: tuple[str, ...] = ()
    if table.name != _EXPLORATORY:
        # Read together, what a campaign is decided on already allows for how many there are.
        parts = [*_by_aspect(table), *_called(table)]
        lead = () if deciding else (_likely_by_luck(table.rows),)
    else:
        rest = [row for row in table.rows if row not in deciding]
        lead = (words.EXPLORATORY_LEAD, _likely_by_luck(rest)) if rest else ()
        parts = _by_arm(table.model_copy(update={"rows": rest}), first) if rest else []
        if deciding:
            if parts:
                parts[0] = replace(parts[0], lead=(*lead, *parts[0].lead))
            parts = [*_by_aspect(table.model_copy(update={"rows": deciding})), *parts]
            lead = ()
    return LaidTable(
        table.name,
        table.title,
        words.COMPARED_SAID.format(comparisons=counted(len(table.rows), "comparison"), bands=_bands(table)),
        tuple(parts),
        lead,
    )


#: The columns of a comparison a reader decides by.
_DECIDING = frozenset({"measure", "change", "luck", "verdict", "range"})


def _apart(
    rows: Sequence[dict[str, TableCell]], *, arms: bool
) -> tuple[list[dict[str, TableCell]], tuple[str, ...]]:
    """The rows to print, and the lines that gather the rest: those that show no change at all, and those never
    tested; each line names its arm where the rows are of several."""
    untested = [row for row in rows if row["verdict"].value == CONTRAST_VERDICT_WORDS[_UNTESTED]]
    still = [row for row in rows if row not in untested and _is_zero(row["change"])]
    shown = [row for row in rows if row not in untested and row not in still]
    notes = (
        *_gathered(still, words.NO_CHANGE_NOTE, lambda row: "", arms=arms),
        *_gathered(untested, words.UNTESTED_NOTE, _untested_reason, arms=arms),
    )
    return shown, notes


def _by_aspect(table: TableBlock) -> list[LaidPart]:
    parts = []
    for aspect, rows in _by_place(table).items():
        shown, notes = _apart(rows, arms=True)
        lead = tuple(_confounds_said(rows, arms=True))
        grid = _compared(table, shown, _DECIDING | {"arm"})
        parts.append(LaidPart("", grid, lead, notes, group=label_case(aspect)))
    return parts


def _by_arm(table: TableBlock, first: str) -> list[LaidPart]:
    by_arm: dict[str, list[dict[str, TableCell]]] = {}
    for row in table.rows:
        by_arm.setdefault(row["arm"].text, []).append(row)
    parts = []
    for arm in sorted(by_arm, key=lambda name: name != first):
        rows = by_arm[arm]
        group = _labelled(rows[0]["arm"])
        shown, notes = _apart(rows, arms=False)
        if _are_leads(rows):
            parts += _leads(table, rows, shown, notes, group)
            continue
        sided = [row for row in shown if row["luck"].luck is not None and luck_band(row["luck"].luck) != "chance"]
        sided = [row for row in sided if row["verdict"].flag != WITHIN_MARGIN]
        sides = {
            words.IN_FAVOUR: [row for row in sided if row["verdict"].status == "good"],
            words.AGAINST: [row for row in sided if row["verdict"].status == "bad"],
            words.NO_DIRECTION: [row for row in sided if row["verdict"].status == "neutral"],
        }
        lead = tuple(_confounds_said(rows, arms=False))
        for heading, held in sides.items():
            if held or heading != words.NO_DIRECTION:
                grid = _compared(table, held, _DECIDING | {"aspect"})
                parts.append(LaidPart(heading, grid, lead, () if held else (words.NOTHING_THERE,), group=group))
                lead = ()
        chance = [row for row in shown if row not in sided]
        if chance or notes:
            grid = _compared(table, chance, _DECIDING | {"aspect"})
            said = counted(len(rows) - len(sided), "comparison")
            parts.append(LaidPart(words.COULD_BE_CHANCE, grid, notes=notes, group=group, fold=said))
    return parts


def _leads(
    table: TableBlock,
    rows: Sequence[dict[str, TableCell]],
    shown: Sequence[dict[str, TableCell]],
    notes: tuple[str, ...],
    group: str,
) -> list[LaidPart]:
    """One arm's leads, by their number and no word: those luck would rarely give, then, folded, the rest."""
    keys = (_DECIDING - {"verdict"}) | {"aspect"}
    low = [row for row in shown if row["luck"].luck is not None and row["luck"].luck <= SIGNIFICANCE_ALPHA]
    rest = [row for row in shown if row not in low]
    parts = [
        LaidPart(
            words.LEADS_LOW.format(edge=_SHOWN_AT),
            _compared(table, low, keys),
            tuple(_confounds_said(rows, arms=False)),
            () if low else (words.NOTHING_THERE,),
            group=group,
        )
    ]
    if rest or notes:
        said = counted(len(rows) - len(low), "comparison")
        heading = words.LEADS_REST.format(edge=_SHOWN_AT)
        parts.append(LaidPart(heading, _compared(table, rest, keys), notes=notes, group=group, fold=said))
    return parts


def _gathered(
    rows: Sequence[Mapping[str, TableCell]],
    note: str,
    why: Callable[[Mapping[str, TableCell]], str],
    *,
    arms: bool,
) -> list[str]:
    """Comparisons that read alike, a line per arm and aspect: their measures, those that share ``why`` (the reason one
    was never tested) together before it; the arm named where ``arms``, and the aspect where a row holds one and its
    part does not head it."""
    held: dict[str, dict[str, list[str]]] = {}
    for row in rows:
        where = _labelled(row["arm"]) if arms else row["aspect"].text if "aspect" in row else ""
        held.setdefault(where, {}).setdefault(why(row), []).append(_gathered_name(row))
    return [
        note.format(
            on=words.ON.format(places=where) if where else "",
            names="; ".join(f"{', '.join(names)}{shared}" for shared, names in by_why.items()),
        )
        for where, by_why in held.items()
    ]


def _gathered_name(row: Mapping[str, TableCell]) -> str:
    """A gathered comparison's measure, with its change where it has one that is not zero."""
    change = row["change"]
    said = change.value is not None and not _is_zero(change)
    return f"{row['measure'].text} ({change.text})" if said else row["measure"].text


def _untested_reason(row: Mapping[str, TableCell]) -> str:
    reason = row["verdict"].flag
    return f": {reason}" if reason else ""


def _bands(table: TableBlock) -> str:
    """How many of a table's comparisons fall in each band of luck, how many hold no figure, and how many are leads, which
    have no band; nothing of a table of leads alone."""
    if _are_leads(table.rows):
        return ""
    lucks = [row["luck"].luck for row in table.rows if row["luck"].read_as != "lead"]
    bands: tuple[LuckBand, ...] = ("clear", "likely", "chance")
    held = [(sum(luck is not None and luck_band(luck) == band for luck in lucks), LUCK_TAGS[band]) for band in bands]
    held.append((lucks.count(None), LUCK_UNKNOWN))
    leads = len(table.rows) - len(lucks)
    held.append((leads, "lead" if leads == 1 else "leads"))
    return ": " + ", ".join(f"{count} {words}" for count, words in held if count)


def _arms_laid(table: TableBlock) -> LaidTable:
    """The arms table, what is the same for every arm said in one line (:func:`laid_out`)."""
    arms = [row["arm"] for row in table.rows]
    figures = [
        _Figure(column.key, column.header, tuple(row[column.key] for row in table.rows))
        for column in table.columns
        if column.key != "arm"
    ]
    same = [figure for figure in figures if figure.alike]
    grid = _grid(table, arms, [figure for figure in figures if not figure.alike], words.SETTING_HEADER)
    alike = "; ".join(f"{label_case(figure.label)}: {figure.cells[0].text}" for figure in same)
    notes = (words.SAME_ARMS_NOTE.format(names=alike),) if same else ()
    said = words.ARMS_SAID.format(arms=counted(len(arms), "arm"))
    return LaidTable(table.name, table.title, said, (LaidPart("", grid, notes=notes),))


def arms_laid(key: PageArmsKey) -> LaidTable:
    """The arms table with each setting too long for a cell in a fold of its own under it: what the arm changed first,
    then its text whole.

    :param key: The arms key.
    :return: It laid out, under the key's own title.
    """
    laid = _arms_laid(key.table)
    texts = []
    for held in key.texts:
        lines = [
            *(words.ADDS_LEAD.format(base=held.base, words=said) for said in held.adds),
            *(words.LEAVES_OUT_LEAD.format(base=held.base, words=said) for said in held.leaves_out),
            words.WHOLE_LEAD,
            *held.text.splitlines(),
        ]
        heading = words.TEXT_HEADING.format(arm=held.arm, setting=held.setting)
        texts.append(LaidPart(heading, None, lead=tuple(lines), fold=held.said))
    return replace(laid, title=key.eyebrow, parts=(*laid.parts, *texts))


def laid_out(table: TableBlock, *, first: str = "") -> LaidTable:
    """A Full results table, or the arms table, as a page lays it out (this module's account): its figures as they were
    built, a unit of words moved from a row's cells to its label.

    :param table: A table :func:`every_table` returned, or the arms key's.
    :param first: The arm, by its name, whose comparisons are listed first: the one the page compares; empty for the
        input's order.
    :return: The table laid out.
    """
    if table.name == "arms_by_measure":
        return _results_laid(table)
    if table.name == "arms_key":
        return _arms_laid(table)
    if any(column.key == "luck" for column in table.columns):
        return _comparisons_laid(table, first)
    if table.name == ALSO_GRADED:
        said = words.ALSO_GRADED_SAID.format(checks=counted(table.total_rows, "check"))
        alike = [words.ALSO_GRADED_ALIKE] if any(column.key == "aspects" for column in table.columns) else []
        return LaidTable(table.name, table.title, said, (LaidPart("", table),), (words.ALSO_GRADED_LEAD, *alike))
    return LaidTable(
        table.name, table.title, words.ROWS_SAID.format(rows=counted(table.total_rows, "row")), (LaidPart("", table),)
    )
