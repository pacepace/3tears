"""The statistics reads as they were at 0e874952c, before the spread screen and the overflow fallback.

**A frozen reference: never edit it to follow stats.py.** Each definition is copied verbatim from
``git show 0e874952c:packages/evals/src/threetears/evals/analysis/stats.py``, renamed public (a leading ``frozen_``)
so a test may import it; the bodies are untouched. The tests hold today's public reads to these: equal wherever the old
read gave a finite answer, so a change that moves a result shows here.
"""

from __future__ import annotations

import math
from collections.abc import Hashable, Sequence
from fractions import Fraction
from typing import Final, NamedTuple

from threetears.evals.analysis.stats import (
    MIN_PAIRS_FOR_CORRELATION,
    PredictionPoweredMean,
    SignificanceResult,
    VarianceComponents,
    ci_half_width,
    hedges_j,
)


FROZEN_ROUNDING_ULPS: Final = 4


def frozen_sign_flip_p(n: int) -> float:
    """The exact two-sided sign-flip p of ``n`` paired differences all one nonzero amount: ``2 ** (1 - n)``.

    Under the null of exchangeable signs each of the ``2 ** n`` assignments is equally likely, and only the
    two all-one-sign ones are as extreme as the observed.
    """
    return min(1.0, 2.0 ** (1 - n))


def frozen_constant_split_p(n_a: int, n_b: int) -> float:
    """The exact two-sided permutation p of two unpaired samples, each constant and the two different.

    Of the ``C(n_a + n_b, n_a)`` equally likely ways to split the pooled values between the sides, only the
    two that put one side's values all above the other's are as extreme as the observed: ``2 / C(n_a + n_b,
    n_a)``. The unpaired counterpart of :func:`frozen_sign_flip_p`, and the one p both :func:`separation_p` and
    :func:`level_difference` state for that pattern.
    """
    return min(1.0, 2.0 / math.comb(n_a + n_b, n_a))


def frozen_all_equal(values: Sequence[float | Fraction], *, tolerance: Fraction = Fraction(0)) -> bool:
    """Whether every value is the first, to within ``tolerance``."""
    first = Fraction(values[0])
    return all(abs(Fraction(value) - first) <= tolerance for value in values)


def frozen_rounding_tolerance(*samples: Sequence[Fraction]) -> Fraction:
    """How far apart two exact values of these samples, or two differences of them, may be and still be one amount.

    Each operand came out of float arithmetic and carries up to half a unit in its last place, and a difference of two
    carries both, so :data:`FROZEN_ROUNDING_ULPS` units in the last place of the largest operand bounds what rounding alone
    can put between them, with room for the arithmetic that made the operands.
    """
    largest = max((abs(float(value)) for sample in samples for value in sample), default=0.0)
    return Fraction(FROZEN_ROUNDING_ULPS * math.ulp(largest))


def frozen_no_spread_p(a: Sequence[Fraction], b: Sequence[Fraction], *, paired: bool) -> float | None:
    """The exact permutation p where two exact samples have no spread to test, else ``None``.

    Paired, every difference one amount: ``2 ** (1 - n)`` (:func:`frozen_sign_flip_p`), or 1 when that amount is
    zero. Unpaired, each side constant: ``2 / C(n_a + n_b, n_a)`` (:func:`frozen_constant_split_p`), or 1 when the
    two constants agree. Decided on exact values (:func:`exact_decimal`), so a float residue cannot pass for a
    spread, and two values are one amount when they differ by no more than the rounding their operands carry
    (:data:`FROZEN_ROUNDING_ULPS` units in the last place of the largest operand): ``0.01 + 0.0001`` and ``0.05 + 0.0001``
    are floats whose shortest decimals end ``...6`` apart, and the move is still one amount. A spread past that is a
    spread, however small. The one detector of that pattern, shared by :func:`separation_test`,
    :func:`paired_change` and :func:`level_difference`.

    **The p is a test of symmetry (or exchangeability), never of the mean**, and no verdict reads it as one
    (#597): a mean that did not move can still put every case on one side of zero (+1 four times in five, −4 the
    fifth, gives twenty cases at +1 one time in 87, where this states one in 524,288). Callers read only whether
    it is None (the values have spread) or 1 (identical values).

    :param a: One side's exact values, at least two.
    :param b: The other's, aligned with ``a`` when ``paired``.
    :param paired: Whether the two are one-to-one.
    :return: The exact p, or ``None`` when the values have spread and a t-test reads them.
    """
    tolerance = frozen_rounding_tolerance(a, b)
    if paired:
        diffs = [y - x for x, y in zip(a, b)]
        if not frozen_all_equal(diffs, tolerance=tolerance):
            return None
        return 1.0 if frozen_all_equal([Fraction(0), *diffs], tolerance=tolerance) else frozen_sign_flip_p(len(diffs))
    if not (frozen_all_equal(a, tolerance=tolerance) and frozen_all_equal(b, tolerance=tolerance)):
        return None
    return 1.0 if abs(a[0] - b[0]) <= tolerance else frozen_constant_split_p(len(a), len(b))


def frozen_sample_std(values: list[float]) -> float:
    """Sample standard deviation (ddof=1); 0.0 for a constant/short sample."""
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))


def frozen_standard_error_of_mean(values: list[float]) -> float | None:
    """Standard error of the mean — how precisely this sample locates the mean.

    ``None`` for fewer than two observations, which is the honest answer rather
    than ``0.0``: a single measurement has *unknown* precision, and rendering it
    as zero spread would present the least certain cell in a pivot as the most
    certain one. A genuinely constant sample of two or more does return ``0.0``,
    because that is a measurement, not an absence.

    :param values: The sample. Must already be the quantity being averaged — pass
        per-case means when the aggregate is a mean over cases, so the
        dispersion describes the same estimate the value reports.
    :return: ``sd / sqrt(n)`` with ``ddof=1``, or ``None`` when ``n < 2``.
    """
    n = len(values)
    if n < 2:
        return None
    return frozen_sample_std([float(v) for v in values]) / math.sqrt(n)


FROZEN_UNTESTED = SignificanceResult(None, None, None)


class FrozenTStatistic(NamedTuple):
    """The pieces of one two-sample t test: the difference it tests, its standard error, df, and effect size."""

    delta: float
    se: float
    df: float
    hedges_g: float | None


def frozen_t_statistic(a: list[float], b: list[float], *, paired: bool) -> FrozenTStatistic | SignificanceResult:
    """The statistic :func:`composite_significance` tests and :func:`difference_interval` bounds — one computation.

    :return: The statistic, or the :class:`SignificanceResult` that stands for no test (too few observations,
        a length mismatch, or zero spread).
    """
    if paired:
        if len(a) != len(b) or len(a) < 2:
            return FROZEN_UNTESTED
        diffs = [y - x for x, y in zip(a, b)]
        n = len(diffs)
        mean_diff = sum(diffs) / n
        sd = frozen_sample_std(diffs)
        if sd == 0.0:
            return SignificanceResult(0.0, False, None) if mean_diff == 0.0 else FROZEN_UNTESTED
        j = hedges_j(n - 1)
        return FrozenTStatistic(mean_diff, sd / math.sqrt(n), float(n - 1), None if j is None else j * mean_diff / sd)
    if len(a) < 2 or len(b) < 2:
        return FROZEN_UNTESTED
    na, nb = len(a), len(b)
    mean_a = sum(a) / na
    mean_b = sum(b) / nb
    sd_a = frozen_sample_std(a)
    sd_b = frozen_sample_std(b)
    pooled = math.sqrt(((na - 1) * sd_a**2 + (nb - 1) * sd_b**2) / (na + nb - 2))
    if pooled == 0.0:
        return SignificanceResult(0.0, False, None) if mean_a == mean_b else FROZEN_UNTESTED
    j = hedges_j(na + nb - 2)
    se = math.sqrt(sd_a**2 / na + sd_b**2 / nb)
    if se == 0.0:
        return FROZEN_UNTESTED
    # Hsu's degrees of freedom, not Welch–Satterthwaite's: see composite_significance.
    return FrozenTStatistic(
        mean_b - mean_a, se, float(min(na, nb) - 1), None if j is None else j * (mean_b - mean_a) / pooled
    )


def frozen_require_aligned(values: Sequence[object], cases: Sequence[Hashable]) -> None:
    if len(values) != len(cases):
        raise ValueError(f"every observation needs its case; got {len(values)} observations and {len(cases)} cases")


def frozen_clustered_standard_error(values: Sequence[float], cases: Sequence[Hashable]) -> float | None:
    """Standard error of the mean of observations that come in cases — the cluster-robust form.

    Repeats of one case share everything about the case, so they are not independent draws, and the
    plain SEM over them is too small by about the square root of the repeats when cases differ more
    than repeats do. This is Miller's cluster-robust standard error ("Adding Error Bars to Evals",
    2024) with the ``G / (G - 1)`` small-sample factor over ``G`` cases:
    ``sqrt(G / (G - 1) * Σ_g (Σ_i (y_gi - ȳ))²) / N``. It is the SE of the mean every reading reports — the
    mean over the observations — and it is read on ``G - 1`` degrees of freedom.

    It reduces to the forms a reader already knows. With every case observed once it is
    :func:`frozen_standard_error_of_mean` (and returns exactly that). With every case observed the same number
    of times it equals the SEM of the case means, the statistic a comparison between arms runs on.

    :param values: The observations.
    :param cases: Each observation's case, aligned with ``values``.
    :return: The standard error, or ``None`` below two cases: one case has no between-case spread to
        estimate, however often it was repeated, and its repeats say nothing about another case.
    :raises ValueError: ``values`` and ``cases`` differ in length.
    """
    frozen_require_aligned(values, cases)
    n = len(values)
    distinct = set(cases)
    if len(distinct) == n:
        return frozen_standard_error_of_mean([float(value) for value in values])
    groups = len(distinct)
    if groups < 2:
        return None
    mean = sum(values) / n
    residual_by_case: dict[Hashable, float] = {}
    for value, case in zip(values, cases):
        residual_by_case[case] = residual_by_case.get(case, 0.0) + (value - mean)
    return math.sqrt(groups / (groups - 1) * sum(r * r for r in residual_by_case.values())) / n


def frozen_prediction_powered_mean(
    judge: Sequence[float],
    cases: Sequence[Hashable],
    human: Sequence[float | None],
    *,
    value_range: tuple[float, float] | None = None,
) -> PredictionPoweredMean | None:
    """The prediction-powered estimate of a mean (Angelopoulos et al., "Prediction-powered inference", 2023).

    The judge scores every observation; people label some. The judge's mean over all of them is precise and possibly
    biased; the labelled observations measure that bias as the rectifier, the mean of ``human - judge`` over them.
    Their sum estimates the mean people would have given, and its interval stays valid however biased the judge is:
    a constant bias moves the rectifier by exactly as much and leaves the variance alone. A judge that tracks people
    closely makes ``human - judge`` nearly constant, so the interval approaches the judge-only one's width; a judge
    that does not leaves it near the labelled-only one's.

    **The variance is the analytic cluster-robust one, not a bootstrap**, because every other interval in the bundle
    is (:func:`frozen_clustered_standard_error` read on t), so this one is read on the same footing beside them. The
    estimate is linear in the observations: observation ``i`` contributes ``f_i / N`` plus, when labelled,
    ``(y_i - f_i) / n``. Its residual is ``(f_i - f̄) / N + [i labelled] (r_i - r̄) / n``, and the variance is
    ``G_L / (G_L - 1) Σ_g (Σ_{i in g} residual_i)²`` over cases ``g``. Without repeats and with the labelled set
    disjoint from the rest, that is Angelopoulos' ``var(f) / N + var(y - f) / n``. Here the labelled results are
    among the ``N`` (the judge mean is over every result), so the two terms covary; summing residuals within a case
    before squaring carries that covariance, and the repeats of a case, rather than treating them as independent.
    The small-sample factor and the degrees of freedom are the LABELLED cases' (``G_L``, never all ``G``): the
    rectifier's spread is estimated from them alone, and it dominates the width whenever few results are labelled.
    That is conservative on the judge's term, whose own factor would be ``G / (G - 1)``.

    With every observation labelled the estimate is the people's mean and its standard error is
    :func:`frozen_clustered_standard_error` of their scores read on the same cases.

    :param judge: The judge's score per observation.
    :param cases: Each observation's case, aligned with ``judge``.
    :param human: People's score per observation (a mean over raters where several rated it), or None where nobody
        did, aligned with ``judge`` and on its scale.
    :param value_range: The scale's inclusive bounds, which the interval is clipped to; the estimate itself is not,
        since clipping it would bias it.
    :return: The estimate, or None when no observation is labelled — there is nothing to combine.
    :raises ValueError: ``judge``, ``cases`` and ``human`` differ in length.
    """
    frozen_require_aligned(judge, cases)
    frozen_require_aligned(human, cases)
    gaps = {index: float(value) - judge[index] for index, value in enumerate(human) if value is not None}
    if not gaps:
        return None
    total, n_labelled = len(judge), len(gaps)
    judge_mean = math.fsum(judge) / total
    rectifier = math.fsum(gaps.values()) / n_labelled
    labelled_cases = len({cases[index] for index in gaps})
    if labelled_cases < 2:
        return PredictionPoweredMean(judge_mean + rectifier, judge_mean, rectifier, None, None)
    residual_by_case: dict[Hashable, float] = {}
    for index, (score, case) in enumerate(zip(judge, cases)):
        residual = (score - judge_mean) / total
        if index in gaps:
            residual += (gaps[index] - rectifier) / n_labelled
        residual_by_case[case] = residual_by_case.get(case, 0.0) + residual
    sem = math.sqrt(labelled_cases / (labelled_cases - 1) * math.fsum(r * r for r in residual_by_case.values()))
    mean = judge_mean + rectifier
    half = ci_half_width(sem, labelled_cases)
    assert half is not None  # two or more labelled cases
    low, high = mean - half, mean + half
    if value_range is not None:
        bottom, top = value_range
        # Clipped into the scale, and kept an interval when the estimate itself falls past an end.
        low, high = min(max(bottom, low), top), max(min(top, high), bottom)
    return PredictionPoweredMean(mean, judge_mean, rectifier, sem, (low, high))


def frozen_pairing_correlation(a: Sequence[float], b: Sequence[float]) -> float | None:
    """Pearson's r between two paired samples: how far the arms' per-case results moved together.

    Pairing on the case removes the between-case variance the two arms share, so it buys power exactly as far as
    their per-case results correlate: the paired difference's variance is ``var(a) + var(b) − 2·r·sd(a)·sd(b)``.
    Reported beside a paired comparison so a reader sees what pairing bought (Miller, *Adding Error Bars to
    Evals*, 2024): near 1 it bought much, near 0 nothing, and a negative r means the paired test is WEAKER than an
    unpaired one would have been.

    :param a: One side's per-case values.
    :param b: The other side's, aligned with ``a`` case by case.
    :return: r, in [-1, 1]; None below :data:`MIN_PAIRS_FOR_CORRELATION` pairs, and where either side has no spread
        (a constant has no correlation with anything).
    :raises ValueError: If the two samples are not the same length.
    """
    if len(a) != len(b):
        raise ValueError(f"a correlation pairs its samples case by case; got {len(a)} and {len(b)} values")
    n = len(a)
    if n < MIN_PAIRS_FOR_CORRELATION:
        return None
    mean_a = math.fsum(a) / n
    mean_b = math.fsum(b) / n
    centred_a = [x - mean_a for x in a]
    centred_b = [y - mean_b for y in b]
    spread_a = math.fsum(x * x for x in centred_a)
    spread_b = math.fsum(y * y for y in centred_b)
    if spread_a <= 0.0 or spread_b <= 0.0 or frozen_all_equal(list(a)) or frozen_all_equal(list(b)):
        return None
    r = math.fsum(x * y for x, y in zip(centred_a, centred_b)) / math.sqrt(spread_a * spread_b)
    # A float residue can carry |r| a hair past 1 on perfectly collinear samples.
    return max(-1.0, min(1.0, r))


def frozen_variance_components(runs: Sequence[Sequence[Sequence[float]]]) -> VarianceComponents | None:
    """Estimate one reading's within-case and between-case variance from earlier runs.

    Each run is its cases, each case its repeats' values. The within-case variance pools every repeated case's
    sample variance by its degrees of freedom. The between-case variance is estimated per run as the variance
    of its case means less the share of it the repeat noise explains (``within_case`` times the mean of
    ``1/k`` over its cases), floored at zero, and pooled over runs by ``cases − 1``. A run is one arm, so its
    case means vary only by case and by repeat noise; two arms are never pooled into one case's level.

    :param runs: Per run, per case, the values of that case's repeats.
    :return: The components, or ``None`` when fewer than two cases were repeated (no within-case spread can be
        told from case-to-case spread then) or no run carries two cases.
    """
    within_ss = 0.0
    within_df = 0
    repeated = 0
    for run in runs:
        for case in run:
            if len(case) >= 2:
                mean = math.fsum(case) / len(case)
                within_ss += math.fsum((value - mean) ** 2 for value in case)
                within_df += len(case) - 1
                repeated += 1
    if repeated < 2:
        return None
    within = within_ss / within_df
    between_weighted = 0.0
    between_df = 0
    n_cases = 0
    for run in runs:
        cases = [case for case in run if case]
        if len(cases) < 2:
            continue
        means = [math.fsum(case) / len(case) for case in cases]
        spread = frozen_sample_std(means) ** 2
        noise = within * math.fsum(1.0 / len(case) for case in cases) / len(cases)
        between_weighted += (len(cases) - 1) * max(0.0, spread - noise)
        between_df += len(cases) - 1
        n_cases += len(cases)
    if between_df == 0:
        return None
    return VarianceComponents(within, within_df, between_weighted / between_df, n_cases, repeated)


def frozen_paired_case_variance(
    pairs: Sequence[tuple[Sequence[Sequence[float]], Sequence[Sequence[float]]]], within_case: float
) -> tuple[float, int] | None:
    """The between-case variance of a paired difference: how much two arms disagree about the same case.

    Each pair is two earlier runs' repeats over the cases both ran, aligned by case. A case's difference of
    means varies by how differently the two arms find that case (what pairing does not cancel) and by both
    sides' repeat noise; the noise's share, ``within_case · (1/k_a + 1/k_b)`` averaged over the cases, is taken
    out of the differences' sample variance, floored at zero, and the pairs pooled by ``cases − 1``.

    :param pairs: Per pair of runs, ``(one run's cases, the other's)``, case-aligned, each case its repeats' values.
    :param within_case: The pooled within-case variance (:func:`frozen_variance_components`).
    :return: ``(variance, cases behind it)``, or ``None`` when no pair shares two cases.
    """
    weighted = 0.0
    df = 0
    n_cases = 0
    for left, right in pairs:
        aligned = [(a, b) for a, b in zip(left, right, strict=True) if a and b]
        if len(aligned) < 2:
            continue
        diffs = [math.fsum(b) / len(b) - math.fsum(a) / len(a) for a, b in aligned]
        noise = within_case * math.fsum(1.0 / len(a) + 1.0 / len(b) for a, b in aligned) / len(aligned)
        weighted += (len(aligned) - 1) * max(0.0, frozen_sample_std(diffs) ** 2 - noise)
        df += len(aligned) - 1
        n_cases += len(aligned)
    return None if df == 0 else (weighted / df, n_cases)
