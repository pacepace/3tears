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

from threetears.evals.analysis.report.keys.figure import Figure
from threetears.evals.analysis.report.keys.reads import _the_page_s_cost
from threetears.evals.analysis.report.keys.settle import _ON_ASPECT, _family_of
from threetears.evals.analysis.report.keys.vocabulary import (
    _Family,
    _Ids,
    _Statistic,
    _Word,
    _control,
    _number,
    _unstated,
)
from threetears.evals.analysis.report_input import CostSource, ReportInput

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
    return keys


def _arms(report_input: ReportInput, prior: tuple[str, ...]) -> list[str]:
    return list(report_input.cost_sources.get(prior[0], {}))


def _cost_source(report_input: ReportInput, values: tuple[str, ...], path: str) -> Figure:
    aspect, arm, named = values
    source, _, field = named.partition(".")
    part: CostSource = getattr(report_input.cost_sources[aspect][arm], source)
    if not field:
        return _number(path, part.usd, "what the source cost, which nobody priced", "usd")
    if field == "unpriced":
        return _number(path, part.unpriced, "the replies with a call nobody priced", "count")
    control = _control(report_input)
    if control is not None and arm == control.id:
        raise _unstated(path, "reads an arm's cost gap against the control, and names the control")
    if field == "change":
        return _number(path, part.change, "the source's dollars less the control's", "usd", change=True)
    if field == "luck":
        return replace(_number(path, part.luck, "how often luck alone would give the source's gap", "share"), luck=True)
    return _number(path, part.gap_share, "the source's share of the cost gap", "share", whole=True)


#: The family of an arm's cost by source: each source's dollars, then each figure beside it, as one key's last part, so
#: the grammar lists every one it reads.
COST_SOURCE_FAMILY: Final[_Family] = _family_of(
    *_ON_ASPECT,
    _Word("cost_source"),
    _Ids("<arm>", _arms),
    _Statistic(
        (*COST_SOURCE_NAMES, *(f"{source}.{field}" for source in COST_SOURCE_NAMES for field in _FIELDS)), "<source>"
    ),
    what="what an arm's production cost is made of on one aspect, so a cost gap is explained by what spent it: each "
    f"source's dollars ({_SOURCES_SAID}), the first three summing to the arm's cost, then beside each its `change` from "
    "the control's, that change's `luck`, its `gap_share`, the share of the whole gap it is (stated only where luck would "
    "not easily give the gap and no source moved far the other way: where it is refused, say each source's change), and "
    "`unpriced`, the replies with a call nobody priced (its dollars are then at least what is stated, and no share is)",
    resolve=_cost_source,
    derived_statistics=tuple(f"{source}.gap_share" for source in COST_SOURCE_NAMES),
    # A source's dollars are a part of the page's cost, held under its measure as the results table holds them.
    ledger_as=_the_page_s_cost(*COST_SOURCE_NAMES),
    example="aspects.answers.cost_source.fast.v2.tools.gap_share",
)

__all__ = ["COST_SOURCE_FAMILY", "COST_SOURCE_NAMES", "cost_source_keys"]
