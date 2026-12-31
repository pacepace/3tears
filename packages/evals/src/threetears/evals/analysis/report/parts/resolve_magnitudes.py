"""The charts of magnitude: bars from zero, and lines over an ordered x.

**bars** draw each figure from zero; where a magnitude's figures span more than ten times (the page's one log rule)
they are drawn on a log axis as dots, never bars, since a bar's length from a log axis's low end measures nothing, and
a caption says the axis is logarithmic, and that an open mark has no interval:

- *measures*, *judged*: an arm per row (on the query's aspect where it names one), grouped under the measure's reader
  name where the chart reads several; money per reply drawn per 1,000 replies;
- *configs*: a config per row, named by its other factors' levels and grouped under its first factor's level;
- *scoreboard*: a row per arm on each scoreboard figure the query names (a count, or a cost);
- *strata*, *tasks*: each slice's figures, in panels by task (or by arm) where the plan asks for them, else an arm
  per row grouped under each slice (a single slice needs no group);
- *human_pref*: a row per slice, the share of ratings preferring the control;
- *prices*: a row per step along the price frontier, its price per point (a month's at the declared volume, else per
  1,000 of what the cost counts) from zero, its interval's ends where both are stated; named by its options, and on
  a narrow chart, where that does not fit, by their tags;
- *settle*: a row per arm, criterion and place ``settle_cases`` reads: how often a fresh run of today's size reads the
  figure on the other side of its line, if the truth is today's estimate, a caption naming the level it is sized at;
- *cost_sources*: a row per arm under each source of its cost
  (:mod:`~threetears.evals.analysis.report.parts.cost_sources`).

Bars share one axis, so the measures a chart reads are in one unit, each at its own scale; in panels by slice or by
measure, where the plan asks for them, each panel is its measure's own, in its unit
(:func:`~threetears.evals.analysis.report.parts.charting.unit_refusal`). A figure without a mean is drawn at the
statistic a criterion on it reads, else its
p95, which a caption says. A floor or budget line sits at its criterion's threshold.

**lines** draw a value over an ordered x, a line per arm:

- *strata*, *tasks*: the slices are the x, in the input's order; an arm missing a slice's figure is left out and
  named in a caption;
- *measures*, *judged*: a measure's bins (each arm's share in each), else its aspects: the lead aspect (its own
  figures), then each other aspect it holds figures on.

Bands sit on at most two lines, and only where the chart states a level.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from threetears.evals.analysis.report.charts import (
    OPEN_ABOVE,
    BarRow,
    BarsChart,
    BarsPanel,
    ChartReference,
    LineSeries,
    LinesChart,
)
from threetears.evals.analysis.report.parts.charting import (
    ChartContext,
    Drawn,
    KindResolver,
    STORED_SPAN_REFUSAL,
    money_drawn,
    computed_notes,
    drawn_keys,
    figure_interval,
    figure_kind,
    figure_stat,
    money_words,
    scoreboard_words,
    missing_note,
    reference_line,
    slice_keys,
    slice_name,
    stat_interval,
    stat_value,
    own_fmt,
    unit_quantities,
    unit_refusal,
)
from threetears.evals.analysis.report.cost_unit import per_count, priced_in_part
from threetears.evals.analysis.quantities import MONEY
from threetears.evals.analysis.report.keys.reads import cost_basis
from threetears.evals.analysis.report.keys.resolve import figure_unit
from threetears.evals.analysis.report.parts.look import (
    Quantity,
    band_domain,
    log_domain,
    log_spread,
    log_ticks,
    magnitude_domain,
)
from threetears.evals.analysis.report.parts.words import (
    LOG_X_NOTE,
    OPEN_MARKS_NOTE,
    PRICE_OPEN_NOTE,
    PRICE_STEP_NOTES,
    PRICE_STEP_TEMPLATE,
    SETTLE_FLOOR_TEMPLATE,
    SETTLE_MARGIN_TEMPLATE,
    SETTLE_EACH,
    SETTLE_NOTE,
    SETTLE_ON_THE_LINE,
    STATISTIC_NOTE,
)
from threetears.evals.analysis.analyst.settle import SettleRow
from threetears.evals.analysis.report.parts.cost_sources import cost_source_bars
from threetears.evals.analysis.report.projection_words import MOST_NEEDED
from threetears.evals.analysis.report.rows import PriceStep
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.style import humanize
from threetears.evals.analysis.report_input import (
    Measure,
    PreferenceRow,
    ScoreboardRow,
    Stat,
    Stratum,
    Task,
)

__all__ = ["RESOLVERS"]

#: The most lines that carry a band (GENERATOR §5.1: bands on at most two series).
_MOST_BANDS = 2

#: A scoreboard's figures that count by cause, drawn as their total.
_BY_CAUSE = frozenset({"lost", "failed"})


@dataclass(frozen=True)
class _Bar:
    """One drawn bar: its row's id, label, colour, tag and group, its value and interval (or the low end of one open
    above), how it reads, the quantity it is drawn as where that is its measure's own (None for the chart's), and a
    shorter reader name a narrow chart prints where its label does not fit (a price step's options by their tags)."""

    id: str
    label: str
    value: float
    interval: tuple[float, float] | None = None
    open_from: float | None = None
    color: str | None = None
    group: str | None = None
    arm: str = ""
    tip: tuple[str, ...] = ()
    drawn: Quantity | None = None
    key: str = ""


def _statistic_note(statistics: set[str]) -> tuple[str, ...]:
    drawn_at = sorted(statistics - {"mean"})
    return tuple(STATISTIC_NOTE.format(statistic=statistic) for statistic in drawn_at)


def _arm_bar(
    context: ChartContext, arm: str, value: float, interval: tuple[float, float] | None, *, group: str = ""
) -> _Bar:
    """One arm's bar, in its colour; a row naming no arm of the input by its id alone."""
    if arm in context.look.arms:
        look = context.look.arm(arm)
        return _Bar(
            id=arm,
            label=look.name,
            value=value,
            interval=interval,
            color=look.token,
            arm=arm,
            group=group,
        )
    return _Bar(id=arm, label=arm, value=value, interval=interval, arm=arm, group=group)


def _figure_bars(context: ChartContext) -> tuple[list[_Bar], Quantity, set[str]]:
    """measures, judged or configs: an arm's (or a config's) figure per row, grouped by measure where there are
    several, or, for configs, by the first factor's level."""
    report_input = context.report_input
    rows = context.rows()
    keys = drawn_keys(context.spec.kind, context.query, report_input)
    figures = {(row.key, row.arm): row.item for row in rows if isinstance(row.item, Stat)}
    statistics: set[str] = set()
    picked: list[tuple[str, str, float, tuple[float, float] | None]] = []
    for key in keys:
        arms = [arm for (on, arm) in figures if on == key]
        for arm in context.arm_order(arms):
            stat = figures[key, arm]
            read = stat_value(report_input, key, stat)
            if read is None:
                continue
            statistics.add(read[1])
            interval = figure_interval(context, key, arm, stat) if read[1] == "mean" else None
            picked.append((key, arm, read[0], interval))
    quantities = unit_quantities(context, {key: [one[2] for one in picked if one[0] == key] for key in keys})
    bars: list[_Bar] = []
    configs = {config.arm: config for config in report_input.configs} if context.query.source == "configs" else {}
    for key, arm, value, interval in picked:
        drawn = quantities[key]
        shown = (interval[0] * drawn.factor, interval[1] * drawn.factor) if interval is not None else None
        group = money_words(report_input, key, drawn) if len(keys) > 1 else None
        if arm in configs:
            first, *rest = _config_levels(context, arm)
            label = " · ".join(rest) or first
            bar = _arm_bar(context, arm, value * drawn.factor, shown, group=first if rest else (group or ""))
            bars.append(dataclasses.replace(bar, label=label, drawn=drawn, key=key))
        else:
            bar = _arm_bar(context, arm, value * drawn.factor, shown, group=group or "")
            bars.append(dataclasses.replace(bar, drawn=drawn, key=key))
    if configs:
        order = {arm: index for index, arm in enumerate(config.arm for config in report_input.configs)}
        bars.sort(key=lambda bar: (_first_level_place(context, bar.arm), order.get(bar.arm, len(order))))
    # An empty chart's axis draws no measure.
    return bars, quantities[keys[0]] if keys else context.forms.chart_quantity(""), statistics


def _config_levels(context: ChartContext, arm: str) -> list[str]:
    """A config's factor levels as a reader names them, in the factors' order."""
    config = next(config for config in context.report_input.configs if config.arm == arm)
    names = []
    for factor in context.report_input.factors:
        level = config.levels.get(factor.id)
        if level is None:
            continue
        held = next((one for one in factor.levels if one.id == level), None)
        names.append((held.name if held is not None else None) or level)
    return names


def _first_level_place(context: ChartContext, arm: str) -> int:
    factors = context.report_input.factors
    if not factors:
        return 0
    config = next(config for config in context.report_input.configs if config.arm == arm)
    ids = [level.id for level in factors[0].levels]
    level = config.levels.get(factors[0].id)
    return ids.index(level) if level in ids else len(ids)


def _scoreboard_bars(context: ChartContext) -> tuple[list[_Bar], Quantity, set[str]]:
    keys = list(context.query.measures)
    if not keys:
        raise context.refuse("a scoreboard chart names the scoreboard figures it draws, and this one names none")
    rows = {row.arm: row.item for row in context.rows() if isinstance(row.item, ScoreboardRow)}
    picked: list[tuple[str, str, float]] = []
    for key in keys:
        for arm in context.arm_order(rows):
            held = getattr(rows[arm], key)
            value = sum(held.values()) if key in _BY_CAUSE else held
            if value is None:
                continue
            if not isinstance(value, int | float):
                # A figure no bar is: the calls answered and unanswered by role (#1250), whose records hold no one
                # number, never summed into one; refused, so the page draws its table, which states them in words.
                raise context.refuse(f"{key!r} holds no one number per arm, which a bar draws")
            picked.append((key, arm, float(value)))
    # One unit: the one-unit rule (charting.unit_refusal, which the bars resolver reads first) has refused figures in
    # more than one.
    unit = figure_unit(context.report_input, keys[0], source="scoreboard")
    kind = figure_kind(context, keys[0])
    factor = context.forms.chart_quantity(unit, measure=keys[0], kind=kind).factor
    drawn = context.forms.chart_quantity(unit, [value * factor for _, _, value in picked], measure=keys[0], kind=kind)
    bars = [
        dataclasses.replace(
            _arm_bar(
                context,
                arm,
                value * drawn.factor,
                None,
                group=scoreboard_words(context.report_input, key, drawn) if len(keys) > 1 else "",
            ),
            key=key,
        )
        for key, arm, value in picked
    ]
    return bars, drawn, {"mean"}


def _slice_bars(context: ChartContext) -> tuple[list[_Bar], Quantity, set[str]]:
    """strata or tasks: each arm's figure in each slice, its slice as the bar's group (by slice, then arm)."""
    report_input = context.report_input
    slices = [row.item for row in context.rows() if isinstance(row.item, Stratum | Task)]
    keys = slice_keys(context, slices)
    allowed = set(context.query.arms) or set(context.look.arms)
    statistics: set[str] = set()
    picked: list[tuple[str, str, str, float, tuple[float, float] | None]] = []
    for key in keys:
        for item in slices:
            where = slice_name(context, item)
            for arm in context.arm_order(arm for arm in item.per_arm if arm in allowed):
                stat = item.per_arm[arm].get(key)
                read = stat_value(report_input, key, stat) if stat is not None else None
                if stat is None or read is None:
                    continue
                statistics.add(read[1])
                interval = stat_interval(stat) if read[1] == "mean" else None
                picked.append((where, key, arm, read[0], interval))
    quantities = unit_quantities(context, {key: [one[3] for one in picked if one[1] == key] for key in keys})
    bars = []
    for name, key, arm, value, interval in picked:
        drawn = quantities[key]
        shown = (interval[0] * drawn.factor, interval[1] * drawn.factor) if interval is not None else None
        where = name if len(keys) == 1 else f"{name} · {money_words(report_input, key, drawn)}"
        bar = _arm_bar(context, arm, value * drawn.factor, shown, group=where)
        bars.append(dataclasses.replace(bar, drawn=drawn, key=key))
    return bars, quantities[keys[0]], statistics


def _preference_bars(context: ChartContext) -> tuple[list[_Bar], Quantity, set[str]]:
    # A human preference is a share of raters, no measure's figure.
    drawn = context.forms.chart_quantity("percent")
    bars = []
    for row in context.rows():
        assert isinstance(row.item, PreferenceRow)
        item = row.item
        width = item.half_width
        value = float(item.prefers_control)
        interval = (value - float(width), value + float(width)) if width is not None else None
        bars.append(_Bar(id=item.id, label=item.name or item.id, value=value, interval=interval))
    return bars, drawn, {"mean"}


def _price_bars(context: ChartContext) -> tuple[list[_Bar], Quantity, set[str]]:
    """prices: a bar per step along the frontier, its price per point from zero, named by the options it moves
    between; a step whose interval is open above carries its low end, drawn as a whisker open above."""
    steps = [(row.item, row.interval) for row in context.rows() if isinstance(row.item, PriceStep)]
    monthly = any(step.monthly for step, _ in steps)
    amounts = [
        value
        for step, interval in steps
        for value in (step.value, *((step.open_from,) if step.open_from is not None else ()))
    ]
    ends = [end for _, interval in steps for end in interval or ()]
    # A price per point is a step along the frontier between two options, no one measure's figure.
    drawn = context.forms.chart_quantity("dollars" if monthly else "usd_per_1k", amounts, beside=ends)

    def name(arm: str) -> str:
        return context.look.arm(arm).name if arm in context.look.arms else arm

    bars = [
        _Bar(
            id=f"{step.first}→{step.second}",
            label=PRICE_STEP_TEMPLATE.format(first=name(step.first), second=name(step.second)),
            value=step.value * drawn.factor,
            interval=(interval[0] * drawn.factor, interval[1] * drawn.factor) if interval is not None else None,
            open_from=step.open_from * drawn.factor if step.open_from is not None else None,
        )
        for step, interval in steps
    ]
    return bars, drawn, {"mean"}


def settle_label(context: ChartContext, row: SettleRow) -> str:
    """A settle row as a reader names it, after its arm: the criterion it is settled against, and the place where it
    is not the arm's overall figure.

    :param context: The chart being resolved.
    :param row: One ``settle_cases`` row.
    :return: The label.
    """
    kind, _colon, line = row.against.partition(":")
    if row.against.startswith("criterion "):
        parts = [context.look.reader("criterion", row.against.removeprefix("criterion "))]
    elif kind == "margin":
        parts = [SETTLE_MARGIN_TEMPLATE.format(aspect=context.look.reader("aspect", line))]
    elif kind == "floor":
        aspect, _slash, floor = line.partition("/")
        parts = [
            SETTLE_FLOOR_TEMPLATE.format(
                floor=humanize("dimension", floor), aspect=context.look.reader("aspect", aspect)
            )
        ]
    else:
        parts = [row.against]
    if row.name is not None:
        parts.append(str(row.name.value))
    return " · ".join(parts)


def _settle_bars(context: ChartContext) -> tuple[list[_Bar], Quantity, set[str]]:
    """settle: a bar per arm and criterion (and place), how often a fresh run of today's size reads it on the other
    side of its line, as ``settle_cases`` reads it."""
    # How often a fresh run reads a line on its other side is a probability, no measure's figure.
    drawn = context.forms.chart_quantity("share")
    bars = []
    for row in context.rows():
        item = row.item
        assert isinstance(item, SettleRow)
        figure = item.wrong_side
        if figure is None or not isinstance(figure.value, float):
            continue
        look = context.look.arm(row.arm) if row.arm in context.look.arms else None
        label = f"{look.name if look is not None else row.arm} · {settle_label(context, item)}"
        bars.append(
            _Bar(
                id=row.label,
                label=label,
                value=figure.value * drawn.factor,
                color=look.token if look is not None else None,
                arm=row.arm,
            )
        )
    return bars, drawn, {"mean"}


def settle_notes(context: ChartContext) -> tuple[str, ...]:
    """What a settle chart or table says: a chart, what its bars are, at the level it is sized at; a table, whose
    columns name what they are, only which rate a floor on several is counted for; and either, once, that no size
    settles a row whose estimate sits exactly on its line.

    :param context: The chart being resolved, over the settle source.
    :return: The note.
    """
    rows = [(row.arm, row.item) for row in context.rows() if isinstance(row.item, SettleRow)]
    # A row on its line has no size that settles it, which is said once beneath. Its own ``what_would`` names the tool
    # call that sizes another, for the analyst: a page prints neither a call nor the ids it names.
    on_line = any(row.settles == "on_the_line" for _arm, row in rows)
    would = (SETTLE_ON_THE_LINE,) if on_line else ()
    if context.spec.kind == "table":
        several = {
            (read.arm, f"floor:{read.aspect}/{read.floor}")
            for read in context.report_input.floors
            if len(read.to_settle) > 1
        }
        return (MOST_NEEDED, *would) if any((arm, row.against) in several for arm, row in rows) else would
    levels = {str(row.level.value) for _arm, row in rows if row.level is not None}
    return (SETTLE_NOTE.format(each=SETTLE_EACH, level=", ".join(sorted(levels)) or "the snapshot's level"), *would)


def _open_steps(context: ChartContext) -> list[str]:
    """The steps a prices chart or table draws whose interval is open above, each named by its options."""

    def name(arm: str) -> str:
        return context.look.arm(arm).name if arm in context.look.arms else arm

    return [
        PRICE_STEP_TEMPLATE.format(first=name(row.item.first), second=name(row.item.second))
        for row in context.rows()
        if isinstance(row.item, PriceStep) and row.item.open_from is not None
    ]


def price_notes(context: ChartContext) -> tuple[str, ...]:
    """What a prices chart or table says of its intervals: each step open above named, where its gain's interval
    reaches zero and no price bounds it, so the reader never takes it for the firmest.

    :param context: The chart being resolved, over the prices source.
    :return: The note, or none where every step's interval is bounded or none is drawn.
    """
    named = _open_steps(context)
    if not named or not context.level:
        return ()
    return (PRICE_OPEN_NOTE.format(steps="; ".join(named)),)


def _bar_row(context: ChartContext, bar: _Bar, drawn: Quantity) -> BarRow:
    drawn = bar.drawn or drawn
    interval = bar.interval if context.level else None
    open_from = bar.open_from if context.level else None
    # A bar of no measure (a preference, a price, a settle) carries no key.
    forms, measure = context.forms, bar.key
    kind = figure_kind(context, bar.key)
    said = forms.chart_note(bar.value, drawn, measure=measure, kind=kind).text
    tip = [bar.label, said]
    if interval is not None:
        tip[1] += f", {forms.chart_interval(*interval, drawn, measure=measure, kind=kind).beside}"
    elif open_from is not None:
        tip[1] += f", {OPEN_ABOVE.format(low=forms.chart_note(open_from, drawn, measure=measure, kind=kind).text)}"
    # A cost over part of the arm's calls is a smaller total, never stated bare.
    share = priced_in_part(context.report_input, bar.arm) if drawn.unit == MONEY and bar.arm else None
    note = said + (f" ({share})" if share is not None else "")
    if share is not None:
        tip[1] += f" ({share})"
    return BarRow(
        id=bar.id,
        label=bar.label,
        value=bar.value,
        lo=interval[0] if interval is not None else open_from,
        hi=interval[1] if interval is not None else None,
        color=bar.color,
        note=note,
        tip=tip,
        group=bar.group or None,
    )


def _ends(bars: Sequence[_Bar], level: str) -> Iterator[float]:
    for bar in bars:
        yield bar.value
        if level and bar.interval is not None:
            yield from bar.interval
        if level and bar.open_from is not None:
            yield bar.open_from


def _panels(
    context: ChartContext,
    bars: Sequence[_Bar],
    drawn: Quantity,
    spans: dict[Quantity, tuple[float, float]] | None,
    logged: set[Quantity],
) -> list[BarsPanel] | None:
    """Small multiples where the plan asks for them and the chart has more than one: by arm (a panel per arm, a row
    per group), else by the bars' group (a panel per slice or task, a row per arm); where the chart draws several
    units (``spans``, each unit's span), each panel in its bars' own."""
    by = context.query.small_multiples_by
    if by == "none":
        return None
    if by == "arm":
        keyed: dict[str, list[_Bar]] = {bar.arm: [] for bar in bars if bar.arm}
        for bar in bars:
            if bar.arm:
                keyed[bar.arm].append(dataclasses.replace(bar, group=None, label=bar.group or bar.label))
        if len(keyed) < 2:
            return None
        return [
            BarsPanel(
                title=context.look.arm(arm).name if arm in context.look.arms else arm,
                color=context.look.arm(arm).token if arm in context.look.arms else None,
                rows=[_bar_row(context, bar, drawn) for bar in rows],
            )
            for arm, rows in keyed.items()
        ]
    grouped: dict[str, list[_Bar]] = {}
    for bar in bars:
        grouped.setdefault(bar.group or "", []).append(dataclasses.replace(bar, group=None))
    if len(grouped) < 2:
        return None
    panels = []
    for title, rows in grouped.items():
        own = rows[0].drawn or drawn
        # A panel of one measure on a shared axis names that measure's own format (:func:`own_fmt`).
        alone = {bar.key for bar in rows}
        mine = own_fmt(context, rows[0].key, own) if len(alone) == 1 else None
        panels.append(
            BarsPanel(
                title=label_case(title) if by == "aspect" else title,
                rows=[_bar_row(context, bar, drawn) for bar in rows],
                domain=spans[own] if spans is not None else None,
                fmt=own.fmt if spans is not None else mine,
                tick_fmt=own.tick_fmt if spans is not None else None,
                ticks=log_ticks(spans[own]) if spans is not None and own in logged else None,
                log=(own in logged) if spans is not None and own in logged else None,
                dots=True if spans is not None and own in logged else None,
            )
        )
    return panels


def _bar_spans(
    context: ChartContext, bars: Sequence[_Bar], drawn: Quantity, reference: ChartReference | None
) -> tuple[dict[Quantity, tuple[float, float]], set[Quantity]]:
    """Each quantity's span: the stored one, else from zero past every bar (and interval, and the line) drawn in it,
    or, for a magnitude whose drawn ends span more than ten times, a log axis's decades (the one log rule,
    :func:`~threetears.evals.analysis.report.parts.look.log_spread`); and the quantities drawn on a log axis."""
    spans: dict[Quantity, tuple[float, float]] = {}
    logged: set[Quantity] = set()
    for own in dict.fromkeys(bar.drawn or drawn for bar in bars):
        ends = list(_ends([bar for bar in bars if (bar.drawn or drawn) == own], context.level))
        if reference is not None and own == drawn:
            ends.append(reference.value)
        if not context.spec.domain and not own.rate and log_spread(ends):
            spans[own] = log_domain(ends)
            logged.add(own)
            continue
        domain = context.spec.domain or magnitude_domain(ends, rate=own.rate)
        spans[own] = (domain[0], domain[1])
    return spans, logged


def _bars(context: ChartContext) -> Drawn:
    source = context.query.source
    if source == "cost_sources":
        return cost_source_bars(context)
    refusal = unit_refusal(context.spec.kind, context.query, context.report_input)
    if refusal:
        raise context.refuse(refusal)
    if source in ("measures", "judged", "configs"):
        bars, drawn, statistics = _figure_bars(context)
    elif source == "scoreboard":
        bars, drawn, statistics = _scoreboard_bars(context)
    elif source in ("strata", "tasks"):
        bars, drawn, statistics = _slice_bars(context)
    elif source == "human_pref":
        bars, drawn, statistics = _preference_bars(context)
    elif source == "prices":
        bars, drawn, statistics = _price_bars(context)
    elif source == "settle":
        bars, drawn, statistics = _settle_bars(context)
    else:
        raise context.refuse(
            "bars draw measures, judged, scoreboard, strata, tasks, configs, human preference, prices, settle or cost "
            "source rows"
        )
    if not bars:
        raise context.refuse("it selects no figure to draw")
    if len({bar.group for bar in bars}) == 1:
        bars = [dataclasses.replace(bar, group=None) for bar in bars]
    reference = reference_line(context, drawn)
    spans, logged = _bar_spans(context, bars, drawn, reference)
    several = len(spans) > 1
    if several and context.spec.domain:
        raise context.refuse(STORED_SPAN_REFUSAL)
    panels = _panels(context, bars, drawn, spans if several else None, logged)
    if several and panels is None:
        raise context.refuse("its measures are in more than one unit, and it draws them on one axis")
    domain = spans[drawn]
    data = BarsChart(
        rows=None if panels is not None else [_bar_row(context, bar, drawn) for bar in bars],
        panels=panels,
        domain=domain,
        fmt=drawn.fmt,
        tick_fmt=drawn.tick_fmt,
        ticks=log_ticks(domain) if drawn in logged else None,
        log=True if drawn in logged else None,
        dots=True if drawn in logged else None,
        level=context.level if any(bar.interval is not None or bar.open_from is not None for bar in bars) else None,
        reference=reference,
        emphasis=context.emphasis,
    )
    # The rows drawn as dots on a log axis: an open mark among them is one with no interval, which a caption says.
    dotted = [row for row in data.rows or [] if data.log] + [
        row
        for panel in data.panels or []
        if (panel.log if panel.log is not None else data.log)
        for row in panel.rows or []
    ]
    open_marks = any(row.lo is None for row in dotted)
    notes = (
        *_statistic_note(statistics),
        *((LOG_X_NOTE,) if logged else ()),
        *((OPEN_MARKS_NOTE,) if open_marks else ()),
        *computed_notes(context),
    )
    if source == "settle":
        notes = (*notes, *settle_notes(context))
    if source == "prices":
        notes = (
            *notes,
            PRICE_STEP_NOTES[
                any(isinstance(row.item, PriceStep) and row.item.monthly for row in context.rows())
            ].format(per=per_count(cost_basis(context.report_input).noun, drawn.counted or 1000)),
            *price_notes(context),
        )
    money = {(bar.key, bar.drawn or drawn) for bar in bars if bar.key}
    return money_drawn(context, data, notes, money=sorted(money, key=lambda pair: pair[0]))


# --- lines ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Line:
    arm: str
    values: list[float]
    bands: list[tuple[float, float]] | None


def _slice_lines(context: ChartContext) -> tuple[list[str], list[_Line], Quantity, list[str]]:
    report_input = context.report_input
    slices = [row.item for row in context.rows() if isinstance(row.item, Stratum | Task)]
    keys = slice_keys(context, slices)
    if len(keys) != 1:
        raise context.refuse(f"a line chart reads one measure, and the query names {keys}")
    (key,) = keys
    categories = [slice_name(context, item) for item in slices]
    allowed = list(context.query.arms) or list(context.look.arms)
    lines: list[_Line] = []
    missing: list[str] = []
    for arm in context.arm_order(allowed):
        stats = [item.per_arm.get(arm, {}).get(key) for item in slices]
        reads = [stat_value(report_input, key, stat) if stat is not None else None for stat in stats]
        if any(read is None for read in reads):
            gaps = [name for name, read in zip(categories, reads, strict=True) if read is None]
            if len(gaps) < len(categories):
                missing += [f"{_arm_name(context, arm)}, {gap}" for gap in gaps]
            continue
        intervals = [stat_interval(stat) if stat is not None else None for stat in stats]
        bands = [band for band in intervals if band is not None]
        lines.append(
            _Line(
                arm=arm,
                values=[read[0] for read in reads if read is not None],
                bands=bands if len(bands) == len(stats) else None,
            )
        )
    unit, kind = figure_unit(report_input, key), figure_kind(context, key)
    factor = context.forms.chart_quantity(unit, measure=key, kind=kind).factor
    values = [value * factor for line in lines for value in line.values]
    return categories, lines, context.forms.chart_quantity(unit, values, measure=key, kind=kind), missing


def _arm_name(context: ChartContext, arm: str) -> str:
    return context.look.arm(arm).name if arm in context.look.arms else arm


def _figure_lines(context: ChartContext) -> tuple[list[str], list[_Line], Quantity, list[str]]:
    """measures or judged: a measure's bins, each arm's share in each; else the aspects it is read on."""
    report_input = context.report_input
    keys = list(dict.fromkeys([*context.query.measures, *(row.key for row in context.rows())]))
    if len(keys) != 1:
        raise context.refuse(f"a line chart reads one measure, and the query selects {keys}")
    (key,) = keys
    arms = context.arm_order(dict.fromkeys(row.arm for row in context.rows()))
    measure = report_input.measures.get(key)
    if isinstance(measure, Measure) and measure.bins:
        categories = [level.name or level.id for level in measure.bins]
        lines = []
        for arm in arms:
            stat = figure_stat(report_input, key, arm, context.query.aspect)
            if stat is not None and stat.shares is not None and len(stat.shares) == len(categories):
                lines.append(_Line(arm=arm, values=[float(share) for share in stat.shares], bands=None))
        values = [value for line in lines for value in line.values]
        # Each arm's share in each of the measure's bins.
        drawn = context.forms.chart_quantity("percent", values, measure=key, kind=figure_kind(context, key))
        return categories, lines, drawn, []
    # The lead aspect's figures are the measure's own (per_arm: the first asked aspect, else the first); any other
    # aspect is a point of the x only where the measure holds its figures there (by_aspect), never the lead's again.
    table = report_input.measures.get(key) or report_input.judged.get(key)
    if table is None or not report_input.aspects:
        raise context.refuse(f"lines over the aspects read a measure's figures on each, and {key!r} holds none")
    lead = next((aspect for aspect in report_input.aspects if aspect.asked), report_input.aspects[0])
    others = [aspect.id for aspect in report_input.aspects if aspect.id != lead.id and aspect.id in table.by_aspect]
    aspects = [lead.id, *others]
    categories = [context.look.reader("aspect", aspect) for aspect in aspects]
    lines = []
    missing: list[str] = []
    for arm in arms:
        reads = []
        for aspect in aspects:
            stat = table.per_arm.get(arm) if aspect == lead.id else table.by_aspect[aspect].get(arm)
            reads.append(stat_value(report_input, key, stat) if stat is not None else None)
        if any(read is None for read in reads):
            missing.append(_arm_name(context, arm))
            continue
        lines.append(_Line(arm=arm, values=[read[0] for read in reads if read is not None], bands=None))
    unit, kind = figure_unit(report_input, key), figure_kind(context, key)
    factor = context.forms.chart_quantity(unit, measure=key, kind=kind).factor
    values = [value * factor for line in lines for value in line.values]
    return categories, lines, context.forms.chart_quantity(unit, values, measure=key, kind=kind), missing


def _lines(context: ChartContext) -> Drawn:
    source = context.query.source
    if source in ("strata", "tasks"):
        categories, lines, drawn, missing = _slice_lines(context)
    elif source in ("measures", "judged"):
        categories, lines, drawn, missing = _figure_lines(context)
    else:
        raise context.refuse("lines draw strata, tasks, measures or judged")
    if not lines:
        raise context.refuse("no arm holds a figure at every point of its x")
    banded = bool(context.level) and len(lines) <= _MOST_BANDS and all(line.bands for line in lines)
    series = []
    ends: list[float] = []
    for line in lines:
        values = [value * drawn.factor for value in line.values]
        ends += values
        bands = [(low * drawn.factor, high * drawn.factor) for low, high in line.bands or []] if banded else None
        if bands:
            ends += [end for band in bands for end in band]
        arm = context.look.arm(line.arm) if line.arm in context.look.arms else None
        series.append(
            LineSeries(
                name=arm.label if arm is not None else line.arm,
                end_label=arm.name if arm is not None else line.arm,
                values=values,
                color=arm.token if arm is not None else None,
                lo=[low for low, _ in bands] if bands else None,
                hi=[high for _, high in bands] if bands else None,
                strong=True if line.arm == context.emphasis else None,
            )
        )
    domain = context.spec.domain or band_domain(ends, drawn)
    data = LinesChart(
        categories=categories,
        series=series,
        domain=(domain[0], domain[1]),
        fmt=drawn.fmt,
        level=context.level if banded else None,
    )
    keys = list(dict.fromkeys([*context.query.measures, *(row.key for row in context.rows() if row.key)]))
    return money_drawn(context, data, missing_note(missing), money=[(keys[0], drawn)] if keys else [])


#: The kinds this module resolves.
RESOLVERS: dict[str, KindResolver] = {"bars": _bars, "lines": _lines}
