"""Comparisons whose candidate is not better, read by the advice after every case: what the statistics certification counts
its advice claims on (``stats_certificate.py``).

The advice keeps one promise: if the candidate is not really better, it says switch at most one time in three (the
``easy`` bar of :data:`~threetears.evals.analysis.stats.ADVICE_BARS`), or one time in ten (``hard``), however often
anyone looks. It is read here on the package's own bets over paired per-case values, each family of data by the one a
comparison's family reads it on (``comparisons._advice_of``): a yes/no reading by the bet on which way each case falls
(:func:`~threetears.evals.analysis.stats.direction_bet`), a score, and any question with a margin, by the mixture bet
(:func:`~threetears.evals.analysis.stats.advice_path`). It is read in the order the cases arrive, at every count from two
to :data:`HORIZON`. The worst case for the promise is a candidate exactly as good as the control, and that is every
comparison here, on four families of data:

- **pass/fail**: one trial a case; both arms pass at one share drawn from 0.2 to 0.7 per case;
- **on-ramp**: apps as cases (the on-ramp harness's own model, ``onramp/reading.py``): a base share drawn from 0.1 to
  0.6, each arm's share on the app moved by a normal draw of sd 0.1 and held to 0 to 1, three trials an arm;
- **full swing**: every case a full win or a full loss for the candidate, each half the time: the most spread a
  difference on the range can have;
- **skewed**: a score. The candidate gains a third of the range on three cases in four and loses all of it on the
  fourth, a mean of zero that is not symmetric, where a symmetric test reads a gain.

Each comparison is seeded by its family and index alone (``advice-<family>-<index>``), so a count is reproducible.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from fractions import Fraction
from typing import Literal

from threetears.evals.analysis.bundle.comparisons import question_margin
from threetears.evals.analysis.stats import ADVICE_BARS, DirectionBet, advice_path, direction_bet

#: The families of not-better candidates (the module docstring).
Family = Literal["passfail", "onramp", "swing", "skewed"]

FAMILIES: tuple[Family, ...] = ("passfail", "onramp", "swing", "skewed")

#: The most cases a comparison is read over, after every one from the second.
HORIZON = 100


def pair(family: Family, draw: random.Random) -> tuple[Fraction, Fraction]:
    """One case's (control, candidate) values, each a share of 0 to 1, from ``family``, the two arms alike."""
    if family == "passfail":
        share = draw.uniform(0.2, 0.7)
        return Fraction(int(draw.random() < share)), Fraction(int(draw.random() < share))
    if family == "onramp":
        base = draw.uniform(0.1, 0.6)
        shares = [min(1.0, max(0.0, base + draw.gauss(0.0, 0.1))) for _ in range(2)]
        a, b = (sum(draw.random() < share for _ in range(3)) for share in shares)
        return Fraction(a, 3), Fraction(b, 3)
    if family == "swing":
        return (Fraction(0), Fraction(1)) if draw.random() < 0.5 else (Fraction(1), Fraction(0))
    # Skewed: +1/3 on three cases in four, -1 on the fourth.
    return (Fraction(0), Fraction(1, 3)) if draw.random() < 0.75 else (Fraction(1), Fraction(0))


def comparison(family: Family, index: int) -> tuple[list[Fraction], list[Fraction]]:
    """The control's and the candidate's values over :data:`HORIZON` cases, in the order they arrive."""
    draw = random.Random(f"advice-{family}-{index}")
    pairs = [pair(family, draw) for _ in range(HORIZON)]
    return [a for a, _ in pairs], [b for _, b in pairs]


def _switches(control: Sequence[Fraction], candidate: Sequence[Fraction], bar: float) -> list[bool]:
    """Whether the advice says switch on a yes/no reading after each case, by the bet as it stood there
    (:meth:`~threetears.evals.analysis.stats.DirectionBet.advises`)."""
    bet = direction_bet(list(map(float, control)), list(map(float, candidate)))
    return [
        DirectionBet(bet.lows[:held], bet.highs[:held], bet.up[:held], bet.down[:held]).advises(bar)
        for held in range(1, len(control) + 1)
    ]


def advised(family: Family, index: int) -> dict[str, bool]:
    """What the advice said on one comparison at each bar: ``ever<bar>``, whether it said switch at any count from two to
    :data:`HORIZON`, as a reader finds who looks after every case and acts the first time it says switch."""
    control, candidate = comparison(family, index)
    said: dict[str, bool] = {}
    for bar in ADVICE_BARS.values():
        path = (
            advice_path(control, candidate, value_range=(0.0, 1.0), bar=bar)
            if family == "skewed"
            else _switches(control, candidate, bar)
        )
        assert path is not None
        said[f"ever{bar:g}"] = any(path)
    return said


def count(family: Family, indices: Sequence[int]) -> dict[str, int]:
    """How many of the comparisons ``indices`` the advice said switch on, by field (:func:`advised`), and ``n``."""
    totals: dict[str, int] = {"n": len(indices)}
    for index in indices:
        for field, said in advised(family, index).items():
            totals[field] = totals.get(field, 0) + int(said)
    return totals


#: The margin a question declares in the margin claims: five points, 5% of the range its reading is scored on.
MARGIN = 0.05

#: The families a candidate exactly the margin worse is drawn from: each holds the mean difference at exactly
#: ``-MARGIN`` of its range (the on-ramp's clipped shares would not).
MarginFamily = Literal["passfail", "swing", "skewed", "rubric"]

MARGIN_FAMILIES: tuple[MarginFamily, ...] = ("passfail", "swing", "skewed", "rubric")

#: The range each margin family is scored on: a share of 0 to 1, or a grade of 1 to 5.
_MARGIN_RANGES: dict[MarginFamily, tuple[float, float]] = {
    "passfail": (0.0, 1.0),
    "swing": (0.0, 1.0),
    "skewed": (0.0, 1.0),
    "rubric": (1.0, 5.0),
}

#: How many arms the several-arms claims read against one control, and the families they are drawn from.
ARMS = 3

ArmsFamily = Literal["passfail", "onramp"]

ARMS_FAMILIES: tuple[ArmsFamily, ...] = ("passfail", "onramp")


def _worse_by_margin(family: MarginFamily, draw: random.Random) -> tuple[Fraction, Fraction]:
    """One case's (control, candidate) values from ``family``, the candidate worse by exactly :data:`MARGIN` of the
    family's range: 0.05 of a share, 0.2 of a grade of 1 to 5."""
    if family == "passfail":
        share = draw.uniform(0.25, 0.7)
        return Fraction(int(draw.random() < share)), Fraction(int(draw.random() < share - MARGIN))
    if family == "swing":
        # A full win half of (1 - margin) of the time: a mean difference of -margin.
        return (Fraction(0), Fraction(1)) if draw.random() < (1 - MARGIN) / 2 else (Fraction(1), Fraction(0))
    if family == "rubric":
        # Four steps up from 1, each taken at one share: a mean grade of 1 + 4 x share, so 4 x MARGIN lower.
        share = draw.uniform(0.3, 0.7)
        control, candidate = (1 + sum(draw.random() < taken for _ in range(4)) for taken in (share, share - MARGIN))
        return Fraction(control), Fraction(candidate)
    # Skewed: +1/3 on a share q of cases and -1 on the rest, q / 3 - (1 - q) = -margin.
    return (Fraction(0), Fraction(1, 3)) if draw.random() < (3 - 3 * MARGIN) / 4 else (Fraction(1), Fraction(0))


def margin_advised(family: MarginFamily, index: int) -> dict[str, bool]:
    """Whether a question with a margin of :data:`MARGIN` advised switch, at any count from two to :data:`HORIZON`, on
    a candidate exactly the margin worse (``ever<bar>``), the margin put on the family's range as a comparison's own
    is (:func:`~threetears.evals.analysis.bundle.comparisons.question_margin`), seeded
    ``advice-margin-<family>-<index>``."""
    value_range = _MARGIN_RANGES[family]
    margin = question_margin(100 * MARGIN, value_range)
    draw = random.Random(f"advice-margin-{family}-{index}")
    pairs = [_worse_by_margin(family, draw) for _ in range(HORIZON)]
    control, candidate = [a for a, _ in pairs], [b for _, b in pairs]
    said: dict[str, bool] = {}
    for bar in ADVICE_BARS.values():
        path = advice_path(control, candidate, value_range=value_range, bar=bar, margin=margin)
        assert path is not None
        said[f"ever{bar:g}"] = any(path)
    return said


def _arms_case(family: ArmsFamily, draw: random.Random) -> list[Fraction]:
    """One case's values for the control and :data:`ARMS` arms, every arm exactly as good as the control."""
    if family == "passfail":
        share = draw.uniform(0.2, 0.7)
        return [Fraction(int(draw.random() < share)) for _ in range(ARMS + 1)]
    base = draw.uniform(0.1, 0.6)
    shares = [min(1.0, max(0.0, base + draw.gauss(0.0, 0.1))) for _ in range(ARMS + 1)]
    return [Fraction(sum(draw.random() < share for _ in range(3)), 3) for share in shares]


def arms_advised(family: ArmsFamily, index: int) -> dict[str, bool]:
    """Whether any of :data:`ARMS` arms, none better than the control, was advised switch at any count from two to
    :data:`HORIZON`, at each bar times the arms read (``ever<bar>``), seeded ``advice-arms-<family>-<index>``. An arm called
    better is advised switch whatever its evidence, and is counted here too: a call takes evidence past either bar."""
    draw = random.Random(f"advice-arms-{family}-{index}")
    cases = [_arms_case(family, draw) for _ in range(HORIZON)]
    control = [case[0] for case in cases]
    said: dict[str, bool] = {}
    for bar in ADVICE_BARS.values():
        paths = [_switches(control, [case[arm] for case in cases], bar * ARMS) for arm in range(1, ARMS + 1)]
        said[f"ever{bar:g}"] = any(any(path) for path in paths)
    return said


def count_of[Name: str](
    advised_of: Callable[[Name, int], dict[str, bool]], family: Name, indices: Sequence[int]
) -> dict[str, int]:
    """How many of the comparisons ``indices`` ``advised_of`` said switch on, by field, and ``n``."""
    totals: dict[str, int] = {"n": len(indices)}
    for index in indices:
        for field, said in advised_of(family, index).items():
            totals[field] = totals.get(field, 0) + int(said)
    return totals


__all__ = [
    "ARMS",
    "ARMS_FAMILIES",
    "FAMILIES",
    "HORIZON",
    "MARGIN",
    "MARGIN_FAMILIES",
    "ArmsFamily",
    "Family",
    "MarginFamily",
    "advised",
    "arms_advised",
    "comparison",
    "count",
    "count_of",
    "margin_advised",
    "pair",
]
