"""The block of what an arm's cost is made of: under each source, every arm's dollars, the control's bar beside each other's.

A claim that one source makes most of a cost gap needs the reader to see that source's two bars apart and the others'
level, so the bars are grouped by source, never stacked by arm: a stack sets only its first part on a common line. The
source the arms differ on most comes first, and every bar prints its amount; a compared arm's adds its change from the
control and that change's share of the whole gap, where one is stated. The bars stay on one linear axis from zero
however far apart the amounts are, since they are parts of one sum and a log axis would hide which part is large.

An aspect is a panel, on one axis across them. The three sources drawn sum to the arm's cost; ``tools``, two of them
together, is never drawn beside its own parts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from threetears.evals.analysis.analyst.cited import cite_if
from threetears.evals.analysis.bundle.schema import FLOOR_COST_MEASURE
from threetears.evals.analysis.report.charts import BarRow, BarsChart, BarsPanel, LuckRead
from threetears.evals.analysis.report.keys.cost_sources import COST_SOURCE_NAMES, cost_source_set, set_rate_tools
from threetears.evals.analysis.report.keys.names import reader_name
from threetears.evals.analysis.report.luck_words import LUCK_UNKNOWN, LUCK_WITHHELD, luck_said
from threetears.evals.analysis.report.parts.charting import ChartContext, Drawn, figure_kind, money_drawn
from threetears.evals.analysis.report.parts.look import Quantity, magnitude_domain
from threetears.evals.analysis.report.parts.words import GAP_SHARE_TEMPLATE, SET_RATE_NOTE, UNPRICED_SOURCES_NOTE
from threetears.evals.analysis.report.rows import CostSplit
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import CostSource, Number, ReportInput

__all__ = ["cost_parts", "cost_source_bars", "cost_source_notes"]

#: The figure a source's dollars are a part of, whose number form they are drawn in.
_COST: Final = "reply_cost_usd"

#: The sources that sum to an arm's cost.
_PARTS: Final = tuple(source for source in COST_SOURCE_NAMES if source != "tools")


@dataclass(frozen=True)
class CostPart:
    """One source of one arm's cost on one aspect, as the block prints it.

    :ivar source: What a reader calls the source.
    :ivar aspect: The aspect's reader name.
    :ivar arm: The arm, by id.
    :ivar value: Its dollars, as drawn.
    :ivar said: Those dollars as printed.
    :ivar change: Its change from the control's as printed; empty where none is held.
    :ivar share: Its share of the cost gap as printed; empty where none is stated.
    :ivar luck: How often luck alone would give the change, in words, or that it is not measured, and why where the cost's
        own is withheld; empty where no change is held.
    """

    source: str
    aspect: str
    arm: str
    value: float
    said: str
    change: str
    share: str
    luck: str


def _splits(context: ChartContext) -> list[CostSplit]:
    splits = [row.item for row in context.rows() if isinstance(row.item, CostSplit)]
    place = {arm: index for index, arm in enumerate(context.arm_order(split.arm for split in splits))}
    return sorted(splits, key=lambda split: place[split.arm])


def _amount(value: Number | None) -> float:
    return float(value) if value is not None else 0.0


def _ordered_sources(splits: list[CostSplit]) -> list[str]:
    """The sources, the one the arms' costs differ on most first; by what each spent where no change is held."""

    def moved(source: str) -> tuple[float, float]:
        parts: list[CostSource] = [getattr(split.sources, source) for split in splits]
        return sum(abs(_amount(part.change)) for part in parts), sum(_amount(part.usd) for part in parts)

    return sorted(_PARTS, key=moved, reverse=True)


def _drawn(context: ChartContext, splits: list[CostSplit]) -> tuple[Quantity, Quantity]:
    """How the amounts are drawn, on the ruler of the cost they add up to
    (:func:`~threetears.evals.analysis.report.keys.cost_sources.cost_source_set`), and the changes between them on the
    same one."""
    kind = figure_kind(context, _COST)
    factor = context.forms.chart_quantity("usd", measure=_COST, kind=kind).factor
    held = cost_source_set(context.report_input).times(factor)
    drawn = context.forms.chart_quantity("usd", held.amounts, measure=_COST, kind=kind, beside=held.beside)
    return drawn, context.forms.chart_changes(drawn)


def _luck_words(report_input: ReportInput, split: CostSplit, part: CostSource) -> str:
    """How often luck alone would give a source's change, in words; where it is not measured, for the reason the arm's
    whole cost gives in its own contrast."""
    if part.luck is not None:
        return luck_said(float(part.luck))
    withheld = next(
        (
            one.luck_withheld
            for one in report_input.every_contrast
            if (one.aspect, one.arm, one.measure) == (split.aspect, split.arm, FLOOR_COST_MEASURE)
            and one.luck_withheld is not None
        ),
        None,
    )
    return LUCK_UNKNOWN if withheld is None else LUCK_WITHHELD[withheld].short


def cost_parts(context: ChartContext) -> list[CostPart]:
    """Every source of every arm's cost the chart reads: by source, then aspect, then arm in the chart's order.

    :param context: The chart being resolved, over the cost sources.
    :return: The parts; a source an arm made calls to and nobody priced has none, which a note says.
    """
    report_input, forms = context.report_input, context.forms
    splits = _splits(context)
    drawn, moved = _drawn(context, splits)
    kind = figure_kind(context, _COST)
    parts: list[CostPart] = []
    for source in _ordered_sources(splits):
        for aspect in dict.fromkeys(split.aspect for split in splits):
            for split in splits:
                part: CostSource = getattr(split.sources, source)
                if split.aspect != aspect or part.usd is None:
                    continue
                value = float(part.usd) * drawn.factor
                change = share = luck = ""
                if part.change is not None:
                    change = forms.chart_note(float(part.change) * moved.factor, moved, measure=_COST, kind=kind).text
                    key = f"aspects.{aspect}.cost_source.{split.arm}.{source}.gap_share"
                    held = cite_if(key, report_input, forms=forms)
                    share = held.reads if held is not None else ""
                    luck = _luck_words(report_input, split, part)
                said = forms.chart_note(value, drawn, measure=_COST, kind=kind).text
                parts.append(
                    CostPart(
                        source=label_case(COST_SOURCE_NAMES[source]),
                        aspect=reader_name("aspect", aspect, report_input),
                        arm=split.arm,
                        value=value,
                        said=f"at least {said}" if part.unpriced else said,
                        change=change,
                        share=share,
                        luck=luck,
                    )
                )
    return parts


def cost_source_notes(context: ChartContext) -> tuple[str, ...]:
    """What a cost split says under it: that its paid tools were priced at a rate the team set, and which calls nobody
    priced.

    :param context: The chart being resolved, over the cost sources.
    :return: The notes; none where every charge was reported.
    """
    splits = _splits(context)
    tools = sorted({t for split in splits for t in set_rate_tools(context.report_input, split.aspect, split.arm)})
    unpriced = dict.fromkeys(
        f"{context.look.arm(split.arm).name}, {COST_SOURCE_NAMES[source]}"
        for split in splits
        for source in _PARTS
        if getattr(split.sources, source).unpriced
    )
    return (
        *((SET_RATE_NOTE.format(tools=", ".join(tools)),) if tools else ()),
        *((UNPRICED_SOURCES_NOTE.format(where="; ".join(unpriced)),) if unpriced else ()),
    )


def _row(context: ChartContext, part: CostPart) -> BarRow:
    look = context.look.arm(part.arm)
    # A source that moved a little the other way counts for none of the gap, which its change says without a share.
    shared = part.share not in ("", "0%")
    moved = GAP_SHARE_TEMPLATE.format(change=part.change, share=part.share) if shared else part.change
    return BarRow(
        id=part.arm,
        label=look.name,
        value=part.value,
        color=look.token,
        note=f"{part.said} ({moved})" if moved else part.said,
        short_note=part.said,
        value_text=part.said,
        tip=[f"{part.source}, {look.name}", part.said, *([moved] if moved else [])],
        group=part.source,
        read=LuckRead(said=part.luck, so=moved) if moved else None,
    )


def cost_source_bars(context: ChartContext) -> Drawn:
    """Draw each arm's cost by source: a group of bars per source, a panel per aspect.

    :param context: The chart being resolved.
    :return: The chart, what its dollars are per in its head.
    :raises UnresolvableReference: It repeats its panel by something other than the aspect, or no source is priced.
    """
    if context.query.small_multiples_by not in ("none", "aspect"):
        raise context.refuse("a cost split has a panel per aspect and no other: set small_multiples_by to 'none'")
    parts = cost_parts(context)
    if not parts:
        raise context.refuse("no source of any arm's cost it reads was priced")
    drawn, _moved = _drawn(context, _splits(context))
    aspects = list(dict.fromkeys(part.aspect for part in parts))
    rows = {aspect: [_row(context, part) for part in parts if part.aspect == aspect] for aspect in aspects}
    data = BarsChart(
        rows=rows[aspects[0]] if len(aspects) == 1 else None,
        panels=[BarsPanel(title=label_case(aspect), rows=rows[aspect]) for aspect in aspects] if len(aspects) > 1 else None,
        domain=magnitude_domain([part.value for part in parts]),
        fmt=drawn.fmt,
        tick_fmt=drawn.tick_fmt,
        emphasis=context.emphasis,
    )
    return money_drawn(context, data, cost_source_notes(context), money=[(_COST, drawn)])
