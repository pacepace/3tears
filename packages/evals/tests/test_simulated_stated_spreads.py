"""Two readings built from stated standard errors hold the level they state (#1183).

Both took a fixed normal multiple of a standard error whatever the cases behind it. Seeded simulation, on normal
values, with a known truth:

- **A chart's descriptive rule** (``report.parts.charting.spread`` and ``separated``): a change between two arms'
  figures is bold where it lies beyond the hypotenuse of their 95% half-widths, labelled "95% uncorrected". A
  figure's half-width is now its standard error times the t multiplier at its own cases. Arms that do not differ are
  bold at most 5% of the time at every count; at 1.96 standard errors they were bold 13% of the time over three cases
  an arm, and 17% where the smaller arm was the noisier.
- **An overall derived from its cells** (``cell_mean``): the plain mean of disjoint cells' means, its half-width the
  cells' half-widths combined as their standard errors are. A cell that states only a standard error brings its own t
  half-width, and the derived interval covers the true mean at least 95% of the time; on the normal multiple it
  covered 92% over four cells of three cases, and 73% where a cell of two cases carried most of the spread.

Half-widths each on their own t multiplier, combined by the root of their squares, cover at least their level on
normal values (Banerjee 1961). ``test_cell_mean_interval.py`` holds the cell mean's code to that arithmetic; this file
holds the arithmetic to its level.

**The tolerance is the Monte-Carlo error** (``simulation_support``): 2,000 replicates, so a 5% rate fails above 6.9%
and a 95% coverage below 93.1%. The seed only fixes which draws are made.
"""

from __future__ import annotations

import functools
import math
import random
from statistics import NormalDist, fmean, stdev

import pytest

from threetears.evals.analysis.report.parts.charting import separated, spread
from threetears.evals.analysis.report_input import Stat
from threetears.evals.analysis.stats import INTERVAL_LEVEL, SIGNIFICANCE_ALPHA, ci_half_width
from packages.evals.tests.simulation_support import at_least, at_most

REPLICATES = 2000

#: The fixed multiple both readings took.
_Z = NormalDist().inv_cdf(0.5 + INTERVAL_LEVEL / 2.0)

#: Two arms that do not differ: the cases of each, and the second arm's SD against the first's 1.
ARMS = [(3, 3, 1.0), (5, 5, 1.0), (10, 10, 1.0), (30, 30, 1.0), (3, 10, 1.0), (3, 10, 3.0), (10, 3, 3.0)]


def _figure(rng: random.Random, cases: int, sd: float) -> Stat:
    values = [rng.gauss(0.0, sd) for _ in range(cases)]
    return Stat(mean=fmean(values), sem=stdev(values) / math.sqrt(cases), n=cases, n_cases=cases)


@functools.cache
def _bold(first: int, second: int, sd: float) -> tuple[int, int]:
    """How many replicates the rule calls bold, and how many 1.96 standard errors would have."""
    rng = random.Random(f"descriptive-rule-{first}-{second}-{sd}")
    by_rule = by_normal = 0
    for _ in range(REPLICATES):
        mine, theirs = _figure(rng, first, 1.0), _figure(rng, second, sd)
        assert mine.mean is not None and theirs.mean is not None and mine.sem is not None and theirs.sem is not None
        change = float(theirs.mean) - float(mine.mean)
        by_rule += separated(change, [spread(mine), spread(theirs)]) is True
        by_normal += abs(change) > _Z * math.hypot(float(mine.sem), float(theirs.sem))
    return by_rule, by_normal


@pytest.mark.parametrize(("first", "second", "sd"), ARMS)
def test_arms_that_do_not_differ_are_bold_at_most_at_the_level(first: int, second: int, sd: float) -> None:
    by_rule, _ = _bold(first, second, sd)
    assert by_rule / REPLICATES <= at_most(SIGNIFICANCE_ALPHA, REPLICATES)


@pytest.mark.parametrize(("first", "second", "sd"), [(3, 3, 1.0), (3, 10, 1.0), (10, 3, 3.0)])
def test_the_fixed_normal_multiple_would_fail_this_check(first: int, second: int, sd: float) -> None:
    """What the rule replaced, on the same draws: 13%, 12% and 17% in the review."""
    _, by_normal = _bold(first, second, sd)
    assert by_normal / REPLICATES > 0.09 > at_most(SIGNIFICANCE_ALPHA, REPLICATES)


def test_a_figure_s_half_width_is_its_standard_error_on_the_t_multiplier_at_its_cases() -> None:
    assert spread(Stat(mean=1.0, sem=0.5, n=9, n_cases=3)) == ci_half_width(0.5, 3) == pytest.approx(2.1513, abs=1e-4)
    # Its observations where it states no cases; its own half-width where it states one.
    assert spread(Stat(mean=1.0, sem=0.5, n=9)) == ci_half_width(0.5, 9)
    assert spread(Stat(mean=1.0, half_width=0.7, n_cases=3)) == 0.7


def test_a_standard_error_with_no_count_has_no_half_width_and_its_row_is_not_read() -> None:
    """No count, no multiplier at a level: the row is neither bold nor muted, never bold on 1.96."""
    counted, uncounted = Stat(mean=0.0, sem=0.1, n_cases=30), Stat(mean=9.0, sem=0.1)
    assert spread(uncounted) is None
    assert separated(9.0, [spread(counted), spread(uncounted)]) is None
    assert spread(Stat(mean=0.0, sem=0.1, n_cases=1)) is None


#: Disjoint cells: each one's cases, and each one's SD. The last is not claimed for the normal multiple.
CELLS: dict[str, tuple[tuple[int, ...], tuple[float, ...]]] = {
    "four-of-three": ((3, 3, 3, 3), (1.0, 1.0, 1.0, 1.0)),
    "four-of-five": ((5, 5, 5, 5), (1.0, 1.0, 1.0, 1.0)),
    "uneven": ((3, 5, 8, 20), (1.0, 1.0, 1.0, 1.0)),
    "uneven-small-cell-noisy": ((3, 5, 8, 20), (3.0, 1.0, 1.0, 1.0)),
    "twelve-of-five": ((5,) * 12, (1.0,) * 12),
    "two-cells-small-one-noisy": ((2, 10), (3.0, 1.0)),
    "six-of-thirty": ((30,) * 6, (1.0,) * 6),
}


@functools.cache
def _covered(name: str) -> tuple[int, int]:
    """How many replicates' derived interval holds the true mean of the cells' means (zero): each cell's half-width
    its own t multiplier's, and each the normal multiple's."""
    cases, sds = CELLS[name]
    rng = random.Random(f"cell-mean-{name}")
    by_rule = by_normal = 0
    for _ in range(REPLICATES):
        means, errors = [], []
        for count, sd in zip(cases, sds, strict=True):
            values = [rng.gauss(0.0, sd) for _ in range(count)]
            means.append(fmean(values))
            errors.append(stdev(values) / math.sqrt(count))
        halves = [ci_half_width(error, count) for error, count in zip(errors, cases, strict=True)]
        overall = abs(fmean(means))
        by_rule += overall <= math.hypot(*(half for half in halves if half is not None)) / len(cases)
        by_normal += overall <= _Z * math.hypot(*errors) / len(cases)
    return by_rule, by_normal


@pytest.mark.parametrize("name", sorted(CELLS))
def test_cells_each_on_their_own_t_multiplier_cover_at_the_level(name: str) -> None:
    by_rule, _ = _covered(name)
    assert by_rule / REPLICATES >= at_least(INTERVAL_LEVEL, REPLICATES)


@pytest.mark.parametrize(("name", "ceiling"), [("two-cells-small-one-noisy", 0.80), ("uneven-small-cell-noisy", 0.90)])
def test_the_normal_multiple_on_small_cells_would_fail_this_check(name: str, ceiling: float) -> None:
    """What a cell stating only a standard error was read by, on the same draws: 73% and 86% in the review."""
    _, by_normal = _covered(name)
    assert by_normal / REPLICATES < ceiling < at_least(INTERVAL_LEVEL, REPLICATES)
