"""The checks a campaign graded that no pass is made of, each once, over every aspect that graded it.

An aspect that declares its pass checks (``AspectDesign.pass_checks``) leaves its other checks out of the pass. Each of
them is still a result a reader wants, and usually the same one on several aspects, so it is stated once a campaign: how
many of an arm's trials held it, and its rate with each aspect weighed alike, as every figure a campaign states across
its aspects is (``CampaignReadings.aggregate``). An arm that a check did not grade on one of those aspects has no such
rate: a rate over the rest is another question's answer.

Nothing here is tested, and none of it decides anything.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.cells import split_arms

__all__ = ["AlsoGradedArm", "AlsoGradedCheck", "also_graded"]


@dataclass(frozen=True)
class AlsoGradedArm:
    """How often one arm held one such check.

    :ivar passed: Trials that held it, over the aspects the check graded the arm on.
    :ivar graded: Trials it graded there.
    :ivar rate: The mean of the aspects' own shares, 0 to 1; None where ``missing`` or ``apart`` names any.
    :ivar missing: The aspects it graded another arm on and not this one, by label.
    :ivar apart: The aspects it graded the arm on whose cells keep the arm's results apart, so it has no one count there.
    """

    passed: int
    graded: int
    rate: float | None
    missing: tuple[str, ...]
    apart: tuple[str, ...] = ()


@dataclass(frozen=True)
class AlsoGradedCheck:
    """One check no pass is made of on the aspects named.

    :ivar name: The check's measure key, or the judged dimension's name.
    :ivar aspects: The aspects that leave it out of their pass and graded it, by label.
    :ivar arms: Each arm it graded, by variant key.
    """

    name: str
    aspects: tuple[str, ...]
    arms: dict[str, AlsoGradedArm]


def also_graded(bundles: Sequence[AnalysisContextBundle]) -> list[AlsoGradedCheck]:
    """Each check some aspect's declared pass leaves out, by name, pooled over the aspects that do.

    An arm the cells keep apart on a coordinate of its identity has no one count on that aspect, so none is read there
    and the aspect is named as one that keeps it apart: the check did grade it.

    :param bundles: Each aspect's evidence, in the campaign's order.
    :return: The checks; empty where no aspect declares its pass checks.
    """
    counts: dict[str, dict[str, dict[str, tuple[int, int]]]] = {}
    apart: set[tuple[str, str, str]] = set()
    for bundle in bundles:
        split = split_arms(bundle.cells)
        for board in bundle.scoreboard:
            for check in board.outside_checks:
                if board.variant_key in split:
                    apart.add((check.name, bundle.aspect, board.variant_key))
                    continue
                on = counts.setdefault(check.name, {}).setdefault(bundle.aspect, {})
                on[board.variant_key] = (check.passed, check.graded)
    return [
        AlsoGradedCheck(
            name=name,
            aspects=tuple(by_aspect),
            arms={
                arm: _pooled(
                    [(aspect, on.get(arm)) for aspect, on in by_aspect.items()],
                    {aspect for aspect in by_aspect if (name, aspect, arm) in apart},
                )
                for arm in dict.fromkeys(arm for on in by_aspect.values() for arm in on)
            },
        )
        for name, by_aspect in sorted(counts.items())
    ]


def _pooled(on: Sequence[tuple[str, tuple[int, int] | None]], apart: Collection[str]) -> AlsoGradedArm:
    held = [counted for _, counted in on if counted is not None]
    uncounted = [aspect for aspect, counted in on if counted is None]
    return AlsoGradedArm(
        passed=sum(passed for passed, _ in held),
        graded=sum(graded for _, graded in held),
        rate=None if uncounted else math.fsum(passed / graded for passed, graded in held) / len(held),
        missing=tuple(aspect for aspect in uncounted if aspect not in apart),
        apart=tuple(aspect for aspect in uncounted if aspect in apart),
    )
