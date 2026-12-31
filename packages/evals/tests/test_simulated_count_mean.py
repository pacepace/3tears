"""The interval on a mean count covers the truth at its stated level on the shapes counts take (#1183).

Seeded simulation with a known truth. A count (turns, calls, findings, tokens) is bounded below only and
right-skewed, the more so the smaller its mean. Each replicate draws cases from a distribution whose mean is known,
asks the engine for the interval it reports (:func:`~threetears.evals.analysis.stats.observed_mean_interval` with a
floor of zero, the call the bundle makes for a measure declared ``nonnegative`` that is no spend and no time) and
checks whether it holds the true mean.

**What is held, and on which shapes only.** At 5, 10, 20 and 50 cases, of the replicates that state an interval, at
least 95% hold the true mean, less the Monte-Carlo error (an interval of no width is stated, and counts as a miss),
on:

- Poisson counts at mean 0.1, 0.3, 1, 3 and 10 (at 0.1 nine cases in ten read zero);
- negative-binomial counts of size 2 at the same means (variance up to six times the mean);
- counts that are zero in seven cases of ten and Poisson at mean 3 in the rest;
- turns, which are never zero (one more than a Poisson count at mean 4);
- cases repeated three times whose repeats share their case's rate, one of them with six cases in ten at zero.

Pooled over those configurations it is held to 95% itself.

**No interval is stated exactly where every observation is zero**, and so none of no width at zero ever is: a run
of zeros says how often a case is above zero and nothing of how far.

**Where it falls short of its level** (:class:`TestHeavierSpread`): counts whose variance is far above their mean
(negative binomial at size 1 and 0.5, token counts lognormal at log-SD 1.0) are covered 88% to 96%, where the
clipped t interval covered 82% to 94%. A variance in proportion to the mean understates theirs. It is held there to
85% and to covering more often than the t interval on the same draws, never to its level.

**Where it does not hold** (:class:`TestWhereItDoesNotHold`, a strict xfail): one case in ten holds thirty times
the events of the rest. No interval on an unbounded mean holds its level against rare large cases a sample may not
contain.

**What it replaced.** The t interval clipped at zero, labelled 95%, covered 87% at 50 Poisson cases of mean 0.1,
78% at 5 cases of mean 0.3 (22% of those samples are all zeros, and stated ``[0, 0]``), and 87% at 10 zero-heavy
cases. :func:`test_the_clipped_t_interval_would_fail_this_check` keeps that failure visible.

**The difference between two arms** (:class:`TestThePairedDifference`) is the paired t interval over the per-case
differences, unchanged. With no true difference it excludes zero at most 5% of the time on every count shape here,
the dispersed ones included, because a difference of two arms drawn alike is symmetric; and where every case moved
by one amount it states no interval, never one of no width. With a true difference it covers 95% on Poisson counts
and on cases sharing a level of size 2; where the level is heavily dispersed and the arms differ by a ratio, the
differences are skewed and it covers 88% to 93%, held here to 85%.

**The tolerance is the Monte-Carlo error.** 1,000 replicates: the standard error of a 95% coverage is 0.0069, and a
configuration fails below ``0.95 − 4 × 0.0069 = 0.922`` of the replicates that stated an interval
(``simulation_support.at_least``).

The seed only fixes which draws are made; nothing here is tuned to it.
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
    SKEWED_INTERVAL_WITHHELD,
    clustered_standard_error,
    difference_interval,
    interval_withheld,
    mean_interval,
    observed_mean_interval,
)
from packages.evals.tests.simulation_support import at_least, at_most

REPLICATES = 1000
CASE_COUNTS = (5, 10, 20, 50)

#: One case's observations: ``(rng, repeats) -> values``.
DrawCase = Callable[[random.Random, int], list[float]]
Interval = tuple[float, float] | None


def _poisson(rng: random.Random, mean: float) -> int:
    """A Poisson draw by Knuth's product of uniforms: exact, and quick at the means drawn here (at most 30 or so)."""
    if mean <= 0.0:
        return 0
    limit, count, product = math.exp(-mean), 0, rng.random()
    while product > limit:
        count += 1
        product *= rng.random()
    return count


def _negative_binomial(rng: random.Random, mean: float, size: float) -> int:
    """A Poisson count whose rate is gamma with the given mean: variance ``mean + mean² / size``."""
    return _poisson(rng, rng.gammavariate(size, mean / size))


def _independent(draw: Callable[[random.Random], float]) -> DrawCase:
    return lambda rng, repeats: [float(draw(rng)) for _ in range(repeats)]


def _sharing_a_rate(mean: float, *, at_zero: float = 0.0) -> DrawCase:
    """A case's rate is gamma (size 2) about ``mean``, or zero for a share of cases; each repeat is Poisson at it."""

    def draw(rng: random.Random, repeats: int) -> list[float]:
        rate = 0.0 if rng.random() < at_zero else rng.gammavariate(2.0, mean / 2.0)
        return [float(_poisson(rng, rate)) for _ in range(repeats)]

    return draw


def _poisson_cases(mean: float) -> DrawCase:
    return _independent(lambda rng: _poisson(rng, mean))


def _negative_binomial_cases(mean: float, size: float) -> DrawCase:
    return _independent(lambda rng: _negative_binomial(rng, mean, size))


#: name -> (one case's draw, the true mean, repeats per case).
SHAPES: dict[str, tuple[DrawCase, float, int]] = {
    **{f"poisson-{mean}": (_poisson_cases(mean), mean, 1) for mean in (0.1, 0.3, 1.0, 3.0, 10.0)},
    **{
        f"negative-binomial-{mean}-size-2": (_negative_binomial_cases(mean, 2.0), mean, 1)
        for mean in (0.3, 1.0, 3.0, 10.0)
    },
    "seven-in-ten-zero": (_independent(lambda rng: 0 if rng.random() < 0.7 else _poisson(rng, 3.0)), 0.9, 1),
    "turns": (_independent(lambda rng: 1 + _poisson(rng, 4.0)), 5.0, 1),
    "repeated-3": (_sharing_a_rate(3.0), 3.0, 3),
    "repeated-3-sparse": (_sharing_a_rate(0.5), 0.5, 3),
    "repeated-3-six-in-ten-zero": (_sharing_a_rate(1.25, at_zero=0.6), 0.5, 3),
    # Not held to the level: variance far above the mean. See TestHeavierSpread.
    **{
        f"negative-binomial-{mean}-size-0.5": (_negative_binomial_cases(mean, 0.5), mean, 1)
        for mean in (1.0, 3.0, 10.0)
    },
    "turns-size-1": (_independent(lambda rng: 1 + _negative_binomial(rng, 4.0, 1.0)), 5.0, 1),
    # Token counts as skewed as a spend: lognormal about 2,000 at log-SD 1.0, to the whole token. The rounding moves
    # the mean by under a part in a million.
    "tokens-log-sd-1.0": (
        _independent(lambda rng: round(rng.lognormvariate(math.log(2000.0), 1.0))),
        2000.0 * math.exp(0.5),
        1,
    ),
    # Not claimed: one case in ten holds thirty times the events of the rest. See TestWhereItDoesNotHold.
    "one-in-ten-30x": (_independent(lambda rng: _poisson(rng, 30.0 if rng.random() < 0.1 else 1.0)), 3.9, 1),
}

HEAVIER = sorted(name for name in SHAPES if "size-0.5" in name or name in ("turns-size-1", "tokens-log-sd-1.0"))
HELD = sorted(set(SHAPES) - set(HEAVIER) - {"one-in-ten-30x"})
CONFIGURATIONS = [(shape, n_cases) for shape in HELD for n_cases in CASE_COUNTS]


def _engine(values: list[float], cases: list[int]) -> Interval:
    return observed_mean_interval(values, cases=cases, floor=0.0)


def _clipped_t(values: list[float], cases: list[int]) -> Interval:
    sem = clustered_standard_error(values, cases)
    assert sem is not None
    return mean_interval(sum(values) / len(values), sem, len(set(cases)), floor=0.0)


class Tally(NamedTuple):
    """What the replicates of one configuration did: how many stated an interval, held the truth, had no width; how
    many were all zeros, and how many of those stated an interval."""

    stated: int
    covered: int
    zero_width: int
    all_zero: int
    all_zero_stated: int

    @property
    def coverage(self) -> float:
        """The share of the stated intervals that hold the true mean."""
        return self.covered / self.stated


@functools.cache
def _tally(shape: str, n_cases: int, interval: Callable[[list[float], list[int]], Interval]) -> Tally:
    draw, truth, repeats = SHAPES[shape]
    rng = random.Random(f"count-mean-{shape}-{n_cases}")
    stated = covered = zero_width = all_zero = all_zero_stated = 0
    for _ in range(REPLICATES):
        values: list[float] = []
        cases: list[int] = []
        for case in range(n_cases):
            for value in draw(rng, repeats):
                values.append(value)
                cases.append(case)
        found = interval(values, cases)
        zeros = not any(values)
        all_zero += zeros
        if found is None:
            continue
        stated += 1
        all_zero_stated += zeros
        covered += found[0] <= truth <= found[1]
        zero_width += found[0] == found[1]
    return Tally(stated, covered, zero_width, all_zero, all_zero_stated)


@pytest.mark.parametrize(("shape", "n_cases"), CONFIGURATIONS)
def test_the_interval_on_a_mean_count_covers_at_its_level(shape: str, n_cases: int) -> None:
    tally = _tally(shape, n_cases, _engine)
    assert tally.stated >= REPLICATES // 4, f"{shape} at {n_cases} cases stated {tally.stated} intervals"
    assert tally.coverage >= at_least(INTERVAL_LEVEL, tally.stated), (
        f"{shape} at {n_cases} cases covered {tally.coverage:.3f} of {tally.stated}"
    )


def test_pooled_over_the_shapes_it_is_claimed_on_it_covers_at_least_its_level() -> None:
    """Each configuration's bound would pass a method that truly held 93%; pooled, it is held to 95% itself."""
    tallies = [_tally(shape, n_cases, _engine) for shape, n_cases in CONFIGURATIONS]
    assert sum(tally.covered for tally in tallies) / sum(tally.stated for tally in tallies) >= INTERVAL_LEVEL


@pytest.mark.parametrize(("shape", "n_cases"), [(shape, n_cases) for shape in SHAPES for n_cases in CASE_COUNTS])
def test_no_interval_is_stated_exactly_where_every_observation_is_zero(shape: str, n_cases: int) -> None:
    """So no ``[0, 0]`` is ever stated, and nothing else is withheld from two cases up."""
    tally = _tally(shape, n_cases, _engine)
    assert tally.all_zero_stated == 0
    assert tally.stated == REPLICATES - tally.all_zero


@pytest.mark.parametrize(
    ("shape", "n_cases", "ceiling"),
    [("poisson-0.1", 50, 0.90), ("poisson-0.3", 5, 0.82), ("seven-in-ten-zero", 10, 0.90)],
)
def test_the_clipped_t_interval_would_fail_this_check(shape: str, n_cases: int, ceiling: float) -> None:
    """The interval this one replaced, on the same draws: 87%, 78% and 87% in the review, under the 92.2% bound."""
    tally = _tally(shape, n_cases, _clipped_t)
    assert tally.stated == REPLICATES
    assert tally.coverage < ceiling < at_least(INTERVAL_LEVEL, REPLICATES)


def test_the_clipped_t_interval_states_a_zero_that_never_covers() -> None:
    """The failure this guards, on the same draws: about a fifth of 5-case samples at mean 0.3."""
    tally = _tally("poisson-0.3", 5, _clipped_t)
    assert tally.all_zero_stated == tally.all_zero >= REPLICATES // 6


class TestHeavierSpread:
    """Variance far above the mean: negative binomial at size 0.5 and 1, tokens lognormal at log-SD 1.0. The upper
    end takes the variance in proportion to the mean, which understates theirs, so the interval covers 88% to 96%:
    more often than the clipped t interval on the same draws, and under its level. A token count this skewed is
    read better as a spend is (``docs/open-problems.md``)."""

    @pytest.mark.parametrize(("shape", "n_cases"), [(shape, n_cases) for shape in HEAVIER for n_cases in CASE_COUNTS])
    def test_it_covers_more_often_than_the_clipped_t_interval_and_at_least_85_percent(
        self, shape: str, n_cases: int
    ) -> None:
        engine, clipped = _tally(shape, n_cases, _engine), _tally(shape, n_cases, _clipped_t)
        assert engine.coverage >= 0.85, f"{shape} at {n_cases} cases covered {engine.coverage:.3f}"
        assert engine.covered - engine.all_zero_stated >= clipped.covered

    def test_pooled_it_is_under_its_level(self) -> None:
        """Pinned as a shortfall, so the day it holds its level there this fails and the limit is struck."""
        tallies = [_tally(shape, n_cases, _engine) for shape in HEAVIER for n_cases in CASE_COUNTS]
        pooled = sum(tally.covered for tally in tallies) / sum(tally.stated for tally in tallies)
        assert 0.90 <= pooled < INTERVAL_LEVEL


class TestWhereItDoesNotHold:
    """One case in ten holds thirty times the events of the rest. A sample without such a case has a small mean and
    a small spread together, and no reading of its own spread finds the missing cases: about 55%, 65% and 88% at 5,
    10 and 20 cases (``docs/open-problems.md``)."""

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="no interval on an unbounded mean holds its level against rare large cases (open-problems.md)",
    )
    @pytest.mark.parametrize("n_cases", [5, 10, 20])
    def test_a_count_dominated_by_rare_large_cases_is_covered_at_the_level(self, n_cases: int) -> None:
        tally = _tally("one-in-ten-30x", n_cases, _engine)
        assert tally.coverage >= at_least(INTERVAL_LEVEL, tally.stated)


def test_the_lower_end_is_the_clipped_t_intervals_and_the_upper_end_is_never_below_it() -> None:
    rng = random.Random("count-mean-ends")
    for _ in range(300):
        n_cases = rng.randint(2, 12)
        cases = [case for case in range(n_cases) for _ in range(rng.randint(1, 3))]
        values = [float(_negative_binomial(rng, 2.0, 1.0)) for _ in cases]
        found = _engine(values, cases)
        if not any(values):
            assert found is None
            continue
        symmetric = _clipped_t(values, cases)
        assert found is not None and symmetric is not None
        assert found[0] == symmetric[0] >= 0.0
        assert symmetric[1] <= found[1] < math.inf
        assert found[0] <= sum(values) / len(values) <= found[1]


def test_one_event_in_five_cases_reaches_well_past_the_t_interval() -> None:
    """The mean is 0.2 and its t interval stops at 0.76. The score bound allows for a mean several times the one
    this sample happened to hold: 1.92."""
    found = _engine([1.0, 0.0, 0.0, 0.0, 0.0], list(range(5)))
    assert found == pytest.approx((0.0, 1.9209), abs=5e-4)
    assert _clipped_t([1.0, 0.0, 0.0, 0.0, 0.0], list(range(5))) == pytest.approx((0.0, 0.7553), abs=5e-4)


def test_a_count_that_varies_little_keeps_an_interval_near_the_t_intervals() -> None:
    """Turns of 3 to 5 about a mean of 4: the upper end moves from 4.48 to 4.51, the lower not at all."""
    values, cases = [3.0, 4.0, 4.0, 5.0, 4.0, 3.0, 5.0, 4.0, 4.0, 4.0], list(range(10))
    found, symmetric = _engine(values, cases), _clipped_t(values, cases)
    assert found is not None and symmetric is not None
    assert found[0] == symmetric[0]
    assert symmetric[1] < found[1] < symmetric[1] + 0.05


def test_every_case_at_zero_states_no_interval_and_says_why() -> None:
    """A ``[0, 0]`` at 95% says no case is ever above zero, which six zeros cannot show."""
    assert _engine([0.0] * 6, list(range(6))) is None
    assert interval_withheld(0.0) == (
        "no interval: every case read zero, so nothing shows how far above it a case can be"
    )
    assert interval_withheld(0.25) == SKEWED_INTERVAL_WITHHELD


def test_equal_counts_above_zero_keep_an_interval_of_no_width() -> None:
    """As any equal values do; a limit, recorded in open-problems."""
    assert _engine([3.0] * 4, list(range(4))) == (3.0, 3.0)


def test_two_cases_state_an_interval() -> None:
    """Unlike a spend, which needs five above zero: the bound reads the sample's own spread on its t multiplier."""
    found = _engine([1.0, 4.0], [0, 1])
    assert found is not None and found[0] == 0.0 and found[1] > 2.5 + 12.7 * 1.5


def test_a_value_below_the_floor_takes_the_clipped_t_interval() -> None:
    """A host's defect, named by the bundle."""
    values, cases = [-3.0, 1.0, 2.0, 4.0, 5.0, 6.0], list(range(6))
    assert _engine(values, cases) == _clipped_t(values, cases)


def test_a_measure_with_a_declared_range_is_not_read_as_a_count() -> None:
    """A rubric score on 1 to 5 takes the interval of a mean on its range (``tests/test_simulated_ranged_mean.py``),
    whatever floor is passed beside the range: its upper end stays inside the scale, where the count's rule, which
    knows no top, runs past it."""
    values, cases = [4.0, 5.0, 5.0, 5.0], [0, 1, 2, 3]
    scored = observed_mean_interval(values, cases=cases, value_range=(1.0, 5.0), floor=1.0)
    counted = observed_mean_interval(values, cases=cases, floor=1.0)
    assert scored == observed_mean_interval(values, cases=cases, value_range=(1.0, 5.0))
    assert scored is not None and counted is not None
    assert scored[1] == 5.0 < counted[1]
    # Nor is it the t interval clipped to the scale: near the top its lower end reaches further.
    symmetric = _clipped_t(values, cases)
    assert symmetric is not None
    assert scored[0] == pytest.approx(2.20, abs=0.01) and symmetric[0] == pytest.approx(3.95, abs=0.01)


# =============================================================================
# The difference between two arms on a count
# =============================================================================

#: One case under both arms: ``rng -> (control, candidate)``.
DrawPair = Callable[[random.Random], tuple[float, float]]


def _sharing_a_level(control: float, candidate: float, size: float | None) -> tuple[DrawPair, float]:
    """A case's level is gamma about 1 (the given size; none for no level), and each arm is Poisson at its mean
    times the level, so the arms differ by a ratio and the cases share what makes a case long."""

    def draw(rng: random.Random) -> tuple[float, float]:
        level = 1.0 if size is None else rng.gammavariate(size, 1.0 / size)
        return float(_poisson(rng, control * level)), float(_poisson(rng, candidate * level))

    return draw, candidate - control


#: name -> (one case's pair, the true difference).
PAIRED: dict[str, tuple[DrawPair, float]] = {
    "poisson-0.3-alike": _sharing_a_level(0.3, 0.3, None),
    "poisson-3-alike": _sharing_a_level(3.0, 3.0, None),
    "level-size-2-alike": _sharing_a_level(3.0, 3.0, 2.0),
    "level-size-0.5-alike": _sharing_a_level(3.0, 3.0, 0.5),
    "poisson-0.3-to-0.6": _sharing_a_level(0.3, 0.6, None),
    "poisson-1-to-2": _sharing_a_level(1.0, 2.0, None),
    "level-size-2-3-to-4.5": _sharing_a_level(3.0, 4.5, 2.0),
    # Not held to the level: the differences are skewed. See the last test of TestThePairedDifference.
    "level-size-0.5-3-to-4.5": _sharing_a_level(3.0, 4.5, 0.5),
}
ALIKE = sorted(name for name in PAIRED if name.endswith("alike"))
DIFFERING = ["level-size-2-3-to-4.5", "poisson-0.3-to-0.6", "poisson-1-to-2"]


class PairedTally(NamedTuple):
    """What one paired configuration's replicates did: stated an interval, held the true difference, excluded zero,
    had no width."""

    stated: int
    covered: int
    excluded_zero: int
    zero_width: int


@functools.cache
def _paired_tally(shape: str, n_cases: int) -> PairedTally:
    draw, truth = PAIRED[shape]
    rng = random.Random(f"count-difference-{shape}-{n_cases}")
    stated = covered = excluded_zero = zero_width = 0
    for _ in range(REPLICATES):
        pairs = [draw(rng) for _ in range(n_cases)]
        found = difference_interval([a for a, _ in pairs], [b for _, b in pairs], paired=True)
        if found is None:
            continue
        stated += 1
        covered += found[0] <= truth <= found[1]
        excluded_zero += not found[0] <= 0.0 <= found[1]
        zero_width += found[0] == found[1]
    return PairedTally(stated, covered, excluded_zero, zero_width)


class TestThePairedDifference:
    """The interval on the difference between two arms on a count: the paired t interval, as on any measure."""

    @pytest.mark.parametrize(("shape", "n_cases"), [(shape, n_cases) for shape in ALIKE for n_cases in CASE_COUNTS])
    def test_arms_drawn_alike_are_called_apart_at_most_at_the_level(self, shape: str, n_cases: int) -> None:
        """Over every replicate, one that states no interval calling nothing."""
        tally = _paired_tally(shape, n_cases)
        assert tally.excluded_zero / REPLICATES <= at_most(SIGNIFICANCE_ALPHA, REPLICATES)

    @pytest.mark.parametrize(("shape", "n_cases"), [(shape, n_cases) for shape in DIFFERING for n_cases in CASE_COUNTS])
    def test_a_true_difference_is_covered_at_the_level(self, shape: str, n_cases: int) -> None:
        tally = _paired_tally(shape, n_cases)
        assert tally.stated >= REPLICATES * 9 // 10
        assert tally.covered / tally.stated >= at_least(INTERVAL_LEVEL, tally.stated)

    @pytest.mark.parametrize(("shape", "n_cases"), [(shape, n_cases) for shape in PAIRED for n_cases in CASE_COUNTS])
    def test_no_interval_of_no_width_is_ever_stated(self, shape: str, n_cases: int) -> None:
        """Cases that all moved by one amount, none included, state no interval."""
        assert _paired_tally(shape, n_cases).zero_width == 0

    @pytest.mark.parametrize("n_cases", CASE_COUNTS)
    def test_a_ratio_on_a_heavily_dispersed_level_is_covered_under_the_level(self, n_cases: int) -> None:
        """The differences are skewed there (a long case gains more), so the t interval covers 88% to 93%."""
        tally = _paired_tally("level-size-0.5-3-to-4.5", n_cases)
        assert 0.85 <= tally.covered / tally.stated < at_most(INTERVAL_LEVEL, tally.stated)
