"""How likely luck alone is to give a gap between two versions run on the same cases.

:func:`luck_p` is how often two identical arms would differ by at least what was observed, :func:`luck_range` how big the
difference could be by the same reading, and :func:`luck_misled` when both are withheld. :func:`paired_luck` reads all
three for one gap, whatever trials went unread.

**What decides on it.** Whether a campaign shows one version better or worse than another on a yes/no reading over the
same cases: :mod:`~threetears.evals.analysis.shown` alone, and nothing else (owner ruling, 2026-12-24: "shown" means more
than luck on the cases tested). A figure on a row nothing is decided on is a reader's.

**What never may.** "No worse than a margin", an equivalence, a floor, a guardrail, a bar and a rule that stops or sizes a
run. Each is a claim about the mean over cases like these, whatever pattern they fall in, and the paired sign-flip is not
a test of that: it is exact for arms that behave alike on each case, and too eager on a skewed difference whose mean is
zero. They read :mod:`~threetears.evals.analysis.stats` (``tests/test_what_each_test_decides.py`` holds both halves).

How often the figure reads 10% or less, and 5% or less, between identical arms, and that the range agrees with it, is
counted by ``tests/stats_certificate.py`` (the ``luck.*`` claims).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from fractions import Fraction
from typing import Final, NamedTuple

from threetears.evals.analysis.stats import covering_interval, exact_decimal

__all__ = [
    "LUCK_EDGE",
    "PairedLuck",
    "Sides",
    "gap_way",
    "luck_misled",
    "luck_p",
    "luck_range",
    "paired_luck",
    "too_few_cases",
]

#: One gap's two sides: the control's per-case values and the arm's, aligned.
type Sides = tuple[Sequence[float], Sequence[float]]

#: How many of the largest differences :func:`luck_p` flips one by one where the values share no step; the rest are read
#: as one normal sum. ``2 ** 16`` patterns keep a comparison to a few milliseconds.
_LUCK_EXACT = 16

#: The finest step per-case values are looked for on: a share over up to this many trials, or a score's mean over them.
_LUCK_STEPS = 1_000

#: The most distinct sums :func:`luck_p` counts exactly on a shared step.
_LUCK_SUMS = 200_000


#: Luck past this could easily give the gap: the most a gap that is not shown reads as likely at, and the share a reader's own
#: :func:`luck_range` leaves out, so it holds zero exactly where the figure beside it reads as chance.
LUCK_EDGE: Final[float] = 0.10

#: The most cases, and the most whole-number sums over them, whose subset means :func:`luck_range` counts exactly.
_RANGE_CASES = 120
_RANGE_CELLS = 200_000

#: How many of the largest differences :func:`luck_range` flips one by one at each centre it tries, the rest read as one
#: normal sum as :func:`luck_p` reads them: fewer than there, since a range tries some eighty centres.
_RANGE_FLIPS = 10

#: How many times the search for an end halves its bracket.
_RANGE_HALVINGS = 40


def _on_one_step(sizes: Sequence[float]) -> list[int] | None:
    """Each size as a whole number of one shared step, or None where they share none coarse enough to count on.

    A per-case share over six trials is a whole number of sixths, whatever its float says, and two sums of such shares
    tie exactly: counting on the step keeps those ties, which a float sum or a normal curve loses.
    """
    stepped = _in_steps(sizes)
    return stepped[0] if stepped is not None and 0 < min(stepped[0]) and sum(stepped[0]) <= _LUCK_SUMS else None


def _in_steps(values: Sequence[float]) -> tuple[list[int], int] | None:
    """Values as whole numbers of one shared step and how many steps make one, or None where they share none.

    A step is near enough by the size of the values, never by a fixed amount: a cost under a billionth of a dollar would
    otherwise read as no step at all, and its range as nothing."""
    steps = [Fraction(value).limit_denominator(_LUCK_STEPS) for value in values]
    near = 1e-9 * max((abs(value) for value in values), default=0.0)
    if any(abs(float(step) - value) > near for step, value in zip(steps, values)):
        return None
    shared = math.lcm(*(step.denominator for step in steps))
    return [int(step * shared) for step in steps], shared


def _luck_on_steps(sizes: Sequence[int], observed: int) -> float:
    """The share of sign patterns whose sum is at least ``observed`` from zero, counted exactly on whole numbers."""
    shares = {0: 1.0}
    for size in sizes:
        landed: dict[int, float] = {}
        for total, share in shares.items():
            for moved in (total + size, total - size):
                landed[moved] = landed.get(moved, 0.0) + share / 2.0
        shares = landed
    return min(1.0, math.fsum(share for total, share in shares.items() if abs(total) >= observed))


def luck_p(control: Sequence[float], contrast: Sequence[float], *, paired: bool) -> float | None:
    """How often two identical arms would differ on average by at least what was observed, either way.

    **Its null is that the arms behave alike on each case, and each case's two values average the same number of trials**,
    so each case's difference is as likely to carry either sign, and the paired
    sign-flip is exact for it. Averaged over different numbers, two identical arms' values differ in shape: the arm run
    less often is the likelier to miss a rare event, so its differences lean one way, and the figure is too eager
    (:func:`luck_misled`, which a caller holding the counts asks first). Nor is it a test that the *mean* did not move:
    on a skewed difference whose mean is zero it is too eager, which is why no claim about the mean reads it (the module).

    Values on a shared step (a share of a case's trials, a mean of whole scores) are counted exactly at any number of
    cases. Others (a cost, a time) flip the ``_LUCK_EXACT`` largest differences in every pattern and read what is left as
    one normal sum of the same variance. It draws nothing at random and sums in order of size, so one input always reads
    one figure, whatever the order of its cases.

    :param control: The control's per-case values.
    :param contrast: The compared arm's, aligned with ``control``.
    :param paired: Whether the two are one-to-one; unpaired arms get no figure.
    :return: The share, from ``2 ** (1 - n)`` for ``n`` differing cases to 1; None where unpaired or with no case.
    :raises ValueError: Paired samples of different lengths.
    """
    if not paired or not control:
        return None
    if len(control) != len(contrast):
        raise ValueError(f"paired samples must align: {len(control)} control cases against {len(contrast)}")
    exact = [exact_decimal(b) - exact_decimal(a) for a, b in zip(control, contrast)]
    observed = abs(float(sum(exact, Fraction(0))))
    changes = sorted((float(difference) for difference in exact), key=abs, reverse=True)
    slack = 1e-9 * max(abs(changes[0]), observed)
    changes = [change for change in changes if abs(change) > slack]
    sizes = [abs(change) for change in changes]
    if not sizes or observed <= slack:
        return 1.0
    whole = _on_one_step(sizes)
    if whole is not None:
        return _luck_on_steps(whole, abs(sum(size if change > 0 else -size for size, change in zip(whole, changes))))
    sums = [0.0]
    for size in sizes[:_LUCK_EXACT]:
        sums = [total + signed for total in sums for signed in (size, -size)]
    spread = math.sqrt(math.fsum(size * size for size in sizes[_LUCK_EXACT:]))
    if spread == 0.0:
        return sum(1 for total in sums if abs(total) >= observed - slack) / len(sums)
    scale = spread * math.sqrt(2.0)
    tails = (math.erfc((observed - total) / scale) + math.erfc((observed + total) / scale) for total in sums)
    # A normal tail runs on past the last pattern: no luck is rarer than every case falling one way.
    return min(1.0, max(math.fsum(tails) / 2.0 / len(sums), 2.0 ** (1 - len(sizes))))


#: How many times noisier one arm's per-case values are than the other's, for being averaged over fewer trials, at which
#: :func:`luck_p` is withheld: at this many and past it. By simulation, 20 cases and identical arms on a skewed cost (log-normal, sigma 1.5), 12,000
#: to 20,000 runs a row, a luck of 1% or less (due 1%) and one of 10% or less (due 10%) came up: 6 trials against 6, 1.1% and 10.3%;
#: 6 against 4 (1.5), 1.2% and 10.8%; 3 against 2 (1.5), 1.3% and 10.7%; two cases of 20 cut to one trial (1.5), 1.0% and
#: 10.3%; 6 against 3 (2), 1.7% and 11.4%; 6 against 2 (3), 2.7% and 13.8%; 6 against 1 (6), 5.7% and 18.3%. A stray
#: missing trial, or a tenth of one arm's trials missing at random (1.14), moves nothing that shows. The rows at 1.5 are
#: withheld with those past it (owner ruling, 2026-12-23): two of the three read 10% or less more often than they are due.
_LUCK_UNEVEN: Final = 1.5


def luck_misled(control_trials: Sequence[int], contrast_trials: Sequence[int]) -> bool:
    """Whether two arms' per-case values average too different numbers of trials for :func:`luck_p` to be read.

    A mean over ``k`` trials is as noisy as one over ``k``, so an arm's values are as noisy as the mean of ``1 / k`` over
    its cases: that ratio, whichever arm's is larger, is held under :data:`_LUCK_UNEVEN`, whose comment gives what it
    was found by.

    :param control_trials: How many trials each of the control's values is the mean of, by case.
    :param contrast_trials: The compared arm's.
    :return: Whether to withhold the figure.
    :raises ValueError: A side with no case, or a case with no trial.
    """
    if not control_trials or not contrast_trials or min(*control_trials, *contrast_trials) < 1:
        raise ValueError("each side needs a case, and each case a trial")
    noises = [math.fsum(1.0 / trials for trials in side) / len(side) for side in (control_trials, contrast_trials)]
    return max(noises) >= _LUCK_UNEVEN * min(noises) * (1 - 1e-9)


def _low_mean_on_steps(whole: Sequence[int], shared: int, edge: float) -> float:
    """The low end of :func:`luck_range`, counted exactly over every subset of differences on one shared step.

    A mean moves with its values, so the smallest is taken off every one and put back on the end. How many subsets of
    each size reach each sum is one large whole number per size, a sum's count in its own digits, so adding a case to
    every subset at once is one shift and one addition.
    """
    cases, least = len(whole), min(whole)
    width = (cases + 8) // 8  # bytes that hold any count up to 2 ** cases
    by_size = [1] + [0] * cases
    for taken, value in enumerate(whole, start=1):
        for size in range(taken, 0, -1):
            by_size[size] += by_size[size - 1] << ((value - least) * width * 8)
    reached: dict[Fraction, int] = {}
    for size, counts in enumerate(by_size[1:], start=1):
        digits = counts.to_bytes((counts.bit_length() + 7) // 8 + width, "little")
        for total in range(len(digits) // width):
            count = int.from_bytes(digits[total * width : (total + 1) * width], "little")
            if count:
                mean = Fraction(total, size)
                reached[mean] = reached.get(mean, 0) + count
    return float((_low_of(sorted(reached.items()), cases, edge) + least) / shared)


def _low_of[T: (float, Fraction)](means: Sequence[tuple[T, int]], cases: int, edge: float) -> T:
    """The least centre :func:`luck_p` would not call unlikely: ``means`` are the subset means in order, each with how
    many subsets have it. The empty subset sums to nothing about any centre, so it counts with those at or under it."""
    allowed, under = Fraction(edge) * 2**cases / 2, 1
    for mean, count in means:
        under += count
        if under > allowed:
            break
    return mean


def _low_mean(differences: Sequence[float], edge: float) -> float:
    """The low end of :func:`luck_range` for differences that share no step.

    Over few cases every subset is read. Over more, the centre is searched for: about each, the largest gaps are flipped
    in every pattern and the rest read as one normal sum, as :func:`luck_p` reads them.
    """
    cases = len(differences)
    if cases <= _LUCK_EXACT:
        slack = 1e-9 * max(abs(value) for value in differences)
        subsets = [(0.0, 0)]
        for value in differences:
            subsets += [(total + value, size + 1) for total, size in subsets]
        means = sorted((0.0 if abs(total) <= slack / 2 else total / size, 1) for total, size in subsets if size)
        return _low_of(means, cases, edge)
    refused, held = min(differences), math.fsum(differences) / cases
    for _ in range(_RANGE_HALVINGS):
        centre = (refused + held) / 2.0
        if _share_under(differences, centre) > edge / 2.0:
            held = centre
        else:
            refused = centre
    return held


def _share_under(differences: Sequence[float], centre: float) -> float:
    """The share of subsets, the empty one counted, whose mean is at most ``centre``."""
    gaps = sorted((value - centre for value in differences), key=abs, reverse=True)
    sums = [0.0]
    for gap in gaps[:_RANGE_FLIPS]:
        sums = [total + signed for total in sums for signed in (gap, -gap)]
    spread = math.sqrt(math.fsum(gap * gap for gap in gaps[_RANGE_FLIPS:]))
    whole = math.fsum(gaps)
    if spread == 0.0:
        return sum(1 for total in sums if total >= whole) / len(sums)
    scale = spread * math.sqrt(2.0)
    return math.fsum(math.erfc((whole - total) / scale) for total in sums) / 2.0 / len(sums)


def luck_range(
    control: Sequence[float], contrast: Sequence[float], *, paired: bool, edge: float = LUCK_EDGE
) -> tuple[float, float] | None:
    """How big the average difference could be, by the test :func:`luck_p` reads: every centre it would not call unlikely.

    **It holds zero exactly where luck is over ``edge``**, since it is that test turned around: about a
    centre, each case's difference from it is as likely to fall either side, and the centre stays where luck alone would
    put the average at least this far from it more often than ``edge``. The ends are then the ``edge / 2`` and
    ``1 - edge / 2`` points of the means of every subset of the cases (Hartigan's typical values), counted exactly where
    the values share a step, and read by :func:`luck_p`'s own mix of flips and a normal sum where they do not.

    A reader's own range is at :data:`LUCK_EDGE`; a called row's is at the level its call was made at
    (:mod:`~threetears.evals.analysis.shown`). No margin, floor, guardrail or stopping rule reads either.
    **Its model is one shift**, the same for every case up to noise as likely either way. Where a change comes
    in a few cases alone, it covers the mean less often than it states; the bounded test's interval holds there. By
    simulation at :data:`LUCK_EDGE` (1,000 runs a figure, 6 trials a case; costs 300), at 20 cases then 8: one
    shift of 15 points, 90% and 89%; no shift, 92% and 95%; a shift that differs by case, 89% and 90%; a skewed cost, 90%
    and 93%; the whole change in one case of ten, 85% and 66%.

    :param control: The control's per-case values.
    :param contrast: The compared arm's, aligned with ``control``.
    :param paired: Whether the two are one-to-one; unpaired arms get none.
    :param edge: The luck a centre stays in the range past, two-sided.
    :return: Its low and high ends, in the values' unit; None where unpaired, where every case moved alike (no spread to
        read a range off), and on so few cases that no centre at all is that unlikely (under five at
        :data:`LUCK_EDGE`).
    :raises ValueError: Paired samples of different lengths.
    """
    luck = luck_p(control, contrast, paired=paired)
    if luck is None or too_few_cases(len(control), edge):
        return None
    differences = [float(exact_decimal(b) - exact_decimal(a)) for a, b in zip(control, contrast)]
    if max(differences) - min(differences) <= 1e-9 * max(abs(value) for value in differences):
        return None
    stepped = _in_steps(differences)
    if stepped is not None:
        whole, shared = stepped
        reach = (sum(whole) - len(whole) * min(whole), len(whole) * max(whole) - sum(whole))
        if len(whole) <= _RANGE_CASES and max(reach) * len(whole) <= _RANGE_CELLS:
            low = _low_mean_on_steps(whole, shared, edge)
            high = -_low_mean_on_steps([-value for value in whole], shared, edge)
            return _held_to(luck, low, high, differences, edge)
    # In order of size, so one input reads one range whatever the order of its cases.
    differences.sort()
    return _held_to(
        luck, _low_mean(differences, edge), -_low_mean([-value for value in differences], edge), differences, edge
    )


def too_few_cases(cases: int, edge: float) -> bool:
    """Whether so few cases can rule out no gap at all at ``edge``: even every case falling one way is likelier by luck."""
    return 2.0 ** (1 - cases) > edge


def _held_to(luck: float, low: float, high: float, differences: Sequence[float], edge: float) -> tuple[float, float]:
    """A range held to its luck about zero. The two are one test, so they part only where one was counted and the other
    read off a normal sum with the figure on its edge: there the figure stands, and the end nearest zero moves to it."""
    mean = math.fsum(differences) / len(differences)
    low, high = low + 0.0, high + 0.0  # an end on zero carries no sign
    if luck > edge:
        return min(low, 0.0), max(high, 0.0)
    just_off = mean * 1e-6
    return (max(low, just_off), high) if mean > 0 else (low, min(high, just_off))


def gap_way(control: Sequence[float], contrast: Sequence[float]) -> int:
    """Which side the mean of a contrast's per-case values lies on: 1 above the control's, -1 below, 0 on it."""
    gap = _exact_mean(contrast) - _exact_mean(control)
    return (gap > 0) - (gap < 0)


def _exact_mean(values: Sequence[float]) -> Fraction:
    return sum((exact_decimal(value) for value in values), Fraction(0)) / len(values)


class PairedLuck(NamedTuple):
    """The luck of one gap over the cases both arms ran, whatever trials of theirs went unread.

    :ivar p: How often luck alone would give it; None where it is withheld (``misled``) and where the unread trials turn
        the gap round (``opposed``).
    :ivar misled: Whether the two sides average too different numbers of trials for a figure (:func:`luck_misled`).
    :ivar opposed: Whether the unread trials, counted at one end and at the other, give gaps that run opposite ways,
        one of them unlikely to be luck: it is then how often luck gives a gap that way, and no way is shown.
    :ivar sides: The sides its range covers: the gap's own, or its unread trials' at either end.
    """

    p: float | None
    misled: bool
    opposed: bool
    sides: tuple[Sides, ...]

    def range_at(self, edge: float) -> tuple[float, float] | None:
        """How big the gap could be at ``edge`` (:func:`luck_range`), over every reading its unread trials leave open;
        None where any has none."""
        return (
            None
            if self.misled
            else covering_interval([luck_range(*each, paired=True, edge=edge) for each in self.sides])
        )


def _paired(control: Sequence[float], contrast: Sequence[float]) -> float | None:
    return luck_p(control, contrast, paired=True)


def paired_luck(
    sides: Sides,
    *,
    trials: tuple[Sequence[int], Sequence[int]] | None,
    both_ways: tuple[Sides, Sides] | None = None,
    luck: Callable[[Sequence[float], Sequence[float]], float | None] = _paired,
) -> PairedLuck:
    """Read the luck of one paired gap.

    **Where some trial was not read on it**, it is read with every such trial of the arm at the reading's
    worst and of the control at its best, and the reverse: the luck is the larger and the range covers both. Where the
    two run opposite ways and luck is unlikely to give one of them, there is no luck to give (``opposed``). Where luck
    would give either, no gap is clear however they are counted, and the larger luck says so.

    :param sides: The control's per-case values and the arm's, aligned, of one case or more.
    :param trials: How many trials each value averages, on each side; None where not recorded, which withholds nothing.
        Where ``both_ways`` is given, those of its values, unread trials counted.
    :param both_ways: The two sides with the unread trials at each end; None where every trial was read.
    :param luck: One pair of sides' paired :func:`luck_p`, for a caller that remembers what it read.
    :return: The luck.
    """
    read = both_ways or (sides,)
    if trials is not None and luck_misled(*trials):
        return PairedLuck(None, True, False, read)
    lucks = [held for each in read if (held := luck(*each)) is not None]
    opposed = len({gap_way(*each) for each in read}) > 1 and (len(lucks) < len(read) or min(lucks) <= LUCK_EDGE)
    return PairedLuck(max(lucks) if lucks and not opposed else None, False, opposed, read)
