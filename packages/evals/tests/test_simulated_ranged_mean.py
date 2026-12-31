"""The interval on a mean on a declared range covers the truth at its stated level: a 1-to-5 score, a share.

Seeded simulation with a known truth. A judged score and a share of a reply are bounded both ways, and a good arm's
sit near an end of the range, where the values are lopsided. Each replicate draws cases from a distribution whose
mean is known, asks the engine for the interval it reports
(:func:`~threetears.evals.analysis.stats.observed_mean_interval` with the declared range, the call the bundle makes)
and checks whether it holds the true mean.

**What is held, and on which shapes only.** At 5, 10, 20 and 50 cases, of 1 try and of 6 (a case's tries share its
level), the interval covers the true mean at least 95% of the time, less the Monte-Carlo error, on:

- a 1-to-5 score that is 5 unless a trial slips to 1 to 4, on 8% of trials and on 20% (truth 4.8 and 4.5);
- fours among fives (truth 4.8), and perfect cases among which one in twenty scores 1 to 3 (truth 4.85);
- a score in the middle of its scale, and a two-humped one, half its cases low and half high;
- a share on 0 to 1 that is zero on most trials (truth 0.037 and 0.124), and a tight one about a half.

Pooled over those configurations it is held to 95% itself.

**An arm at the top of its scale states a range below it.** Every trial at 5 reads ``[2.6, 5]`` at 5 cases and
``[4.3, 5]`` at 20: a rate over the cases, since cases that all scored alike say how often one differs and nothing of
how far.

**Where it falls short** (:class:`TestAKindOfCaseTheSampleLacks`): a two-humped score with a fifth of its cases
low, each case run six times. A tenth of 10-case samples hold no low case, and nothing in them says one exists: it
covers 89% at 10 cases and 94% at 20. Pinned as a shortfall, so the day it holds there the limit is struck.

**What it replaced.** The t interval clipped to the range, labelled 95%: on the score slipping 8% of trials it
covered 70% at 5 cases of 6 tries, 86% at 20 and 91% at 50, the truth below its lower end nearly every time; and an arm
at 5 on every trial read ``[5, 5]``. :func:`test_the_clipped_t_interval_would_fail_this_check` keeps that visible.

**The difference between two arms** (:class:`TestThePairedDifference`) is the paired t interval, unchanged. Arms
drawn alike near the ceiling are called apart at most 5% of the time, and where one arm is truly better the truth
lies on the flattering side of the interval (less of a gain than its lower end) at most 2.5% of the time. Its far
end is short: it covers 87% to 94%, the true gain past its upper end. No verdict reads that end on a t interval (a
claim that a change is small is read by the bounded test), so the difference is left as it is.

**The tolerance is the Monte-Carlo error.** 1,000 replicates: a configuration fails below ``0.95 − 4 × 0.0069 =
0.922`` (``simulation_support.at_least``). The seed only fixes which draws are made; nothing here is tuned to it.
"""

from __future__ import annotations

import functools
import math
import random
from collections.abc import Callable
from typing import NamedTuple

import pytest

from threetears.evals.analysis.stats import (
    INTERVAL_LEVEL,
    SIGNIFICANCE_ALPHA,
    clustered_standard_error,
    difference_interval,
    mean_interval,
    observed_mean_interval,
    reading_mean_interval,
)
from packages.evals.tests.simulation_support import at_least, at_most

REPLICATES = 1000
CASE_COUNTS = (5, 10, 20, 50)
TRIES = (1, 6)

#: One case's observations: ``(rng, tries) -> values``.
DrawCase = Callable[[random.Random, int], list[float]]
Interval = tuple[float, float] | None
Range = tuple[float, float]

SCORE: Range = (1.0, 5.0)
SHARE: Range = (0.0, 1.0)


def _slip_rate(rng: random.Random, mean: float) -> float:
    """A case's chance that a trial slips: beta about ``mean``, two trials of a case correlated 0.3."""
    weight = 1.0 / 0.3 - 1.0
    return rng.betavariate(mean * weight, (1.0 - mean) * weight)


def _slipping(mean: float) -> DrawCase:
    """A score of 5 unless a trial slips, to 1, 2, 3 or 4 alike: its mean is ``5 − 2.5 × mean``."""

    def draw(rng: random.Random, tries: int) -> list[float]:
        rate = _slip_rate(rng, mean)
        return [float(rng.randint(1, 4)) if rng.random() < rate else 5.0 for _ in range(tries)]

    return draw


def _fours_among_fives(rng: random.Random, tries: int) -> list[float]:
    rate = _slip_rate(rng, 0.2)
    return [4.0 if rng.random() < rate else 5.0 for _ in range(tries)]


def _one_case_in_twenty_low(rng: random.Random, tries: int) -> list[float]:
    if rng.random() < 0.05:
        return [float(rng.randint(1, 3)) for _ in range(tries)]
    return [5.0] * tries


def _mid_scale(rng: random.Random, tries: int) -> list[float]:
    """Whole scores about a case's level, itself about 3: symmetric about 3 at every step."""
    level = min(4.5, max(1.5, rng.gauss(3.0, 0.6)))
    return [float(min(5, max(1, round(rng.gauss(level, 0.8))))) for _ in range(tries)]


def _two_humps(low: float) -> DrawCase:
    """A case is low (1, 1 or 2) with chance ``low``, else high (4, 5 or 5): means 4/3 and 14/3."""

    def draw(rng: random.Random, tries: int) -> list[float]:
        if rng.random() < low:
            return [float(rng.choice((1, 1, 2))) for _ in range(tries)]
        return [float(rng.choice((4, 5, 5))) for _ in range(tries)]

    return draw


def _share_mostly_zero(mean: float) -> DrawCase:
    """A share that is zero unless a trial slips, then ``k`` of ``m`` texts, ``m`` 3 to 6 and ``k`` 1 to ``m``: a
    slipped trial's mean is 0.61875."""

    def draw(rng: random.Random, tries: int) -> list[float]:
        rate = _slip_rate(rng, mean)
        values = []
        for _ in range(tries):
            if rng.random() < rate:
                texts = rng.randint(3, 6)
                values.append(rng.randint(1, texts) / texts)
            else:
                values.append(0.0)
        return values

    return draw


def _tight_share(rng: random.Random, tries: int) -> list[float]:
    level = rng.betavariate(20.0, 20.0)
    return [min(1.0, max(0.0, rng.gauss(level, 0.05))) for _ in range(tries)]


def _all_top(rng: random.Random, tries: int) -> list[float]:
    return [5.0] * tries


#: name -> (one case's draw, the true mean, the declared range).
SHAPES: dict[str, tuple[DrawCase, float, Range]] = {
    "slips-8-percent": (_slipping(0.08), 4.8, SCORE),
    "slips-20-percent": (_slipping(0.2), 4.5, SCORE),
    "fours-among-fives": (_fours_among_fives, 4.8, SCORE),
    "one-case-in-twenty-low": (_one_case_in_twenty_low, 0.95 * 5.0 + 0.05 * 2.0, SCORE),
    "mid-scale": (_mid_scale, 3.0, SCORE),
    "two-humps-half-low": (_two_humps(0.5), 3.0, SCORE),
    "share-mostly-zero": (_share_mostly_zero(0.06), 0.06 * 0.61875, SHARE),
    "share-zero-on-four-in-five": (_share_mostly_zero(0.2), 0.2 * 0.61875, SHARE),
    "tight-share": (_tight_share, 0.5, SHARE),
    "all-at-the-ceiling": (_all_top, 5.0, SCORE),
    # Held from 50 cases only. See TestAKindOfCaseTheSampleLacks.
    "two-humps-a-fifth-low": (_two_humps(0.2), 0.2 * 4.0 / 3.0 + 0.8 * 14.0 / 3.0, SCORE),
}

HELD = sorted(set(SHAPES) - {"two-humps-a-fifth-low"})
CONFIGURATIONS = [(shape, n_cases, tries) for shape in HELD for n_cases in CASE_COUNTS for tries in TRIES]


def _engine(values: list[float], cases: list[int], value_range: Range) -> Interval:
    return observed_mean_interval(values, cases=cases, value_range=value_range)


def _clipped_t(values: list[float], cases: list[int], value_range: Range) -> Interval:
    sem = clustered_standard_error(values, cases)
    assert sem is not None
    return mean_interval(sum(values) / len(values), sem, len(set(cases)), value_range=value_range)


class Tally(NamedTuple):
    """What one configuration's replicates did: held the truth, missed it on the flattering side (the truth the
    worse way of the whole interval: lower for a score, higher for a share of bad events), had no width."""

    covered: int
    flattering: int
    zero_width: int


@functools.cache
def _tally(
    shape: str, n_cases: int, tries: int, interval: Callable[[list[float], list[int], Range], Interval]
) -> Tally:
    draw, truth, value_range = SHAPES[shape]
    rng = random.Random(f"ranged-mean-{shape}-{n_cases}-{tries}")
    worse_is_lower = value_range == SCORE
    covered = flattering = zero_width = 0
    for _ in range(REPLICATES):
        values: list[float] = []
        cases: list[int] = []
        for case in range(n_cases):
            for value in draw(rng, tries):
                values.append(value)
                cases.append(case)
        found = interval(values, cases, value_range)
        assert found is not None, "two cases or more always state an interval on a declared range"
        low, high = found[0] - 1e-12, found[1] + 1e-12
        covered += low <= truth <= high
        flattering += truth < low if worse_is_lower else truth > high
        zero_width += found[0] == found[1]
    return Tally(covered, flattering, zero_width)


@pytest.mark.parametrize(("shape", "n_cases", "tries"), CONFIGURATIONS)
def test_the_interval_on_a_ranged_mean_covers_at_its_level(shape: str, n_cases: int, tries: int) -> None:
    tally = _tally(shape, n_cases, tries, _engine)
    assert tally.covered / REPLICATES >= at_least(INTERVAL_LEVEL, REPLICATES), (
        f"{shape} at {n_cases} cases of {tries} covered {tally.covered / REPLICATES:.3f}"
    )
    assert tally.zero_width == 0, "no interval of no width is stated, an arm at the top of its scale included"


def test_pooled_over_the_shapes_it_is_claimed_on_it_covers_at_least_its_level() -> None:
    covered = sum(_tally(shape, n_cases, tries, _engine).covered for shape, n_cases, tries in CONFIGURATIONS)
    assert covered / (REPLICATES * len(CONFIGURATIONS)) >= INTERVAL_LEVEL


@pytest.mark.parametrize(
    ("shape", "tries"), [(shape, tries) for shape in ("slips-8-percent", "share-mostly-zero") for tries in TRIES]
)
def test_near_an_end_the_truth_is_past_the_flattering_end_no_more_often_than_stated(shape: str, tries: int) -> None:
    """The fault was one-sided, so the side is held on its own: at most 2.5%, at every count."""
    for n_cases in CASE_COUNTS:
        tally = _tally(shape, n_cases, tries, _engine)
        assert tally.flattering / REPLICATES <= at_most((1.0 - INTERVAL_LEVEL) / 2.0, REPLICATES), (shape, n_cases)


@pytest.mark.parametrize(
    ("shape", "n_cases", "tries", "ceiling"),
    [("slips-8-percent", 5, 6, 0.78), ("slips-8-percent", 20, 6, 0.90), ("share-mostly-zero", 20, 6, 0.90)],
)
def test_the_clipped_t_interval_would_fail_this_check(shape: str, n_cases: int, tries: int, ceiling: float) -> None:
    """The interval this one replaced, on the same draws: 70%, 86% and 83%, nearly every miss flattering."""
    tally = _tally(shape, n_cases, tries, _clipped_t)
    assert tally.covered / REPLICATES < ceiling < at_least(INTERVAL_LEVEL, REPLICATES)
    assert tally.flattering >= 0.95 * (REPLICATES - tally.covered)


class TestAKindOfCaseTheSampleLacks:
    """A two-humped score, a fifth of its cases low (truth 4.0). A sample with no low case reads as a tight score
    near 4.7, and no reading of its own spread finds the missing kind of case."""

    SHORT = [(10, 6), (20, 6)]

    def test_at_ten_and_twenty_cases_of_six_tries_it_is_under_its_level(self) -> None:
        """Pinned as a shortfall: pooled over the short configurations it covers under 95%, and no worse than 80%."""
        covered = sum(_tally("two-humps-a-fifth-low", n_cases, tries, _engine).covered for n_cases, tries in self.SHORT)
        assert 0.80 <= covered / (REPLICATES * len(self.SHORT)) < INTERVAL_LEVEL

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="no interval read off a sample's spread covers a kind of case the sample lacks (open-problems.md)",
    )
    def test_ten_cases_of_six_tries_are_covered_at_the_level(self) -> None:
        tally = _tally("two-humps-a-fifth-low", 10, 6, _engine)
        assert tally.covered / REPLICATES >= at_least(INTERVAL_LEVEL, REPLICATES)

    @pytest.mark.parametrize("tries", TRIES)
    def test_from_fifty_cases_it_holds(self, tries: int) -> None:
        tally = _tally("two-humps-a-fifth-low", 50, tries, _engine)
        assert tally.covered / REPLICATES >= at_least(INTERVAL_LEVEL, REPLICATES)

    def test_it_never_covers_less_often_than_the_clipped_t_interval(self) -> None:
        for n_cases in CASE_COUNTS:
            for tries in TRIES:
                engine = _tally("two-humps-a-fifth-low", n_cases, tries, _engine)
                assert engine.covered >= _tally("two-humps-a-fifth-low", n_cases, tries, _clipped_t).covered


@pytest.mark.parametrize(("n_cases", "low"), [(5, 2.5737), (10, 3.6460), (20, 4.2813), (50, 4.7011)])
def test_an_arm_at_the_top_of_its_scale_states_a_range_below_it(n_cases: int, low: float) -> None:
    """Every trial at 5: a rate over the cases, ``5 − 4 × t² / (n + t²)``, whatever the tries. It read ``[5, 5]``."""
    for tries in TRIES:
        cases = [case for case in range(n_cases) for _ in range(tries)]
        found = _engine([5.0] * len(cases), cases, SCORE)
        assert found == pytest.approx((low, 5.0), abs=5e-4)


def test_cases_all_alike_inside_the_range_read_as_a_rate_over_the_cases_too() -> None:
    """Twenty cases at 4 of 5 read 3.1 to 4.6: how often a case differs is bounded, how far is not."""
    found = _engine([4.0] * 20, list(range(20)), SCORE)
    assert found == pytest.approx((3.064, 4.576), abs=5e-3)


def test_it_contains_the_clipped_t_interval_and_stays_inside_the_range() -> None:
    rng = random.Random("ranged-mean-ends")
    for _ in range(300):
        n_cases = rng.randint(2, 12)
        cases = [case for case in range(n_cases) for _ in range(rng.randint(1, 3))]
        values = [float(rng.choice((1, 3, 4, 5, 5, 5))) for _ in cases]
        found, symmetric = _engine(values, cases, SCORE), _clipped_t(values, cases, SCORE)
        assert found is not None and symmetric is not None
        assert 1.0 <= found[0] <= symmetric[0] <= sum(values) / len(values) <= symmetric[1] <= found[1] <= 5.0


def test_a_mean_in_the_middle_of_its_range_reads_as_the_t_interval_does() -> None:
    values, cases = [2.0, 3.0, 3.0, 4.0, 3.0, 2.0, 4.0, 3.0, 3.0, 3.0], list(range(10))
    found, symmetric = _engine(values, cases, SCORE), _clipped_t(values, cases, SCORE)
    assert found == pytest.approx(symmetric, abs=1e-9)


def test_near_the_ceiling_the_lower_end_reaches_further_and_the_upper_end_stays_inside() -> None:
    """Nineteen cases at 5 and one at 3: the t interval read 4.69 to 5; the lower end is now 4.18."""
    values, cases = [5.0] * 19 + [3.0], list(range(20))
    found, symmetric = _engine(values, cases, SCORE), _clipped_t(values, cases, SCORE)
    assert symmetric == pytest.approx((4.6907, 5.0), abs=5e-4)
    assert found == pytest.approx((4.183, 5.0), abs=5e-3)


def test_a_reading_s_summary_states_the_interval_its_observations_do() -> None:
    """A judged reading holds only its mean, standard error and cases; the page reads it by the same rule."""
    values, cases = [5.0, 5.0, 4.0, 5.0, 2.0, 5.0, 5.0, 5.0], [0, 0, 1, 1, 2, 2, 3, 3]
    sem = clustered_standard_error(values, cases)
    assert sem is not None
    stated = reading_mean_interval(sum(values) / 8, sem, 4, n_observations=8, value_range=SCORE)
    assert stated == _engine(values, cases, SCORE)


def test_a_value_outside_the_range_takes_the_clipped_t_interval() -> None:
    """A host's defect, named by the bundle."""
    values, cases = [5.0, 5.0, 5.0, 7.0, 4.0], list(range(5))
    assert _engine(values, cases, SCORE) == _clipped_t(values, cases, SCORE)


def test_a_yes_or_no_measure_keeps_its_own_interval() -> None:
    """Values that are each 0 or 1 on 0 to 1 are trials, read by the rate's rule as before."""
    from threetears.evals.analysis.stats import proportion_interval

    values, cases = [1.0, 1.0, 0.0, 1.0, 1.0, 1.0], [0, 0, 1, 1, 2, 2]
    assert _engine(values, cases, SHARE) == proportion_interval([value == 1.0 for value in values], cases)


# =============================================================================
# The difference between two arms on a score
# =============================================================================


class PairedTally(NamedTuple):
    """What one paired configuration's replicates did: stated an interval, held the true difference, put the truth on
    the flattering side (less of a gain than the lower end), excluded zero."""

    stated: int
    covered: int
    flattering: int
    excluded_zero: int


#: name -> (the control's slip rate, the candidate's as a share of its case's).
PAIRED: dict[str, tuple[float, float]] = {
    "alike-8-percent": (0.08, 1.0),
    "alike-20-percent": (0.2, 1.0),
    "20-to-8-percent": (0.2, 0.4),
    "8-to-2-percent": (0.08, 0.25),
}
PAIRED_SIZES = [(5, 6), (10, 6), (20, 1), (20, 6), (50, 6)]


@functools.cache
def _paired_tally(shape: str, n_cases: int, tries: int) -> PairedTally:
    control_rate, share = PAIRED[shape]
    truth = 2.5 * control_rate * (1.0 - share)
    rng = random.Random(f"ranged-difference-{shape}-{n_cases}-{tries}")
    stated = covered = flattering = excluded_zero = 0
    for _ in range(REPLICATES):
        control: list[float] = []
        candidate: list[float] = []
        for _ in range(n_cases):
            rate = _slip_rate(rng, control_rate)
            ours = [float(rng.randint(1, 4)) if rng.random() < rate else 5.0 for _ in range(tries)]
            theirs = [float(rng.randint(1, 4)) if rng.random() < rate * share else 5.0 for _ in range(tries)]
            control.append(math.fsum(ours) / tries)
            candidate.append(math.fsum(theirs) / tries)
        found = difference_interval(control, candidate, paired=True, value_range=SCORE)
        if found is None:
            continue
        stated += 1
        covered += found[0] <= truth <= found[1]
        flattering += truth < found[0]
        excluded_zero += not found[0] <= 0.0 <= found[1]
    return PairedTally(stated, covered, flattering, excluded_zero)


class TestThePairedDifference:
    """The interval on the difference between two arms' scores near their ceiling: the paired t interval."""

    @pytest.mark.parametrize(
        ("shape", "n_cases", "tries"),
        [
            (shape, n_cases, tries)
            for shape in ("alike-8-percent", "alike-20-percent")
            for n_cases, tries in PAIRED_SIZES
        ],
    )
    def test_arms_drawn_alike_are_called_apart_at_most_at_the_level(self, shape: str, n_cases: int, tries: int) -> None:
        tally = _paired_tally(shape, n_cases, tries)
        assert tally.excluded_zero / REPLICATES <= at_most(SIGNIFICANCE_ALPHA, REPLICATES)

    @pytest.mark.parametrize(
        ("shape", "n_cases", "tries"),
        [(shape, n_cases, tries) for shape in ("20-to-8-percent", "8-to-2-percent") for n_cases, tries in PAIRED_SIZES],
    )
    def test_a_true_gain_is_overstated_no_more_often_than_stated(self, shape: str, n_cases: int, tries: int) -> None:
        """The truth is below the lower end, the side a claim of a gain reads, at most 2.5% of the time."""
        tally = _paired_tally(shape, n_cases, tries)
        assert tally.flattering / REPLICATES <= at_most((1.0 - INTERVAL_LEVEL) / 2.0, REPLICATES)

    def test_its_far_end_is_short_near_the_ceiling(self) -> None:
        """Pinned as a shortfall: the true gain is past the upper end more often than stated, so pooled over these
        sizes the interval covers under 95%, and no worse than 85%."""
        tallies = [
            _paired_tally(shape, *size) for shape in ("20-to-8-percent", "8-to-2-percent") for size in PAIRED_SIZES
        ]
        pooled = sum(tally.covered for tally in tallies) / sum(tally.stated for tally in tallies)
        assert 0.85 <= pooled < INTERVAL_LEVEL
