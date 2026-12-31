"""What every chart resolver shares: the chart it is drawing, and the rules each kind fills its data by.

A resolver (one per kind, in a ``resolve_*`` module's ``RESOLVERS``) turns a stored chart's
:class:`~threetears.evals.kernel.chart_query.ChartSpec` into the kit's chart data, reading the rows its query
selects (:func:`~threetears.evals.analysis.report.rows.query_rows`, the one owner of that selection). It is handed a
:class:`ChartContext` and returns a :class:`Drawn`. The rules every kind fills by (the page design's §3, first written for the
retired planned page) are here, once:

- **Units.** A figure's unit as the page reads it (:func:`~threetears.evals.analysis.report.figure_keys.figure_unit`):
  a measure's declared unit; a pass-fail rate's scale read from every figure the input holds for it (a share where
  each lies in 0 to 1, a percent otherwise), as the figure keys read it; an ordinal judged dimension a ``score``; a contrast of how each trial ended,
  the pass rate, a share; a scoreboard figure money (a reply's cost, or the trials' in all) or a count.
  :func:`~threetears.evals.analysis.report.parts.look.quantity` says how it is drawn. A contrast's change
  (:func:`contrast_unit`) is in points where it is a rate's, else in its figures' own unit: an ordinal dimension's is
  a score change, never points.
- **One unit per axis** (:func:`unit_refusal`, over the measures a chart draws, :func:`drawn_keys`, or the contrasts
  it draws): an axis draws measures of one unit, each at its own scale, two units being one where they are drawn
  alike (a share and a percent both as a percent; any rate's change in points), each measure still drawn at its own
  scale (:func:`unit_quantities`). A kind that draws each measure in its
  own panel (a heatmap's matrix, a dot strip's strip, bars in panels by slice or measure) gives each panel its
  measure's unit and format, panels of one unit sharing an axis's span; any other chart reading measures in several
  units is refused, and so is a chart of contrasts in several, whose groups share one axis. The plan checks refuse
  the same charts, by the same function and by no other unit rule, so a plan they accept draws and a chart the page
  draws is accepted.
- **A figure's value** (:func:`stat_value`): its mean; else the statistic a criterion on the measure reads; else its
  p95, else its p50. **Its interval** (:func:`stat_interval`): its ``ci``, else its mean plus or minus its half-width.
  **Intervals are drawn only where the chart states a level** (``ChartSpec.level``): the kit refuses intervals
  without one.
- **An interval computed here** (:func:`computed_interval`, :func:`figure_interval`): an arm's overall figure that
  states no interval, half-width or standard error, but is a pass/fail rate with a count (a rate graded pass/fail or
  by class label), has the interval its binomial spread gives at its level, the ``spread.<arm>.<key>.overall.interval``
  figure key (:func:`~threetears.evals.analysis.separation.spread_interval`: a normal approximation, held to none to
  all; none for a rate of none or all). A chart draws it only where its stored level says so (``95% computed``,
  :data:`COMPUTED`), which code completes a dot strip, bars or a table of arms' figures with where none of its
  figures states an interval: so a stored chart draws as it was stored, and the level names the interval as code's.
  An overall that is the plain mean of its target-matrix cells reads its spread off theirs instead
  (:mod:`~threetears.evals.analysis.cell_mean`), which no binomial note describes, so no interval is computed for it
  here: its interval is cited by its ``overall_interval.`` key.
- **Reference lines** (:func:`reference_line`): the stored reference's figure key read off the input, in display
  units: a margin as minus the margin on a change axis, a floor or budget at the criterion's threshold. A kind that
  draws its criterion's line where the plan stores none (a dot strip's floor, range bars' budget, a heatmap's cell
  floor) reads it by :func:`criterion_line`: the one criterion on the measure, at the statistic drawn, read where the
  chart reads it. A criterion's line is named by its criterion (:func:`criterion_label`: its reader name, its
  declared kind, the side that passes), and says ``overall`` where an overall criterion is drawn on each task's,
  stratum's or cell's figures, so no reader takes it for a line a task declared.
- **A config's colour** (:func:`factor_token`, :func:`factor_legend`): a chart of a factorial grid's configs colours
  each by its first factor's level, the kit's series in that factor's order, and its legend names the levels.
- **A scatter's labels** (:func:`point_labels`): every point's name where a chart draws at most eight, else only the
  stressed one's, so labels never bury the points; narrow, the arm's letter tag.
- **An interval's level** (:func:`~threetears.evals.analysis.report.number_forms.intervals.interval_level`): one
  form wherever it prints, a chart's head and a table's cell alike: where its family corrects its comparisons
  together, the joint guarantee they hold at (``95% (adjusted for 16 comparisons)``); any other level as the input
  states it, never rounded.
- **Row order** (:meth:`ChartContext.arm_order`): a chart's rows in its query's order, else the page's.
- **The descriptive rule** (:func:`separated`): a change code computes from two point figures is bold where it lies
  beyond the hypotenuse of the two figures' 95% half-widths, muted otherwise, and uncorrected (GENERATOR §5.2). A
  figure's half-width is its own where it states one, else its standard error times the t multiplier at its cases
  (:func:`spread`), never a fixed 1.96: over three cases an arm that multiple called a change that was not there
  about one time in eight (#1183). A figure whose standard error states no count has no multiplier, and its row is
  not read.

Anything a resolver cannot draw is refused, never drawn empty: :meth:`ChartContext.refuse` raises an
:class:`~threetears.evals.analysis.errors.UnresolvableReference` naming the chart's kind and source, which the service
maps to "generate the analysis again".
"""

from __future__ import annotations

import dataclasses
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from threetears.evals.analysis.cell_mean import NoCellMean, cell_mean_interval
from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.report.blocks import ChartBlock, TableBlock
from threetears.evals.analysis.quantities import MONEY, POINTS
from threetears.evals.analysis.report.charts import (
    BarsChart,
    ChartReference,
    DotIntervalChart,
    ForestChart,
    KitChart,
    LegendItem,
    ScatterPoint,
)
from threetears.evals.analysis.report.cost_unit import REPLIES, per_count, per_noun, priced_in_part, priced_words
from threetears.evals.analysis.report.keys.figure import Figure
from threetears.evals.analysis.report.keys.names import input_check_name, reader_name, known_capitals
from threetears.evals.analysis.report.keys.resolve import figure_unit, held_kind, resolve
from threetears.evals.analysis.report.luck_words import RangeRead
from threetears.evals.analysis.report.parts.look import ArmLook, PageLook, Quantity, quantity, series_token
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.style import judged_name
from threetears.evals.analysis.report.parts.model import WRITER_SECTION
from threetears.evals.analysis.report.parts.words import (
    SCOREBOARD_NAMES,
    ASPECT_MEASURE_TEMPLATE,
    COMPUTED_NOTE,
    COMPUTED_REPEATS_NOTE,
    CRITERION_LINE_TEMPLATE,
    CRITERION_LINE_WHERE,
    LINE_TEMPLATES,
    MISSING_TEMPLATE,
    REFERENCE_TEMPLATE,
    MONEY_DRAWN_NOTE,
    MONEY_UNIT,
)
from threetears.evals.analysis.report_input import (
    Cell,
    Contrast,
    Criterion,
    FloorRead,
    ReportInput,
    ScoreboardRow,
    Stat,
    Stratum,
    Task,
)
from threetears.evals.analysis.report_margins import criterion_aspect, criterion_place, lead_aspect
from threetears.evals.analysis.stats import ci_half_width
from threetears.evals.analysis.report.rows import SourceRow, query_rows
from threetears.evals.analysis.style import measure_name
from threetears.evals.kernel.chart_query import ChartQuery, ChartSpec

if TYPE_CHECKING:
    # A page's forms are decided over the chart rules here, so the module that decides them reads this one: named for
    # the checker alone.
    from threetears.evals.analysis.report.forms import PageForms

__all__ = [
    "COMPUTED",
    "STORED_SPAN_REFUSAL",
    "ChartContext",
    "CriterionWhere",
    "Drawn",
    "KindResolver",
    "chart_block",
    "contrast_groups",
    "contrast_unit",
    "contrast_unit_of",
    "contrast_words",
    "computed_interval",
    "computed_notes",
    "criterion_label",
    "criterion_line",
    "drawn_keys",
    "factor_legend",
    "factor_token",
    "figure_interval",
    "figure_kind",
    "figure_stat",
    "measure_words",
    "misses_line",
    "missing_note",
    "own_fmt",
    "point_labels",
    "reference_line",
    "separated",
    "slice_keys",
    "slice_name",
    "spread",
    "stat_interval",
    "stat_value",
    "unit_quantities",
    "unit_refusal",
    "with_hollow_key",
]

#: The statistics a figure is drawn at where it has no mean, in the order they are tried after a criterion's own.
_FALLBACK_STATISTICS = ("p95", "p50")


@dataclass(frozen=True)
class ChartContext:
    """One chart being resolved: what the plan stores of it, the input it reads, and the page's look.

    :ivar spec: The stored chart.
    :ivar look: The page's look: arm colours, tags, marks, order and reader names.
    :ivar title: The chart's title as its block carries it: the plan's, else the section's headline.
    :ivar forms: The page's number forms, which every figure the chart draws is spelled by, over the input it reads.
    """

    spec: ChartSpec
    look: PageLook
    title: str
    forms: PageForms

    @property
    def report_input(self) -> ReportInput:
        """The report input the plan was written against (a configs chart's, its grid): the forms', so the chart never
        reads one input in another's forms."""
        return self.forms.report_input

    @property
    def base(self) -> ArmLook | None:
        """The arm a change is drawn from: the control, else the campaign's reference arm; None where it names neither."""
        base = self.report_input.base_arm
        return self.look.arm(base.id) if base is not None else None

    @property
    def query(self) -> ChartQuery:
        """The chart's query."""
        return self.spec.query

    def rows(self) -> list[SourceRow]:
        """Every row the chart's query selects, as the plan checks read them.

        :return: The rows, in the input's order.
        """
        return query_rows(self.spec.query, self.report_input)

    def refuse(self, why: str) -> UnresolvableReference:
        """The refusal of this chart: its kind, its source and why it cannot be drawn.

        :param why: Why, as a clause.
        :return: The error to raise.
        """
        return UnresolvableReference(
            f"the {self.spec.kind!r} chart over {self.spec.query.source!r} ({self.title!r}) cannot be drawn: {why}"
        )

    def arm_order(self, arm_ids: Iterable[str]) -> list[str]:
        """``arm_ids`` in the order the chart shows arms: its query's arms where it lists them, else the page's.

        :param arm_ids: The arms the chart draws.
        :return: The same arms, in the chart's order.
        """
        given = list(dict.fromkeys(arm_ids))
        if not self.spec.query.arms:
            return self.look.ordered(given)
        place = {arm: index for index, arm in enumerate(self.spec.query.arms)}
        return sorted(given, key=lambda arm: (place.get(arm, len(place)), given.index(arm)))

    @property
    def emphasis(self) -> str | None:
        """The one row or point the plan stresses, by id; None for none."""
        return self.spec.emphasis or None

    @property
    def level(self) -> str:
        """The interval level the chart states (``ChartSpec.level``); empty where it states none, and draws none."""
        return self.spec.level


@dataclass(frozen=True)
class Drawn:
    """What a resolver returns: the chart's block, and code's lines under it.

    :ivar block: The chart, carrying the kit's data, or a table.
    :ivar notes: Code's captions, in order.
    :ivar read: How the ranges it draws of its changes are read, where they are not the changes' likely ranges.
    """

    block: ChartBlock | TableBlock
    notes: tuple[str, ...] = field(default=())
    read: tuple[RangeRead, ...] = field(default=())


#: A chart kind's resolver: the context in, the drawn chart out.
KindResolver = Callable[[ChartContext], Drawn]


def chart_block(
    context: ChartContext, data: KitChart, *, read_at: str = "", table_unit: str | None = None
) -> ChartBlock:
    """The chart's block: its kind, its title and the kit's data, every value it draws carrying the text the page's
    forms decide (:meth:`~threetears.evals.analysis.report.forms.PageForms.chart_texts`), in
    :data:`~threetears.evals.analysis.report.parts.model.WRITER_SECTION`, which the page that lays it out ignores.

    :param context: The chart being resolved.
    :param data: The kit's chart data.
    :param read_at: The unit its values table spells values at where the format names none: a chart of what an
        analysis computes (two arms' difference, a lever's effect) reads them at its quantity's unit, so a point
        prints to one decimal as its key and note do, never at the float's four figures; empty for the format's.
    :param table_unit: The unit its values table writes on a figure and after an interval standing alone in its
        column, where its format names none (``pts`` beside a ``+num`` change, number rule 3); None for ``read_at``.
    :return: The block.
    """
    kind = context.spec.kind
    if kind == "table":
        raise context.refuse("a table is laid out as a table block, not drawn as a chart")
    # Every value the chart draws carries its text, decided by the page's forms, which the kit prints as it is; a chart
    # of one measure's figures records each under it.
    (measure,) = context.query.measures if len(context.query.measures) == 1 else ("",)
    reading = figure_kind(context, measure) if measure else None
    drawn = context.forms.chart_texts(data, read_at=read_at, measure=measure, kind=reading)
    unit = read_at if table_unit is None else table_unit
    return ChartBlock(section=WRITER_SECTION, chart=kind, title=context.title, data=drawn, unit=unit)


def money_drawn(
    context: ChartContext,
    data: KitChart,
    notes: Sequence[str] = (),
    *,
    money: Iterable[tuple[str, Quantity]],
    read_at: str = "",
    table_unit: str | None = None,
) -> Drawn:
    """A chart that draws money, as a resolver returns it: its block (:func:`chart_block`) and code's lines under it,
    what its dollars are per in its head where that is one thing (:func:`money_units`), else a line for each money figure
    saying it (:func:`money_notes`), so no chart draws money a thousand times over unstated.

    :param context: The chart being resolved.
    :param data: The kit's chart data.
    :param notes: Code's other lines under it.
    :param money: Each money figure it draws, by key, with the quantity it is drawn as.
    :param read_at: As :func:`chart_block` reads it.
    :param table_unit: As :func:`chart_block` reads it.
    :return: The drawn chart.
    """
    lines, money = tuple(notes), list(money)
    per = tuple(line for line in money_notes(context.report_input, money) if line not in lines)
    units = money_units(context.report_input, money)
    if per and len(units) == 1 and isinstance(data, BarsChart | ForestChart | DotIntervalChart):
        # One unit for everything drawn is the chart's own, said once in its head, never in a caption of its own.
        data, per = data.model_copy(update={"unit_head": units[0]}), ()
    return Drawn(chart_block(context, data, read_at=read_at, table_unit=table_unit), (*lines, *per))


def floor_rate(floor: FloorRead) -> str:
    """The key of the rate a floor's drop and margin are points of, as the page's forms hold it: the rate it reads, else
    the pass rate (how each trial ended) for a floor with a margin. Its ``speaks_for`` names that rate in words ("the
    pass rate"), which no measure's set is keyed by, so a drop keyed by it would read at the lone figure's decimals
    beside a pass rate the page reads whole. A floor with neither (a cost floor) keys as before.

    :param floor: The floor's reading on one arm.
    :return: The rate's key; its words, or empty, for a floor on no rate.
    """
    if floor.reading:
        return floor.reading
    return TRIAL_PASS_NAME if floor.margin is not None else floor.speaks_for or ""


def figure_kind(context: ChartContext, key: str) -> str:
    """The kind a chart's figures on ``key`` are keyed under in the page's forms: ``judged`` on a chart of judged
    dimensions, else as the input holds the key
    (:func:`~threetears.evals.analysis.report.figure_keys.held_kind`).

    :param context: The chart being resolved.
    :param key: The measure or judged dimension drawn.
    :return: ``judged``, ``trial`` or ``measure``.
    """
    return "judged" if context.query.source == "judged" else held_kind(context.report_input, key)


def measure_words(report_input: ReportInput, key: str, *, kind: str | None = None, prose: bool = False) -> str:
    """What a reader calls a measure or judged dimension: its label, else the package's name for it; how each trial
    ended (a contrast of kind ``trial``) is the pass rate. A goal check whose label is its bare expression (the input
    declares it no display name) is named as the package names an undeclared check, its expression set as code
    (:func:`~threetears.evals.analysis.style.measure_name`), so it reads as the check it is, never as a stray key.
    Where the name is the label (a header, a chart's title, a series, a cell) it starts with a capital, whatever its
    source (a judged dimension's humanized key, an engine label, the pass rate), so a page's labels read in one
    register; set inside a sentence (``prose``), it keeps its own case.

    :param report_input: The report input.
    :param key: The key.
    :param kind: A contrast's kind, where the key is a contrast's.
    :param prose: Whether the name sits inside a sentence, where it keeps its own case.
    :return: The name.
    """
    named = _reader_name(report_input, key, kind=kind)
    return named if prose else label_case(named)


def _reader_name(report_input: ReportInput, key: str, *, kind: str | None) -> str:
    """:func:`measure_words`'s name, as its source spells it."""
    if kind == "trial":
        return "pass rate"
    if key in report_input.measures and kind != "judged":
        measure = report_input.measures[key]
        label = measure.label
        if label is None and measure.unit in _MONEY_UNITS:
            # A money key's last word names its currency, never what the money is: ``cost_usd`` reads ``cost``.
            return _CURRENCY_WORD.sub("", measure_name(key))
        if (check := input_check_name(key, report_input)) is not None:
            return check
        return measure_name(key) if label is None else label
    if key in report_input.judged:
        label = report_input.judged[key].label
        return label or known_capitals(judged_name(key), report_input)
    return measure_name(key)


#: The scoreboard's money per reply, which counts replies; its other money (what the trials cost) is a total.
_SCOREBOARD_PER_REPLY = "reply_cost_usd"


def money_noun(report_input: ReportInput, key: str) -> str:
    """What a money figure counts, as a plural noun: a measure's (:func:`~threetears.evals.analysis.report.cost_unit.
    per_noun`), the scoreboard's cost per reply's replies; empty for a total and for no money."""
    measure = report_input.measures.get(key)
    if measure is not None:
        return per_noun(measure)
    return REPLIES if key == _SCOREBOARD_PER_REPLY else ""


def money_words(
    report_input: ReportInput,
    key: str,
    drawn: Quantity,
    *,
    kind: str | None = None,
    name: str = "",
    prose: bool = False,
) -> str:
    """What a reader calls a measure (:func:`measure_words`, or ``name`` where the chart names it otherwise) with the
    count its money is drawn per in it, as the one owner of money's words writes it
    (:meth:`~threetears.evals.analysis.report.parts.look.Quantity.label`): ``Cost per 1k calls`` drawn per
    1,000,000 reads ``Cost per 1,000,000 calls``, never both counts; any other figure's words as they are.

    :param report_input: The report input.
    :param key: The measure, judged dimension or scoreboard figure.
    :param drawn: How its figures are drawn.
    :param kind: A contrast's kind, where the key is a contrast's.
    :param name: The words the chart names it by, where not its measure's.
    :param prose: Whether the words sit inside a sentence, where the measure's name keeps its own case
        (:func:`measure_words`).
    :return: The words.
    """
    named = name or _money_name(report_input, key, kind=kind, prose=prose)
    return drawn.label(named, money_noun(report_input, key))


#: The units a money measure declares, whose key's currency word no reader name keeps.
_MONEY_UNITS = frozenset({"usd", "usd_per_1k", "usd_per_1m"})

#: A money key's last word, which names the currency, never what the money is: ``cost usd`` reads ``cost``.
_CURRENCY_WORD = re.compile(r"[\s_]+usd$", re.I)


def _money_name(report_input: ReportInput, key: str, *, kind: str | None = None, prose: bool = False) -> str:
    """What a reader calls a money figure: its measure's words, the scoreboard's cost per reply by its reader name,
    and a name made of its key without the currency its key ends on (``cost usd`` reads ``cost``), so no line under a
    chart names a code key or says ``usd`` beside ``dollars``."""
    if key == _SCOREBOARD_PER_REPLY:
        return SCOREBOARD_NAMES[key]
    return measure_words(report_input, key, kind=kind, prose=prose)


def priced_share(context: ChartContext, arm: str) -> str | None:
    """What a chart says beside an arm's money where it counts only part of the arm's calls: off the row the cost is
    drawn from where the chart reads the scoreboard, so every surface of one query says the same count; else the lead
    aspect's (:func:`~threetears.evals.analysis.report.cost_unit.priced_in_part`).

    :param context: The chart being drawn.
    :param arm: The arm, by id.
    :return: The words, or None.
    """
    if context.query.source != "scoreboard":
        return priced_in_part(context.report_input, arm)
    board = {row.arm: row.item for row in context.rows() if isinstance(row.item, ScoreboardRow)}
    return priced_words(board.get(arm))


def scoreboard_words(report_input: ReportInput, key: str, drawn: Quantity) -> str:
    """What a reader calls a scoreboard figure (:data:`~threetears.evals.analysis.report.parts.words.SCOREBOARD_NAMES`),
    with the count its money is drawn per in it (:func:`money_words`: ``Cost per 1,000 replies``): the one name a table,
    a bar's group and a scatter's axis give it, so none prints the field it is held in.

    :param report_input: The report input.
    :param key: The scoreboard figure.
    :param drawn: How its figures are drawn.
    :return: The words.
    """
    return money_words(report_input, key, drawn, name=SCOREBOARD_NAMES.get(key, ""))


def money_notes(report_input: ReportInput, drawn: Iterable[tuple[str, Quantity]]) -> list[str]:
    """Code's line under a chart saying what its money is drawn per, where its figures do not say it themselves: money
    drawn per more of what it counts than its own unit's figure states (money per reply per 1,000 replies, a price per
    1,000 per 1,000,000), one line a figure, from the one owner of money's words; none for a total, or money drawn at
    its own count.

    :param report_input: The report input.
    :param drawn: Each money figure the chart draws, by key, with its quantity.
    :return: The lines.
    """
    lines: list[str] = []
    for key, quantity_drawn in drawn:
        if quantity_drawn.unit != MONEY or not quantity_drawn.counted:
            continue
        if quantity_drawn.counted == quantity_drawn.own:
            continue
        # The measure's words with the drawn count in them (its own count replaced, never a second beside it).
        line = MONEY_DRAWN_NOTE.format(name=money_words(report_input, key, quantity_drawn))
        if line not in lines:
            lines.append(line)
    return lines


def money_units(report_input: ReportInput, drawn: Iterable[tuple[str, Quantity]]) -> list[str]:
    """What each money figure a chart draws is in, where its figures do not say it themselves (``$ per 1,000 replies``),
    each once: what :func:`money_notes` says in a line a figure.

    :param report_input: The report input.
    :param drawn: Each money figure the chart draws, by key, with its quantity.
    :return: The units.
    """
    found: dict[str, None] = {}
    for key, amount in drawn:
        if amount.unit == MONEY and amount.counted and amount.counted != amount.own:
            found[MONEY_UNIT.format(per=per_count(money_noun(report_input, key), amount.counted))] = None
    return list(found)


@dataclass(frozen=True)
class ContrastGroup:
    """One measure's selected contrasts read on one aspect, by arm (:func:`contrast_groups`).

    :ivar key: The measure.
    :ivar aspect: The reader name of the aspect they were read on; None where the input names no aspect.
    :ivar split: Whether the measure's selected contrasts sit on more than one aspect, so a reader is told which.
    :ivar by_arm: The contrasts, by arm.
    """

    key: str
    aspect: str | None
    split: bool
    by_arm: dict[str, Contrast]


def contrast_groups(
    context: ChartContext, contrasts: Sequence[Contrast], keys: Iterable[str] = ()
) -> list[ContrastGroup]:
    """The selected contrasts by measure, then by the aspect each was read on.

    A query naming no aspect selects every aspect's contrasts, so two aspects may each hold a contrast of one arm on
    one measure key; keyed by arm alone, one would replace the other unseen. A contrast naming no aspect is read on
    the lead one (the first asked, else the first), as the input's by-arm maps are.

    :param context: The chart being resolved.
    :param contrasts: The contrasts it selects.
    :param keys: Measures to take first, in this order; the rest follow in the contrasts' order.
    :return: The groups, a measure's together, its aspects in the contrasts' order.
    """
    aspects = context.report_input.aspects
    lead = next((aspect.id for aspect in aspects if aspect.asked), next((aspect.id for aspect in aspects), None))
    groups: list[ContrastGroup] = []
    for key in dict.fromkeys([*keys, *(contrast.measure for contrast in contrasts)]):
        on_key = [contrast for contrast in contrasts if contrast.measure == key]
        read_on = list(dict.fromkeys(contrast.aspect or lead for contrast in on_key))
        for aspect in read_on:
            groups.append(
                ContrastGroup(
                    key=key,
                    aspect=context.look.reader("aspect", aspect) if aspect is not None else None,
                    split=len(read_on) > 1,
                    by_arm={c.arm: c for c in on_key if (c.aspect or lead) == aspect},
                )
            )
    return groups


def contrast_words(report_input: ReportInput, contrast: Contrast, aspect: str | None) -> str:
    """What a reader calls a contrast's measure, naming the aspect it was read on where one is given
    (:class:`ContrastGroup`).

    :param report_input: The report input.
    :param contrast: The contrast.
    :param aspect: The aspect's reader name, where the reader is told it; None where not.
    :return: The words.
    """
    words = measure_words(report_input, contrast.measure, kind=contrast.kind)
    return ASPECT_MEASURE_TEMPLATE.format(measure=words, aspect=aspect) if aspect is not None else words


def figure_stat(report_input: ReportInput, key: str, arm: str, aspect: str = "") -> Stat | None:
    """One arm's figure on a measure or judged dimension, on the query's aspect where the key holds it, else overall.

    :param report_input: The report input.
    :param key: The measure or judged dimension.
    :param arm: The arm.
    :param aspect: The query's aspect; empty for the lead aspect's figures.
    :return: The figure; None where the input holds none.
    """
    for table in (report_input.measures, report_input.judged):
        if key in table:
            figures = table[key]
            per_arm = figures.by_aspect.get(aspect, figures.per_arm) if aspect else figures.per_arm
            return per_arm.get(arm)
    return None


def _criterion_statistic(report_input: ReportInput, key: str) -> str | None:
    return next(
        (c.statistic for c in report_input.criteria if c.measure == key and c.statistic != "mean"),
        None,
    )


def stat_value(report_input: ReportInput, key: str, stat: Stat) -> tuple[float, str] | None:
    """The value a figure is drawn at, and the statistic it is (this module's figure value).

    :param report_input: The report input.
    :param key: The measure the figure is on.
    :param stat: The figure.
    :return: ``(value, statistic)``, ``statistic`` being ``mean``, ``p50`` or ``p95``; None where it holds none.
    """
    if stat.mean is not None:
        return float(stat.mean), "mean"
    statistic = _criterion_statistic(report_input, key)
    for name in (*([statistic] if statistic else []), *_FALLBACK_STATISTICS):
        value = getattr(stat, name)
        if value is not None:
            return float(value), name
    return None


#: The word a chart's level carries where its intervals are computed here, each from its rate's count.
COMPUTED = "computed"


def computed_interval(
    report_input: ReportInput, key: str, arm: str, stat: Stat
) -> tuple[tuple[float, float], float] | None:
    """The interval code computes for an arm's overall figure that states none (this module's interval computed
    here), in the figure's units, and its level as a share; None where the figure states a spread of its own, is not
    the arm's overall figure, or reads none (no count, no rate, a rate of none or all).

    :param report_input: The report input.
    :param key: The measure or judged dimension.
    :param arm: The arm.
    :param stat: The figure a chart draws.
    :return: ``((low, high), level)``; None for none.
    """
    if stat.mean is None or stat.ci is not None or stat.half_width is not None or stat.sem is not None:
        return None
    table = report_input.measures.get(key) or report_input.judged.get(key)
    if table is None or table.per_arm.get(arm) is not stat or _cells_derive(report_input, key, arm):
        return None
    try:
        interval = resolve(f"spread.{arm}.{key}.overall.interval", report_input).value
        level = resolve(f"spread.{arm}.{key}.overall.level", report_input).value
    except UnresolvableReference:
        # NOSILENT: a figure with no count, no rate, or a rate of none or all reads no interval: the chart draws its
        # dot or bar with none, as it draws any figure that states none.
        return None
    if not isinstance(interval, tuple) or not isinstance(level, float):
        raise TypeError(f"spread.{arm}.{key}.overall read as {interval!r} at {level!r}, not an interval at a level")
    return (float(interval[0]), float(interval[1])), level


def _cells_derive(report_input: ReportInput, key: str, arm: str) -> bool:
    """Whether an arm's overall figure is the plain mean of its target-matrix cells, its spread read off theirs, which
    the computed interval's binomial note does not describe."""
    try:
        cell_mean_interval(report_input, key, arm)
    except NoCellMean:
        # NOSILENT: an overall that is no plain mean of its cells is the usual case, not a fault: its interval is
        # computed as before, which is what False tells the caller.
        return False
    return True


def computed_notes(context: ChartContext) -> tuple[str, ...]:
    """What a chart whose intervals are computed here says of them (:data:`COMPUTED`), and, where a case ran more than
    once, that the interval is read on the distinct cases, at the widest spread the repeats allow; nothing otherwise.

    :param context: The chart being resolved.
    :return: The note, or none.
    """
    if not context.level.endswith(COMPUTED):
        return ()
    repeated = any(
        _counts_trials(context.report_input, row.arm, row.key)
        for row in context.rows()
        if isinstance(row.item, Stat) and computed_interval(context.report_input, row.key, row.arm, row.item)
    )
    return (COMPUTED_NOTE, *((COMPUTED_REPEATS_NOTE,) if repeated else ()))


def _counts_trials(report_input: ReportInput, arm: str, key: str) -> bool:
    """Whether an arm's overall spread on a figure was read where a case ran more than once (its ``repeats`` key
    reads only on such a design), so on the distinct cases, each counted once."""
    try:
        resolve(f"spread.{arm}.{key}.overall.repeats", report_input)
    except UnresolvableReference:
        # NOSILENT: a figure whose cases each ran once has no repeats; its interval needs no word on them.
        return False
    return True


def figure_interval(context: ChartContext, key: str, arm: str, stat: Stat) -> tuple[float, float] | None:
    """The interval a chart draws on an arm's figure: its own (:func:`stat_interval`), else, where the chart's level
    is computed here (:data:`COMPUTED`), the one code computes (:func:`computed_interval`); None for neither.

    :param context: The chart being resolved.
    :param key: The measure or judged dimension.
    :param arm: The arm.
    :param stat: The figure.
    :return: ``(low, high)``, in the figure's units; None for none.
    """
    own = stat_interval(stat)
    if own is not None or not context.level.endswith(COMPUTED):
        return own
    found = computed_interval(context.report_input, key, arm, stat)
    return found[0] if found is not None else None


def stat_interval(stat: Stat) -> tuple[float, float] | None:
    """A figure's interval: its ``ci``, else its mean plus or minus its half-width; None for neither.

    :param stat: The figure.
    :return: ``(low, high)``, in the figure's units; None where it carries none.
    """
    if stat.ci is not None:
        return float(stat.ci[0]), float(stat.ci[1])
    if stat.mean is not None and stat.half_width is not None:
        return float(stat.mean - stat.half_width), float(stat.mean + stat.half_width)
    return None


def spread(stat: Stat) -> float | None:
    """A figure's 95% half-width for the descriptive rule: its standard error times the t multiplier at its cases
    (:func:`~threetears.evals.analysis.stats.ci_half_width`), else its stated half-width.

    The multiplier is read at the figure's distinct cases, or at its observations where it states no cases. Two
    figures' half-widths combined by their hypotenuse are then at least the unpaired test's own reach on the fewer
    cases of the two (:func:`~threetears.evals.analysis.stats.composite_significance`), so arms that do not differ
    are bold at most 5% of the time on normal values at every count (``tests/test_chart_descriptive_rule.py``).

    :param stat: The figure.
    :return: The half-width, in the figure's units; None where it carries neither, and where its standard error
        states no count, or one under two, to read a multiplier at.
    """
    if stat.sem is not None:
        cases = stat.n_cases if stat.n_cases is not None else stat.n
        return None if cases is None else ci_half_width(float(stat.sem), cases)
    return float(stat.half_width) if stat.half_width is not None else None


def separated(change: float, spreads: Sequence[float | None]) -> bool | None:
    """Whether a change code computed from point figures lies beyond the two figures' 95% spreads combined (this
    module's descriptive rule).

    :param change: The change, in the figures' units.
    :param spreads: Each figure's 95% half-width (:func:`spread`).
    :return: True or False; None where a spread is missing, and the rule cannot be read.
    """
    if any(one is None for one in spreads):
        return None
    return abs(change) > math.hypot(*(one for one in spreads if one is not None))


def reference_line(context: ChartContext, drawn: Quantity) -> ChartReference | None:
    """The chart's stored reference line, read off the input in display units, labelled in code's words.

    :param context: The chart being resolved.
    :param drawn: The quantity the chart draws.
    :return: The line; None where the plan stores none.
    :raises UnresolvableReference: The reference's key no longer resolves to a number.
    """
    if not context.spec.reference:
        return None
    stored = context.spec.reference[0]
    figure: Figure = resolve(stored.key, context.report_input)
    if figure.kind != "number" or not isinstance(figure.value, float):
        raise context.refuse(f"its {stored.kind} line's key {stored.key!r} names no single number")
    if stored.kind == "margin":
        # A margin is in points, on the change axis below zero, whatever the chart's own quantity scales.
        value = -figure.value
        # A margin is declared, not measured, so its line and its values table read it as declared (``-15 pts``).
        declared = context.forms.declared(value, POINTS)
        label = REFERENCE_TEMPLATE.format(kind=stored.kind, value=declared.text)
        return ChartReference(value=value, label=label, kind=stored.kind, value_text=declared.digits)
    else:
        value = figure.value * drawn.factor
        criterion = _keyed_criterion(stored.key, context.report_input)
        if criterion is not None:
            label = criterion_label(context, criterion, value, drawn)
        else:
            # A stored line no criterion keys is tied to no measure the input names.
            said = context.forms.chart_note(value, drawn).text
            label = REFERENCE_TEMPLATE.format(kind=stored.kind, value=said)
    return ChartReference(value=value, label=label, kind=stored.kind)


#: How a criterion's threshold is keyed: ``criteria.<id>.threshold``, the key a floor or budget line is stored at.
_CRITERIA, _THRESHOLD = "criteria.", ".threshold"

#: The sources a chart reads each slice's figure from, apart from an arm's overall one: a task's, a stratum's, a cell's.
_PER_SLICE = frozenset({"tasks", "strata", "cells"})


def _keyed_criterion(key: str, report_input: ReportInput) -> Criterion | None:
    """The criterion whose threshold a line's key reads; None for a key reading no criterion's."""
    if not (key.startswith(_CRITERIA) and key.endswith(_THRESHOLD)):
        return None
    named = key.removeprefix(_CRITERIA).removesuffix(_THRESHOLD)
    return next((criterion for criterion in report_input.criteria if criterion.id == named), None)


def criterion_label(context: ChartContext, criterion: Criterion, value: float, drawn: Quantity) -> str:
    """A declared criterion's line as a chart labels it (``Overall accuracy gate, at least 90%``): its reader name and
    its kind as the input declares it (a gate, floor, bar or guardrail, never the kit's floor or budget, which only
    say which side passes), the side that passes and its threshold; and where it reads its figure, where that is not
    where the chart reads (an overall criterion's line on a chart of tasks, strata or cells reads ``overall``: it is
    no line any task declared; a task's criterion on a chart of overall figures names its task, or each task).

    :param context: The chart being resolved.
    :param criterion: The criterion the line sits at.
    :param value: Its threshold, in display units.
    :param drawn: The quantity the chart draws.
    :return: The label.
    """
    place = criterion_place(criterion)
    per_slice = context.query.source in _PER_SLICE
    where = ""
    if per_slice and place == "overall":
        where = CRITERION_LINE_WHERE["overall"]
    elif not per_slice and place == "cell":
        where = CRITERION_LINE_WHERE["cell"]
    elif not per_slice and place == "task":
        where = (
            CRITERION_LINE_WHERE["task"].format(task=context.look.reader("task", criterion.task))
            if criterion.task is not None
            else CRITERION_LINE_WHERE["each_task"]
        )
    return CRITERION_LINE_TEMPLATE.format(
        name=context.look.reader("criterion", criterion.id),
        kind=criterion.kind,
        side=LINE_TEMPLATES[criterion.direction].format(
            line=context.forms.chart_note(
                value, drawn, measure=criterion.measure, kind=held_kind(context.report_input, criterion.measure)
            ).text
        ),
        where=where,
    )


#: Where a chart reads a measure, for the criterion whose line it draws (:func:`criterion_line`): its overall figures,
#: every task's (a criterion read in each task), one task's (that, or one read within that task alone), or every
#: target-matrix cell's.
CriterionWhere = Literal["overall", "tasks", "cells"] | tuple[Literal["task"], str]


def _reads_there(criterion: Criterion, where: CriterionWhere) -> bool:
    """Whether a criterion reads its figure where the chart does, by where it reads
    (:func:`~threetears.evals.analysis.report_margins.criterion_place`, the one reading of its scope)."""
    place = criterion_place(criterion)
    if where == "overall":
        return place == "overall"
    if where == "cells":
        return place == "cell"
    if place != "task":
        return False
    if where == "tasks":
        return criterion.task is None
    _, task = where
    return criterion.task in (None, task)


def criterion_line(
    context: ChartContext, key: str, drawn: Quantity, *, where: CriterionWhere, statistic: str = "mean"
) -> ChartReference | None:
    """The line a declared criterion draws on a chart that stores none: the threshold of the one criterion that reads
    ``key`` at ``statistic`` where the chart reads it, on the chart's aspect (its query's, else the lead aspect), in
    display units, a floor where higher is better and a budget
    where lower is, labelled in code's words.

    :param context: The chart being resolved.
    :param key: The measure or judged dimension drawn.
    :param drawn: The quantity the chart draws it as.
    :param where: Where the chart reads the measure (:data:`CriterionWhere`).
    :param statistic: The statistic drawn: ``mean``, ``p50`` or ``p95``.
    :return: The line; None where no criterion, or more than one line, reads it there.
    """
    held = context.report_input
    aspect = context.query.aspect or lead_aspect(held)
    reading = [
        criterion
        for criterion in held.criteria
        if criterion.measure == key
        and criterion.statistic == statistic
        and criterion_aspect(held, criterion) == aspect
        and _reads_there(criterion, where)
    ]
    lines = {(float(criterion.threshold), criterion.direction) for criterion in reading}
    if len(lines) != 1:
        return None
    ((threshold, direction),) = lines
    kind: Literal["floor", "budget"] = "floor" if direction == "higher_is_better" else "budget"
    value = threshold * drawn.factor
    # One criterion's line is named as that criterion; several sharing one threshold, by the side that passes.
    label = (
        criterion_label(context, reading[0], value, drawn)
        if len(reading) == 1
        else REFERENCE_TEMPLATE.format(
            kind=kind, value=context.forms.chart_note(value, drawn, measure=key, kind=held_kind(held, key)).text
        )
    )
    return ChartReference(value=value, label=label, kind=kind)


def misses_line(value: float, line: ChartReference | None) -> bool:
    """Whether a drawn value misses a floor (under it) or a budget (over it); False for any other line or none.

    :param value: The value, in display units.
    :param line: The chart's line.
    :return: Whether it misses.
    """
    if line is None:
        return False
    # Written as not meeting the line, so a value no comparison holds for (NaN) misses it rather than passing.
    if line.kind == "floor":
        return not value >= line.value
    return not value <= line.value if line.kind == "budget" else False


def slice_name(context: ChartContext, item: Stratum | Task) -> str:
    """A stratum's or task's reader name (:func:`~threetears.evals.analysis.report.figure_keys.reader_name`): a
    stratum among its own aspect's strata, so a stratum of one id on two aspects reads as each aspect names it, and
    two that would print alike there each read as their id.

    :param context: The chart being resolved.
    :param item: The stratum or task.
    :return: Its name.
    """
    if isinstance(item, Stratum):
        return reader_name("stratum", item.id, context.report_input, aspect=item.aspect)
    return reader_name("task", item.id, context.report_input)


def _held_keys(slices: Iterable[Stratum | Task | Cell]) -> list[str]:
    """Every measure some arm holds a figure on in the slices (or cells), each once, in the order first held."""
    return list(dict.fromkeys(key for item in slices for figures in item.per_arm.values() for key in figures))


#: Why a chart of strata or tasks that names no measure cannot be drawn when its slices hold other than one.
_ONE_HELD_TEMPLATE = "its query names no measure, and its slices hold {found}"
#: Why a chart cannot draw the measures it reads on one axis.
_UNITS_TEMPLATE = "its measures are in more than one unit ({units})"
#: Why a chart drawing its measures in several units, a panel each, cannot take the one axis span a plan stores.
STORED_SPAN_REFUSAL = "its stored axis spans one unit, and its measures are in more than one"


def slice_keys(context: ChartContext, slices: Sequence[Stratum | Task]) -> list[str]:
    """The measures a chart of strata or tasks reads: the ones its query names, else the one its slices hold.

    :param context: The chart being resolved.
    :param slices: The slices it selects.
    :return: The measures, by key.
    :raises UnresolvableReference: The query names none, and the slices hold other than one.
    """
    if context.query.measures:
        return list(context.query.measures)
    found = _held_keys(slices)
    if len(found) != 1:
        raise context.refuse(_ONE_HELD_TEMPLATE.format(found=found))
    return found


#: The kinds whose chart of slices or cells reads every measure they hold where its query names none: a matrix each.
_EVERY_HELD = frozenset({"heatmap", "diff_heatmap"})
#: The sources whose rows are figures by measure, one arm's each; and those whose rows hold figures by measure per arm.
_FIGURE_SOURCES = frozenset({"measures", "judged", "configs"})
_SLICE_SOURCES = frozenset({"strata", "tasks", "cells"})

#: The kinds the one-unit rule holds (:func:`unit_refusal`), each over the sources it draws figures by measure from.
_UNIT_RULED: dict[str, frozenset[str]] = {
    "bars": frozenset({"measures", "judged", "configs", "scoreboard", "strata", "tasks"}),
    "dot_interval": frozenset({"contrasts", "measures", "judged", "strata", "tasks"}),
    "heatmap": frozenset({"cells", "strata", "tasks"}),
    "diff_heatmap": frozenset({"cells", "strata", "tasks"}),
    "range_bars": frozenset({"measures", "tasks"}),
    "diverging_bars": frozenset({"contrasts", "measures", "judged", "strata", "tasks"}),
    "lines": frozenset({"strata", "tasks"}),
    "forest": frozenset({"contrasts"}),
}

#: The kinds that draw what they read as each arm less the control: a change, on a change axis.
_CHANGE_KINDS = frozenset({"forest", "diverging_bars"})


def _has_p95(stat: Stat | None) -> bool:
    return stat is not None and stat.p95 is not None


def drawn_keys(kind: str, query: ChartQuery, report_input: ReportInput) -> list[str]:
    """The measures a chart draws, by key, as its kind's resolver reads them (this module's Units), each once:

    - over measures, judged dimensions or configs: the keys of the figures its query selects; range bars only those
      holding a p95;
    - over the scoreboard: the figures its query names;
    - over strata, tasks or cells: the measures its query names, else every one the slices hold for a heatmap or a
      difference heatmap (a matrix each), and the one they hold for any other kind (:func:`slice_keys`); range bars
      keep only those an arm the query keeps holds a p95 on in some slice;
    - over any other source: none.

    :param kind: The chart's kind.
    :param query: The chart's query.
    :param report_input: The report input.
    :return: The measures, by key, in the order the chart reads them.
    """
    source = query.source
    if source == "scoreboard":
        return list(dict.fromkeys(query.measures))
    rows = query_rows(query, report_input)
    if source in _FIGURE_SOURCES:
        return list(
            dict.fromkeys(
                row.key
                for row in rows
                if row.key and (kind != "range_bars" or (isinstance(row.item, Stat) and _has_p95(row.item)))
            )
        )
    if source not in _SLICE_SOURCES:
        return []
    slices = [row.item for row in rows if isinstance(row.item, Stratum | Task | Cell)]
    named = list(dict.fromkeys(query.measures))
    held = _held_keys(slices)
    if kind == "range_bars":
        arms = set(query.arms) or {arm.id for arm in report_input.arms}
        return [
            key
            for key in named or held
            if any(_has_p95(item.per_arm.get(arm, {}).get(key)) for item in slices for arm in arms)
        ]
    if named or kind in _EVERY_HELD:
        return named or held
    return held if len(held) == 1 else []


def unit_quantities(context: ChartContext, values: Mapping[str, Sequence[float]]) -> dict[str, Quantity]:
    """Each measure's quantity on a chart that draws it in its own unit (this module's one unit per axis): its unit's
    (:func:`~threetears.evals.analysis.report.figure_keys.figure_unit`), at its own factor, so each figure is drawn at
    its own scale; and the measures drawn alike (a share beside a percent) share one quantity but for the factor, its format following every figure the chart draws
    of them, so they read alike on one axis.

    :param context: The chart being resolved.
    :param values: Each measure the chart draws, by key, to the figures it draws of it, in the input's units.
    :return: Each measure's quantity, by key.
    """
    forms = context.forms
    units = {key: figure_unit(context.report_input, key) for key in values}
    # A quantity's equality ignores its factor, so the quantity a unit draws as is the class of the units drawn alike:
    # asked of no measure, since two rates read at different decimals are still drawn alike, on one axis.
    kinds = {key: figure_kind(context, key) for key in values}
    alike = {key: forms.chart_quantity(units[key]) for key in values}
    shown: dict[Quantity, list[float]] = {}
    lead: dict[Quantity, str] = {}
    members: dict[Quantity, list[str]] = {}
    for key, figures in values.items():
        lead.setdefault(alike[key], units[key])
        members.setdefault(alike[key], []).append(key)
        shown.setdefault(alike[key], []).extend(figure * alike[key].factor for figure in figures)
    # The measures drawn alike share one quantity, decided over all of their figures and named by the finest of the
    # measures it draws a figure of (:func:`_finest`): every mark carries its own measure's text at its own precision,
    # and a value the kit draws from the format alone never reads coarser than its measure's form, which a coarser
    # format would round (``91.5%`` drawn as ``92``). A measure the chart draws no figure of names nothing.
    drawn = {
        each: _finest(
            [
                forms.chart_quantity(lead[each], shown[each], measure=key, kind=kinds[key])
                for key in members[each]
                if values[key]
            ]
            or [forms.chart_quantity(lead[each], shown[each], measure=members[each][0], kind=kinds[members[each][0]])]
        )
        for each in shown
    }
    # Each figure at its own factor, times what the class's money is drawn at past it (a thousand where cents say too
    # little of an amount: look's money), so every figure on the axis is drawn as its one form reads it.
    quantities = {}
    for key in values:
        lead_factor = forms.chart_quantity(lead[alike[key]], measure=key, kind=kinds[key]).factor
        factor = alike[key].factor * drawn[alike[key]].factor / lead_factor
        quantities[key] = dataclasses.replace(drawn[alike[key]], factor=factor)
    return quantities


def own_fmt(context: ChartContext, key: str, drawn: Quantity) -> str | None:
    """The format a panel that draws one measure alone names: its measure's own, where the measures drawn alike on the
    chart share a finer one (:func:`unit_quantities`), so each panel's axis reads at its measure's precision; None
    where it is the chart's, for money (one rule for every amount) and for a panel of no one measure.

    :param context: The chart being resolved.
    :param key: The one measure the panel draws; empty for none.
    :param drawn: The quantity the chart draws it as.
    :return: The panel's own format, or None.
    """
    if not key or drawn.unit == MONEY:
        return None
    own = context.forms.chart_quantity(
        figure_unit(context.report_input, key), measure=key, kind=figure_kind(context, key)
    ).fmt
    return own if own != drawn.fmt and own.partition(":")[0] == drawn.fmt.partition(":")[0] else None


def _finest(candidates: Sequence[Quantity]) -> Quantity:
    """Of the quantities the measures drawn alike would each name, the one whose format names the most decimals
    (``pct:1`` before ``pct:0``); the first where none names any (money, whose format has one rule).

    :param candidates: Each measure's quantity, in the order the chart reads the measures; at least one.
    :return: The quantity the axis is named by.
    """
    named = [(int(places), at) for at, one in enumerate(candidates) if (places := one.fmt.rpartition(":")[2]).isdigit()]
    return candidates[max(named, key=lambda one: (one[0], -one[1]))[1]] if named else candidates[0]


def _a_panel_per_measure(kind: str, query: ChartQuery) -> bool:
    """Whether a chart draws each measure it reads in its own panel, on its own axis: a heatmap's matrix per measure,
    a dot strip's strip per measure (unless its panels are by arm), and bars in panels by slice or measure where the
    plan asks for them (not over configs, whose panels are a factor's levels)."""
    if kind == "heatmap":
        return True
    if kind == "dot_interval":
        return query.source in ("measures", "judged") or query.small_multiples_by != "arm"
    if kind == "bars":
        return query.source != "configs" and query.small_multiples_by in ("aspect", "task")
    return False


def unit_refusal(kind: str, query: ChartQuery, report_input: ReportInput) -> str:
    """Why a chart cannot draw the measures it reads (the one-unit rule the plan checks and the resolvers share): a
    chart of strata or tasks that names no measure where its slices hold other than one (a heatmap and a difference
    heatmap read every one), or measures in more than one unit
    (:func:`~threetears.evals.analysis.report.figure_keys.figure_unit`) on one axis. A kind that draws
    each measure in its own panel gives each panel its measure's unit and may read several.

    :param kind: The chart's kind.
    :param query: The chart's query.
    :param report_input: The report input.
    :return: Why, as a clause; empty where the chart can be drawn in its units, or its kind reads no measure by key
        over that source.
    """
    source = query.source
    if source not in _UNIT_RULED.get(kind, frozenset()):
        return ""
    if source in _SLICE_SOURCES and kind not in _EVERY_HELD and kind != "range_bars" and not query.measures:
        held = _held_keys(row.item for row in query_rows(query, report_input) if isinstance(row.item, Stratum | Task))
        if len(held) != 1:
            return _ONE_HELD_TEMPLATE.format(found=held)
    if source == "contrasts":
        units = _contrast_units(query, report_input)
        change = True
    else:
        units = {figure_unit(report_input, key, source=source) for key in drawn_keys(kind, query, report_input)}
        change = kind in _CHANGE_KINDS
    drawn_as = {quantity(unit, change=change) for unit in units}
    if len(drawn_as) > 1 and (source == "contrasts" or not _a_panel_per_measure(kind, query)):
        return _UNITS_TEMPLATE.format(units=sorted(units))
    return ""


def contrast_unit(report_input: ReportInput, contrast: Contrast) -> str:
    """The unit a contrast's change is in, as the page draws it (this module's Units): a rate's change (a pass-fail
    measure or judged dimension, a percent, how each trial ended) in ``points``; any other's in its figures' own unit,
    an ordinal judged dimension's in ``score``, a score change no point of a rate is. The one reading of a contrast's
    unit: the plan checks group a chart's contrasts and store its unit by it, and the one-unit rule compares it.

    :param report_input: The report input.
    :param contrast: One of its contrasts.
    :return: ``points``, ``score``, a money unit, ``ms``, ``s``, any other declared unit, or empty.
    """
    unit = figure_unit(report_input, contrast.measure, kind=contrast.kind)
    return "points" if quantity(unit, change=True) == quantity("points") else unit


def contrast_unit_of(report_input: ReportInput, key: str) -> str:
    """The unit a difference between two arms on a measure or judged dimension is in, as a contrast's is
    (:func:`contrast_unit`): ``points`` for a rate, else its figures' own unit.

    :param report_input: The report input.
    :param key: The measure or judged dimension.
    :return: ``points``, ``score``, a money unit, ``ms``, ``s``, any other declared unit, or empty.
    """
    unit = figure_unit(report_input, key)
    return "points" if quantity(unit, change=True) == quantity("points") else unit


def _contrast_units(query: ChartQuery, report_input: ReportInput) -> set[str]:
    """The units of the contrasts a chart of contrasts draws (:func:`contrast_unit`): each one with a change. The rows
    of every group share one axis, so they share one unit drawn."""
    return {
        contrast_unit(report_input, row.item)
        for row in query_rows(query, report_input)
        if isinstance(row.item, Contrast) and row.item.delta is not None
    }


def missing_note(missing: Sequence[str]) -> tuple[str, ...]:
    """The caption naming each comparison a chart asks for that the input does not hold; nothing for none.

    :param missing: Each missing comparison, in words.
    :return: The caption, or nothing.
    """
    return (MISSING_TEMPLATE.format(missing="; ".join(missing)),) if missing else ()


def _first_factor_place(report_input: ReportInput, arm: str) -> int | None:
    """A config's first factor's level by its place in that factor's levels; None where it ran none."""
    if not report_input.factors:
        return None
    first = report_input.factors[0]
    config = next((config for config in report_input.configs if config.arm == arm), None)
    level = config.levels.get(first.id) if config is not None else None
    ids = [one.id for one in first.levels]
    return ids.index(level) if level in ids else None


def factor_token(report_input: ReportInput, arm: str) -> str | None:
    """A config's colour (this module's config colour): the kit's series colour at its first factor's level.

    :param report_input: The report input.
    :param arm: The config's arm.
    :return: The kit colour token; None for an arm that ran no config, or an input with no factors.
    """
    place = _first_factor_place(report_input, arm)
    return series_token(place) if place is not None else None


def factor_legend(report_input: ReportInput, arms: Iterable[str]) -> list[LegendItem] | None:
    """A config chart's legend: the first factor's levels the drawn configs run, each in its colour, in order.

    :param report_input: The report input.
    :param arms: The configs drawn, by arm.
    :return: The legend; None where no drawn arm ran a config.
    """
    if not report_input.factors:
        return None
    shown = {_first_factor_place(report_input, arm) for arm in arms}
    first = report_input.factors[0]
    items = [
        LegendItem(label=level.name or level.id, color=series_token(place))
        for place, level in enumerate(first.levels)
        if place in shown
    ]
    return items or None


#: What a scatter's hollow mark means, in its key: the point fails a gate.
_HOLLOW_KEY = "Hollow: fails a gate"


def with_hollow_key(legend: list[LegendItem] | None, points: Iterable[ScatterPoint]) -> list[LegendItem] | None:
    """A scatter's legend with one line saying what a hollow mark is, where some point is drawn hollow (it fails a
    gate), so hollow is never a mark a reader must guess at; the legend as it is where none is.

    :param legend: The chart's legend, if it has one.
    :param points: Every point it draws, over every panel.
    :return: The legend.
    """
    if not any(point.hollow for point in points):
        return legend
    return [*(legend or []), LegendItem(label=_HOLLOW_KEY, color="--ink-2", mark="circle", hollow=True)]


#: The most points a scatter labels every one of (this module's scatter labels).
_LABEL_ALL_UP_TO = 8


def point_labels(context: ChartContext, arm: str, name: str, count: int) -> tuple[str | None, str | None]:
    """A scatter point's label at 560 px and wider, and below (this module's scatter labels).

    :param context: The chart being resolved.
    :param arm: The point's arm.
    :param name: What the point is called.
    :param count: How many points the panel it sits in draws.
    :return: ``(label, narrow_label)``: its name where the panel draws few points or it is stressed, else None;
        narrow, where the names would lie across each other, the arm's tag where it is labelled.
    """
    if count > _LABEL_ALL_UP_TO and arm != context.emphasis:
        return None, None
    tag = context.look.arm(arm).tag if arm in context.look.arms else None
    return name, tag
