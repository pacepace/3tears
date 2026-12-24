"""A bar on a pass rate is settled by a run of the size stated, as often as is stated
(:func:`threetears.evals.analysis.separation.line_cases_to_settle`).

What reads the run is the interval a pass rate prints: Wilson's on cases run once
(:func:`~threetears.evals.analysis.stats.wilson_interval`), and with its design effect where a case ran several times
(:func:`~threetears.evals.analysis.stats.proportion_interval`). The truth is today's rate, as the size's words say.

- **Cases run once** are counted exactly, never simulated: how often a binomial at today's rate reads an interval wholly
  on today's side of the bar, over every count passed of several numbers of cases and the bars a gate is set at.
- **Cases run several times** are drawn, seeded, with rates that differ between cases.
- **An arm that passed everything** is never told a size at which even a perfect run falls short.

That a gate's planned step launches this size, and that it settles the gate through the code that reads one, is held in
``test_caveat_list``.
"""

from __future__ import annotations

import math
from functools import cache
from statistics import median
from typing import Any

import pytest

from packages.evals.tests.simulation_support import Draws, SeededDraws
from threetears.evals.analysis.separation import POWER, Spread, cases_to_separate, line_cases_to_settle, stat_spread
from threetears.evals.analysis.stats import INTERVAL_LEVEL, proportion_interval, wilson_interval

_SEED = 20261224

#: The cases today's figure rests on, and the bars it is read against: a rate's usual gates, a coin toss, and all.
_COUNTS = (5, 10, 20, 40, 100)
_BARS = (0.5, 0.7, 0.8, 0.9, 0.95, 0.98, 1.0)


@cache
def _wilson(passed: int, cases: int) -> tuple[float, float]:
    interval = wilson_interval(passed, cases)
    assert interval is not None
    return interval


def _settled(interval: tuple[float, float], rate: float, bar: float) -> bool:
    """Whether an interval sits wholly on today's side of the bar."""
    return interval[0] > bar if rate > bar else interval[1] < bar


@cache
def _turning(cases: int, bar: float, above: bool) -> int:
    """The fewest passes of ``cases`` whose interval sits wholly above the bar, or the most wholly under it."""
    if above:
        return next((passed for passed in range(cases + 1) if _wilson(passed, cases)[0] > bar), cases + 1)
    return next((passed for passed in range(cases, -1, -1) if _wilson(passed, cases)[1] < bar), -1)


def _delivered(rate: float, bar: float, cases: int) -> float:
    """The share of runs of ``cases`` cases, each run once and passed at ``rate``, whose interval settles the bar."""
    if rate in (0.0, 1.0):
        return float(_settled(_wilson(round(rate * cases), cases), rate, bar))
    turn = _turning(cases, bar, rate > bar)
    reading = range(turn, cases + 1) if rate > bar else range(turn + 1)
    ways = math.lgamma(cases + 1)
    return math.fsum(
        math.exp(
            ways
            - math.lgamma(passed + 1)
            - math.lgamma(cases - passed + 1)
            + passed * math.log(rate)
            + (cases - passed) * math.log(1 - rate)
        )
        for passed in reading
    )


def _today(passed: int, cases: int) -> Spread:
    return stat_spread(passed / cases, ci=_wilson(passed, cases), n=cases, stated_level=INTERVAL_LEVEL, rate="share")


def _read(open_bars: bool) -> list[tuple[float, float]]:
    """For every today's figure and bar, open today or already settled: the share of runs of the stated size that
    settle it, and the share of runs of the size the plain formula gives."""
    shares = []
    for cases in _COUNTS:
        for passed in range(cases + 1):
            rate, today = passed / cases, _today(passed, cases)
            for bar in _BARS:
                if abs(rate - bar) < 0.02 or _settled(_wilson(passed, cases), rate, bar) is open_bars:
                    continue
                size = line_cases_to_settle(today, bar, sided=2, power=POWER)
                if size > 1500:
                    continue
                assert today.per_case is not None
                plain = cases_to_separate(today.per_case, rate - bar, INTERVAL_LEVEL, sided=2, power=POWER)
                shares.append((_delivered(rate, bar, size), _delivered(rate, bar, plain)))
    return shares


def test_a_run_of_the_stated_size_settles_an_open_bar_as_often_as_is_stated() -> None:
    """Every bar today's interval leaves open, counted exactly: the size settles it in 75% to 100% of runs, half of
    the bars within two points of the four in five stated and nineteen in twenty over 78%. The control is the plain
    formula, which reads the interval at today's rate's own spread: more than four in ten are settled in under 75% of
    its runs, and some in none."""
    shares = _read(open_bars=True)
    assert len(shares) > 140
    stated, plain = sorted(share for share, _ in shares), sorted(share for _, share in shares)
    assert stated[0] >= 0.745, stated[0]
    assert stated[len(stated) // 20] >= 0.78, stated[len(stated) // 20]
    assert median(abs(share - POWER) for share in stated) <= 0.02
    assert plain[0] == 0.0 and sum(share < 0.75 for share in plain) / len(plain) > 0.4


def test_a_run_of_the_stated_size_shows_again_what_todays_interval_settled() -> None:
    """A bar already settled is stated a size too, for a design that would show it afresh: 79% of its runs or more."""
    shares = [share for share, _ in _read(open_bars=False)]
    assert len(shares) > 1000
    assert min(shares) >= 0.79, min(shares)


@pytest.mark.parametrize(("cases", "bar"), [(20, 0.9), (10, 0.8), (40, 0.95), (30, 0.9), (6, 0.7)])
def test_an_arm_that_passed_every_case_is_never_sized_where_a_perfect_run_falls_short(cases: int, bar: float) -> None:
    """Twenty of twenty against 90%: a run of 34 that passes everything still reads under the bar at its lower end, so
    no size may be under 35. The plain formula said 27. The even-chance size is that fewest; the size for four in five
    leaves room for a case to fail, since twenty passes do not show that none would."""
    fewest = next(size for size in range(2, 1000) if _wilson(size, size)[0] > bar)
    today = _today(cases, cases)
    assert line_cases_to_settle(today, bar, sided=2, power=0.5) == fewest
    size = line_cases_to_settle(today, bar, sided=2, power=POWER)
    assert _wilson(size - 1, size)[0] > bar, "one case may fail"
    assert size <= 2 * fewest
    assert today.per_case is not None
    plain = cases_to_separate(today.per_case, 1.0 - bar, INTERVAL_LEVEL, sided=2, power=POWER)
    assert plain < fewest, "the control: the plain formula's run could never settle it"


def test_against_a_bar_at_the_end_of_the_scale_the_size_is_what_usually_holds_one_that_misses() -> None:
    """Any case that fails settles a bar of 100%, so the size is the cases four runs in five of which hold a failure."""
    size = line_cases_to_settle(_today(19, 20), 1.0, sided=2, power=POWER)
    assert 0.8 <= 1 - 0.95**size <= 0.9
    assert 1 - 0.95 ** line_cases_to_settle(_today(19, 20), 1.0, sided=2, power=0.5) >= 0.5


def _drawn(rng: Draws, rate: float, apart: float, cases: int, tries: int) -> tuple[float, tuple[float, float]]:
    """A run's pass rate and its interval: half the cases pass ``apart`` more often than ``rate``, half less."""
    outcomes, of = [], []
    for case in range(cases):
        own = rate + (apart if rng.random() < 0.5 else -apart)
        for _ in range(tries):
            outcomes.append(rng.random() < own)
            of.append(case)
    interval = proportion_interval(outcomes, of)
    assert interval is not None
    return sum(outcomes) / len(outcomes), interval


@pytest.mark.parametrize(
    ("rate", "apart", "bar", "cases", "tries"),
    [(0.9, 0.08, 0.8, 30, 3), (0.9, 0.0, 0.8, 30, 3), (0.7, 0.25, 0.6, 30, 3), (0.95, 0.05, 0.9, 60, 3)]
    + [(0.85, 0.12, 0.92, 40, 3), (0.6, 0.35, 0.72, 20, 3), (0.95, 0.05, 0.9, 40, 5)],
)
def test_on_cases_run_several_times_the_size_settles_a_bar_at_least_as_often_as_is_stated(
    rate: float, apart: float, bar: float, cases: int, tries: int
) -> None:
    """Seeded, 400 runs each. Today's interval is the middle of 41 days' at the true rate: it reads what a case's tries
    are worth, which few cases understate, so a size may ask for more than is needed and never for less."""
    rng = SeededDraws(_SEED)
    days = [_drawn(rng, rate, apart, cases, tries) for _ in range(41)]
    width = median(interval[1] - interval[0] for _, interval in days)
    today = stat_spread(
        rate, half_width=width / 2, n=cases * tries, cases=cases, stated_level=INTERVAL_LEVEL, rate="share"
    )
    size = line_cases_to_settle(today, bar, sided=2, power=POWER)
    runs = [_drawn(rng, rate, apart, size, tries)[1] for _ in range(400)]
    share = sum(_settled(interval, rate, bar) for interval in runs) / len(runs)
    assert share >= 0.78, (size, share)


@pytest.mark.parametrize("scale", [1.0, 100.0])
def test_a_rate_reads_one_size_on_either_scale_and_a_spread_no_rate_has_is_read_as_a_mean_s(scale: float) -> None:
    """Shares and percents of one figure ask for the same cases. A stated spread that no rate could have (a standard
    error on a rate of 100%, an interval as wide as the scale) is read as any mean's, never refused or divided by."""
    kind: Any = "share" if scale == 1.0 else "percent"
    low, high = _wilson(36, 40)
    figure = stat_spread(0.9 * scale, ci=(low * scale, high * scale), n=40, stated_level=0.95, rate=kind)
    assert line_cases_to_settle(figure, 0.8 * scale, sided=2, power=POWER) == line_cases_to_settle(
        _today(36, 40), 0.8, sided=2, power=POWER
    )
    for stated in ({"sem": 0.01 * scale}, {"half_width": 0.5 * scale}):
        odd = stat_spread(scale, n=50, stated_level=0.95, rate=kind, **stated)  # type: ignore[arg-type]
        assert line_cases_to_settle(odd, 0.9 * scale, sided=2, power=POWER) >= 2


def test_any_other_mean_s_size_is_the_plain_formula_s() -> None:
    """A score's interval is about as wide wherever its mean sits, so nothing is read at the bar."""
    score = stat_spread(4.2, half_width=0.3, n=30, stated_level=0.95)
    assert score.per_case is not None and score.rate is None
    assert line_cases_to_settle(score, 4.0, sided=2, power=POWER) == cases_to_separate(
        score.per_case, 0.2, 0.95, sided=2, power=POWER
    )
