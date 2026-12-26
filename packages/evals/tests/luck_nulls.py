"""Comparisons of two identical arms, read by the luck figure (:mod:`threetears.evals.analysis.luck`): what the
statistics certification counts its luck claims on (``stats_certificate.py``).

The figure says how often two identical arms would differ by at least what was observed, so between identical arms it
must read 5% or less (where a page shows a gap) in at most 5% of comparisons, and 10% or less (up to where it says
"likely, not shown") in at most 10%. It is read here on the package's own functions over paired per-case values, as
:func:`~threetears.evals.analysis.comparison_luck.luck_read` reads them, and only where a page would show it: a
comparison whose arms average too different numbers of trials (:func:`~threetears.evals.analysis.luck.luck_misled`) is
drawn and not counted. The arms are identical on every case, on six families of data:

- **pass/fail**: one trial a case, both arms passing at one share drawn from 0.2 to 0.7 per case;
- **shares**: the share of three trials passed, at one share drawn from 0.1 to 0.6 per case;
- **scores**: the mean of three trials' whole scores of 1 to 5, about one level drawn per case;
- **costs**: the mean of three trials' costs, each log-normal (sigma 1.5) about one level drawn per case: skewed, and on
  no shared step, so past sixteen cases the figure reads the smaller differences as one normal sum;
- **shares, trials lost** and **costs, trials lost**: six trials a case, the compared arm losing each with one chance
  drawn from 0 to a half per comparison and keeping at least one: a rare pass (a share from 0.02 to 0.15), or the same
  costs.

Unpaired arms get no figure, so nothing is counted of them. Each comparison is seeded by its family, its cases and its
index alone (``luck-<family>-<cases>-<index>``), so a count is reproducible.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from threetears.evals.analysis.luck import LUCK_EDGE, luck_misled, luck_p, luck_range
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA

#: The families of identical arms (the module docstring).
Family = Literal["passfail", "shares", "scores", "costs", "shares-lost", "costs-lost"]

#: Each family in the words a claim says it in.
FAMILIES: Final[dict[Family, str]] = {
    "passfail": "one pass/fail trial a case",
    "shares": "the share of three trials passed",
    "scores": "the mean of three whole scores of 1 to 5",
    "costs": "the mean of three skewed costs (log-normal, sigma 1.5)",
    "shares-lost": "the share of six trials passed, a rare pass, one arm losing trials at random",
    "costs-lost": "the mean of six skewed costs (log-normal, sigma 1.5), one arm losing trials at random",
}

#: The families whose values share no step: nothing ties, so the figure's rate reaches the level it states.
UNTIED: Final[frozenset[Family]] = frozenset({"costs", "costs-lost"})

#: The families with trials lost: some comparisons are withheld, so more are drawn.
LOST: Final[frozenset[Family]] = frozenset({"shares-lost", "costs-lost"})

#: The families the range is read on; a trial lost changes what the values are, not how the range reads them.
RANGED: Final[tuple[Family, ...]] = ("passfail", "shares", "scores", "costs")

#: How many cases a comparison has: few, where every pattern is counted, and many, where costs are not.
CASES: Final[tuple[int, ...]] = (12, 40)

#: The edges of a page's "shown" and of its "likely, not shown".
SHOWN_EDGE: Final = SIGNIFICANCE_ALPHA
LIKELY_EDGE: Final = LUCK_EDGE

#: What is added to every one of the compared arm's values where the range is held to a known difference, by family.
SHIFTS: Final[dict[Family, float]] = {"scores": 1.0 / 3.0, "costs": 0.05}


@dataclass(frozen=True)
class Drawn:
    """One comparison's per-case values, and how many trials each averages, control then compared arm."""

    values: tuple[list[float], list[float]]
    trials: tuple[list[int], list[int]]


def _value(family: Family, level: float, trials: int, draw: random.Random) -> float:
    """One arm's value on a case at ``level``, over ``trials`` trials."""
    if family == "scores":
        return sum(min(5, max(1, round(draw.gauss(level, 1.0)))) for _ in range(trials)) / trials
    if family in UNTIED:
        return math.fsum(draw.lognormvariate(level, 1.5) for _ in range(trials)) / trials
    return sum(draw.random() < level for _ in range(trials)) / trials


def _level(family: Family, draw: random.Random) -> float:
    """What both arms are drawn about on one case."""
    if family == "scores":
        return draw.uniform(2.0, 4.5)
    if family in UNTIED:
        return draw.gauss(-4.0, 1.0)
    low, high = {"passfail": (0.2, 0.7), "shares": (0.1, 0.6)}.get(family, (0.02, 0.15))
    return draw.uniform(low, high)


def comparison(family: Family, cases: int, index: int) -> Drawn:
    """Two identical arms over ``cases`` cases."""
    draw = random.Random(f"luck-{family}-{cases}-{index}")
    planned = 6 if family in LOST else 1 if family == "passfail" else 3
    chance = draw.uniform(0.0, 0.5) if family in LOST else 0.0
    control_trials = [planned] * cases
    arm_trials = [
        max(1, sum(draw.random() >= chance for _ in range(planned))) if family in LOST else planned
        for _ in range(cases)
    ]
    control, arm = [], []
    for ours, theirs in zip(control_trials, arm_trials, strict=True):
        level = _level(family, draw)
        control.append(_value(family, level, ours, draw))
        arm.append(_value(family, level, theirs, draw))
    return Drawn((control, arm), (control_trials, arm_trials))


def count(family: Family, cases: int, indices: Sequence[int]) -> dict[str, int]:
    """Of the comparisons ``indices``: ``n`` shown a figure, ``shown`` those reading :data:`SHOWN_EDGE` or less, and
    ``likely`` those reading :data:`LIKELY_EDGE` or less."""
    counts = {"n": 0, "shown": 0, "likely": 0}
    for index in indices:
        drawn = comparison(family, cases, index)
        if luck_misled(*drawn.trials):
            continue
        luck = luck_p(*drawn.values, paired=True)
        assert luck is not None, f"luck-{family}-{cases}-{index} is paired and has no figure"
        counts["n"] += 1
        counts["shown"] += luck <= SHOWN_EDGE
        counts["likely"] += luck <= LIKELY_EDGE
    return counts


def range_agrees(control: Sequence[float], arm: Sequence[float]) -> bool:
    """Whether each range a page draws, at 95% and at 90%, holds zero exactly where the luck beside it is past its level;
    one withheld agrees only where every case moved alike."""
    luck = luck_p(control, arm, paired=True)
    assert luck is not None
    moves = [after - before for before, after in zip(control, arm, strict=True)]
    alike = max(moves) - min(moves) <= 1e-9 * max(abs(move) for move in moves)
    ranges = [(edge, luck_range(control, arm, paired=True, edge=edge)) for edge in (SHOWN_EDGE, LIKELY_EDGE)]
    return all(alike if held is None else (held[0] <= 0.0 <= held[1]) is (luck > edge) for edge, held in ranges)


def count_ranges(family: Family, cases: int, indices: Sequence[int]) -> dict[str, int]:
    """Of the comparisons ``indices``, ``held`` how many :func:`range_agrees` on; fails at the first it does not."""
    for index in indices:
        assert range_agrees(*comparison(family, cases, index).values), (
            f"luck-{family}-{cases}-{index}: the range and the luck beside it part about zero"
        )
    return {"n": len(indices), "held": len(indices)}


def count_shifted(family: Family, cases: int, indices: Sequence[int]) -> dict[str, int]:
    """Of the comparisons ``indices``, each of the compared arm's values moved by :data:`SHIFTS`, ``missed`` how many
    ranges leave that shift out."""
    shift, missed = SHIFTS[family], 0
    for index in indices:
        control, arm = comparison(family, cases, index).values
        held = luck_range(control, [value + shift for value in arm], paired=True)
        assert held is not None, f"luck-{family}-{cases}-{index}: no range"
        # An end on the shift itself holds it, whatever the last digit of its float.
        missed += not held[0] - 1e-9 <= shift <= held[1] + 1e-9
    return {"n": len(indices), "missed": missed}


__all__ = [
    "CASES",
    "FAMILIES",
    "LIKELY_EDGE",
    "LOST",
    "RANGED",
    "SHIFTS",
    "SHOWN_EDGE",
    "UNTIED",
    "Drawn",
    "Family",
    "comparison",
    "count",
    "count_ranges",
    "count_shifted",
    "range_agrees",
]
