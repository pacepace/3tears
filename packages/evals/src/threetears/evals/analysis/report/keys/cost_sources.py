"""The figure keys of what an arm's cost is made of: each source's dollars per reply, and its part of the cost gap.

An arm's production cost is one number a reader cannot act on until they know who spent it. These keys read the split
the input holds beside it (``ReportInput.cost_sources``), so a sentence can say what a cost gap is made of ("searches
and fact-checking are 92% of the difference") from a figure, never from a guess at the provider.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Final

from threetears.evals.analysis.report.keys.figure import MULTIPLE_UNIT, Figure
from threetears.evals.analysis.report.cost_unit import MoneySet
from threetears.evals.analysis.report.keys.reads import _the_page_s_cost, cost_set
from threetears.evals.analysis.report.keys.settle import _ON_ASPECT, _family_of
from threetears.evals.analysis.report.keys.vocabulary import (
    _Family,
    _Ids,
    _Statistic,
    _Word,
    _number,
    _unstated,
)
from threetears.evals.analysis.report_input import CostSource, ReportInput
from threetears.evals.analysis.report_margins import aspect_board
from threetears.evals.kernel.spend import priced_at_set_rate

#: What a reader calls each source of an arm's cost, in the order they are listed; ``tools`` is the last two together.
COST_SOURCE_NAMES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "candidate": "its own calls",
        "inner_agent": "models its tools call",
        "external": "paid tools",
        "tools": "its tools, and the models they call",
    }
)

#: What a source's keys read beside its dollars.
_FIELDS = ("change", "gap_share", "luck", "unpriced")

#: The one figure read on the paid tools alone: the arm's cost as a multiple of the control's with that spend left out
#: of both. Theirs is the one source whose price can be a rate somebody chose, so it is the one a reader would take out.
_TIMES_WITHOUT = "external.times_without"

_SOURCES_SAID = "; ".join(f"`{source}`: {name}" for source, name in COST_SOURCE_NAMES.items())


def cost_source_keys(report_input: ReportInput, aspect: str, arm: str) -> list[str]:
    """The keys of one arm's cost by source on one aspect: each source's dollars, then every figure held beside it.

    :param report_input: The report input.
    :param aspect: The aspect, by id.
    :param arm: The arm, by id.
    :return: The keys, each resolvable; empty where the input holds no split there.
    """
    held = report_input.cost_sources.get(aspect, {}).get(arm)
    if held is None:
        return []
    keys: list[str] = []
    for source in COST_SOURCE_NAMES:
        part: CostSource = getattr(held, source)
        stem = f"aspects.{aspect}.cost_source.{arm}.{source}"
        keys += [stem] if part.usd is not None else []
        keys += [
            f"{stem}.{field}"
            for field in _FIELDS
            if (part.unpriced > 0 if field == "unpriced" else getattr(part, field) is not None)
        ]
        if source == "external" and _times_without(report_input, aspect, arm) is not None:
            keys.append(f"aspects.{aspect}.cost_source.{arm}.{_TIMES_WITHOUT}")
    return keys


def _times_without(report_input: ReportInput, aspect: str, arm: str) -> float | None:
    """An arm's cost over the control's (with none, the reference arm's) with the paid tools left out of both; None on
    that arm, and where either
    arm's own calls or its tools' models spent nothing or made a call nobody priced."""
    control = report_input.base_arm
    held = report_input.cost_sources[aspect]
    if control is None or arm == control.id or control.id not in held:
        return None
    spent: list[float] = []
    for one in (held[arm], held[control.id]):
        parts = (one.candidate, one.inner_agent)
        if any(part.usd is None or part.unpriced for part in parts):
            return None
        spent.append(sum(float(part.usd) for part in parts if part.usd is not None))
    return spent[0] / spent[1] if all(amount > 0 for amount in spent) else None


def set_rate_tools(report_input: ReportInput, aspect: str, arm: str) -> tuple[str, ...]:
    """The paid tools an arm's cost on one aspect prices at a rate the team set, not at what a provider charged.

    :param report_input: The report input.
    :param aspect: The aspect, by id.
    :param arm: The arm, by id.
    :return: Each tool's provider; empty where every charge was reported, or the arm spent nothing on paid tools.
    """
    held = report_input.cost_sources.get(aspect, {}).get(arm)
    row = aspect_board(report_input, aspect).get(arm)
    if held is None or not held.external.usd or row is None or row.pricing is None:
        return ()
    return priced_at_set_rate(row.pricing.sources, row.pricing.tool_providers)


def cost_source_set(report_input: ReportInput) -> MoneySet:
    """What every surface of the cost sources scales their dollars with
    (:func:`~threetears.evals.analysis.report.cost_unit.money_ruler`): the page's cost, which they add up to, so a
    source is drawn per the count its whole is, with every source's dollars and change beside it.

    :param report_input: The report input.
    :return: The set, per reply.
    """
    cost = cost_set(report_input).times(1 / 1000)
    parts = [
        getattr(split, source)
        for arms in report_input.cost_sources.values()
        for split in arms.values()
        for source in COST_SOURCE_NAMES
    ]
    said = [float(one) for part in parts for one in (part.usd, part.change) if one is not None]
    return MoneySet(cost.amounts or tuple(said), (*cost.beside, *said))


def set_rate_said(report_input: ReportInput, aspect: str, arm: str) -> str | None:
    """What an analyst is told beside an arm's cost whose paid tools were priced at a rate the team set.

    :param report_input: The report input.
    :param aspect: The aspect, by id.
    :param arm: The arm, by id.
    :return: The sentence, naming the figure that leaves that spend out where one is held; None where no rate was set.
    """
    tools = set_rate_tools(report_input, aspect, arm)
    if not tools:
        return None
    said = f"external ({', '.join(tools)}) is priced at a rate the team set, not at what a provider charged"
    if _times_without(report_input, aspect, arm) is None:
        return said
    return f"{said}: external.times_without is the arm's cost over the control's with it left out of both"


def _arms(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    return list(report_input.cost_sources.get(prior[0], {}))


def _cost_source(report_input: ReportInput, values: tuple[str, ...], path: str) -> Figure:
    aspect, arm, named = values
    if named == _TIMES_WITHOUT:
        what = "the arm's cost over the control's without paid tools, which the input's figures do not give"
        return _number(path, _times_without(report_input, aspect, arm), what, "plain", unit=MULTIPLE_UNIT)
    source, _, field = named.partition(".")
    part: CostSource = getattr(report_input.cost_sources[aspect][arm], source)
    if not field:
        return _number(path, part.usd, "what the source cost, which nobody priced", "usd")
    if field == "unpriced":
        return _number(path, part.unpriced, "the replies with a call nobody priced", "count")
    base = report_input.base_arm
    if base is not None and arm == base.id:
        named = "the control" if base.role == "control" else "the reference arm"
        raise _unstated(path, f"reads an arm's cost gap against {named}, and names {named}")
    if field == "change":
        return _number(path, part.change, "the source's dollars less the control's", "usd", change=True)
    if field == "luck":
        read = _number(path, part.luck, "how often luck alone would give the source's gap", "share")
        # No campaign is decided on a part of its cost.
        decides = any(one.luck_over is not None for one in report_input.contrasts)
        return replace(read, luck=True, luck_lead=decides)
    return _number(path, part.gap_share, "the source's share of the cost gap", "share", whole=True)


#: The family of an arm's cost by source: each source's dollars, then each figure beside it, as one key's last part, so
#: the grammar lists every one it reads.
COST_SOURCE_FAMILY: Final[_Family] = _family_of(
    *_ON_ASPECT,
    _Word("cost_source"),
    _Ids("<arm>", _arms),
    _Statistic(
        (
            *COST_SOURCE_NAMES,
            *(f"{source}.{field}" for source in COST_SOURCE_NAMES for field in _FIELDS),
            _TIMES_WITHOUT,
        ),
        "<source>",
    ),
    what="what an arm's production cost is made of on one aspect, so a cost gap is explained by what spent it: each "
    f"source's dollars ({_SOURCES_SAID}), the first three summing to the arm's cost, then beside each its `change` from "
    "the control's, that change's `luck`, its `gap_share`, the share of the whole gap it is (stated only where luck is "
    "measured and would not easily give the gap and no source moved far the other way: where it is refused, say each source's change), and "
    "`unpriced`, the replies with a call nobody priced (its dollars are then at least what is stated, and no share is); "
    "`external.times_without` is the arm's cost over the control's with paid tools left out of both",
    resolve=_cost_source,
    derived_statistics=(*(f"{source}.gap_share" for source in COST_SOURCE_NAMES), _TIMES_WITHOUT),
    # A source's dollars are a part of the page's cost, held under its measure as the results table holds them.
    ledger_as=_the_page_s_cost(*COST_SOURCE_NAMES),
    scaled_with=lambda ri, _values: cost_source_set(ri),
    example="aspects.answers.cost_source.fast.v2.tools.gap_share",
)

__all__ = [
    "COST_SOURCE_FAMILY",
    "COST_SOURCE_NAMES",
    "cost_source_keys",
    "cost_source_set",
    "set_rate_said",
    "set_rate_tools",
]
