"""Descriptive and two-sample statistics for eval reporting.

Dependency-free: the project carries no scientific stack (no numpy/scipy), and
pulling scipy's compiled binaries in for one t-test — feeding a single cell of a
comparison table — is not worth the deploy weight. So the Student-t
two-sided p-value is computed from the regularized incomplete beta function
(the standard closed form), implemented here in stdlib ``math`` and pinned by
tests against scipy-computed reference values.

:func:`standard_error_of_mean` serves the reporting layer's rule that no
aggregate is ever displayed as a bare point estimate: we already pay for k
repeats, and reporting only the mean discards what they bought.

Consumed by :func:`threetears.evals.analysis.reads.compare_two_runs` to attach
an effect size (Hedges' g), the p-value, and a significance flag to each
per-model composite delta. The p travels with the flag rather than being
consumed and dropped: a verdict a reader cannot check against the number it was
thresholded on is indistinguishable from one no test produced.
Composite scores are continuous per-case quality values in ``[0, 1]``
(see :func:`threetears.evals.kernel.scoring.compute_per_case_composites`). Samples are
*paired* by case when the two runs actually scored the same frozen
``test_case_id`` s (a paired t-test, far more powerful); when they scored
different cases — including two runs of one template whose case sets do not
intersect — they are two independent samples (Welch's statistic, read on Hsu's
conservative degrees of freedom; see :func:`composite_significance`).
The caller decides which, and the two effect sizes are not interchangeable:
paired yields Hedges' g_z over the difference SD, unpaired Hedges' g over the
pooled SD — each the textbook Cohen's d times Hedges' small-sample factor J,
because d itself overstates the effect by 77% at three cases.
"""

from __future__ import annotations

import functools
import math
import sys
from collections.abc import Callable, Collection, Hashable, Iterable, Iterator, Mapping, Sequence
from fractions import Fraction
from functools import lru_cache
from itertools import accumulate
from statistics import NormalDist
from types import MappingProxyType
from typing import Final, Literal, NamedTuple

from threetears.evals.kernel.seeded_draw import SeededDraw
from threetears.evals.kernel.surface import GuardrailDecision

# Two-sided p-value below which a composite delta is called significant.
SIGNIFICANCE_ALPHA = 0.05


def _sign_flip_p(n: int) -> float:
    """The exact two-sided sign-flip p of ``n`` paired differences all one nonzero amount: ``2 ** (1 - n)``.

    Under the null of exchangeable signs each of the ``2 ** n`` assignments is equally likely, and only the
    two all-one-sign ones are as extreme as the observed.
    """
    return min(1.0, 2.0 ** (1 - n))


#: The paired test the change classifier discloses, so a regression flag names the
#: statistics it rests on rather than presenting a bare verdict.
PAIRED_TEST_NAME = (
    "paired two-sided t-test on shared per-case values (where every difference is one amount, the bounded test by "
    "betting on the measure's declared range; with no range the evidence cannot tell the arms apart), "
    f"α={SIGNIFICANCE_ALPHA}"
)

# The test that runs when the two samples cannot be paired — no shared frozen
# case set, so the cases on each side are different questions. Named beside the
# paired one because a surface that discloses only "t-test" leaves a reader
# unable to tell a powerful within-case comparison from a weak between-case one,
# and that difference is most of what a small eval arm's verdict rests on.
UNPAIRED_TEST_NAME = (
    "Welch's unequal-variance two-sided t statistic on unpaired per-case values, read on Hsu's conservative "
    f"min(n_a, n_b) − 1 degrees of freedom, α={SIGNIFICANCE_ALPHA}"
)

#: The equivalence test the change classifier runs beside the paired test, named for
#: the same reason: an `equivalent` label names the statistics it rests on.
EQUIVALENCE_TEST_NAME = (
    "two one-sided paired tests (TOST) against ± the measure's declared margin, each a bounded test by betting on "
    "the measure's declared range, which holds α for any distribution on it at every n; a measure declaring no "
    f"range is not tested for equivalence, α={SIGNIFICANCE_ALPHA}"
)

#: Why a measure that declares a margin and no range is never tested for equivalence — the reason every surface
#: carrying the refusal states, naming the remedy first.
EQUIVALENCE_NEEDS_RANGE = (
    "declare value_range on this measure to test equivalence: it declares a margin and no range, and with no range "
    "no test of a mean holds its error rate (an unbounded value can hide a rare large move), so equivalence is "
    "untested and nothing here says the two are alike"
)


#: How many units in the last place of the largest operand two exact values may differ by and still be one amount when
#: the spread is decided: each float operand carries up to half a unit of rounding, a difference carries two such, and
#: a per-case mean taken with a correctly rounded sum (``math.fsum``) adds about one more. Far below any spread a
#: reading means: a spread of sixteen units is read as a spread.
_ROUNDING_ULPS: Final = 4


#: Why a move with no spread on a reading with no declared range is read ``not_separated``: no test of the mean can
#: call it. Names the remedy, as :data:`EQUIVALENCE_NEEDS_RANGE` does.
#:
#: **Stored, so never reworded.** A bundle stores this text (a comparison's ``not_separated_reason``, a guardrail
#: check's ``undecided_reason``) and its fingerprint and evidence digest read it: a new word here moves every stored
#: campaign carrying it, and a host regenerates its reports for a wording change. A page rewords it at render time
#: (:func:`~threetears.evals.analysis.report.words.reason_words`).
UNIFORM_MOVE_NEEDS_RANGE = (
    "declare value_range on this measure for a uniform move to be tested: every case moved by the same amount, and "
    "with no declared range no test of a mean can call that separated (the exact sign-flip test asks whether the "
    "move is symmetric about zero, not whether the mean moved, and an unbounded value can hide a rare large move the "
    "other way), so it is not separated and nothing here says the two are alike"
)

#: Why a move with no spread is not tested on its declared range: a value contradicts the range.
UNIFORM_MOVE_OUTSIDE_RANGE = (
    "every case moved by the same amount, and a value lies outside the declared range, so the range bounds nothing "
    "and no bounded test can read the move"
)


def equivalence_untested_reason(margin: float | None, value_range: tuple[float, float] | None) -> str | None:
    """Why :func:`paired_equivalence` refuses a measure's margin outright, or None when it does not.

    One derivation for every surface that carries the refusal beside its verdict. Only the missing range is named
    here: the per-sample refusals (too few pairs, a difference outside the range) are the test's own outcome.

    :param margin: The measure's declared margin, or None.
    :param value_range: The measure's declared inclusive bounds, or None.
    :return: :data:`EQUIVALENCE_NEEDS_RANGE` when a positive margin is declared with no range, else None.
    """
    return EQUIVALENCE_NEEDS_RANGE if margin is not None and margin > 0.0 and value_range is None else None


def _sample_std(values: list[float]) -> float:
    """Sample standard deviation (ddof=1); 0.0 for a constant/short sample."""
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    try:
        std = math.sqrt(sum([(v - mean) ** 2 for v in values]) / (n - 1))
    except OverflowError:
        std = math.inf
    if std == math.inf and all(map(math.isfinite, values)):
        centre = mean if math.isfinite(mean) else _scaled_mean(values)
        deviations = [v - centre for v in values]
        return _root_sum_of_squares(deviations, n - 1, what="standard deviation", values=values)
    return std


def _scaled_mean(values: Sequence[float]) -> float:
    """The mean of finite values whose plain sum passes the float range: summed divided by the largest magnitude, and
    multiplied back."""
    scale = max(map(abs, values))
    return scale * (math.fsum(v / scale for v in values) / len(values))


def _root_sum_of_squares(
    terms: Sequence[float],
    divisor: float,
    *,
    what: str,
    values: Iterable[float],
    weights: Sequence[float] | None = None,
) -> float:
    """``sqrt(Σ w·t² / divisor)`` for finite terms whose squares, or the sum of them, pass the float range.

    Read only where the plain form overflowed, so every result the plain form reads stays its own. Each term is divided
    by the largest magnitude among them, squared, weighted and summed, and the root is multiplied back by that
    magnitude: no square or sum then passes the range unless the root itself does.

    :param terms: The deviations (or standard deviations) squared.
    :param divisor: What the weighted sum of squares is divided by under the root.
    :param what: The quantity, named in the error.
    :param values: The values it is read on, whose range the error names.
    :param weights: One weight per term; each 1 when None.
    :raises ValueError: A term, or the root, is past the float range.
    """
    scale = max(map(abs, terms), default=0.0)
    if not math.isfinite(scale):
        raise _past_float_range(what, values)
    if scale == 0.0:
        return 0.0
    each = weights if weights is not None else [1.0] * len(terms)
    total = math.fsum(weight * (term / scale) ** 2 for weight, term in zip(each, terms, strict=True))
    root = scale * math.sqrt(total / divisor)
    if not math.isfinite(root):
        raise _past_float_range(what, values)
    return root


def _square(value: float, *, what: str, values: Iterable[float]) -> float:
    """``value ** 2``, or the error naming the values' range where the square is past the float range."""
    try:
        return value**2
    except OverflowError:
        raise _past_float_range(what, values) from None


def _past_float_range(what: str, values: Iterable[float]) -> ValueError:
    """The error for a spread no float holds, naming the range of the values it was read on and the remedy."""
    seen = list(values)
    return ValueError(
        f"the {what} of values from {min(seen)!r} to {max(seen)!r} is past the float range (magnitudes up to "
        f"{sys.float_info.max!r}): read the measure in a larger unit"
    )


def standard_error_of_mean(values: list[float]) -> float | None:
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
    return _sample_std([float(v) for v in values]) / math.sqrt(n)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued-fraction expansion for the incomplete beta (Lentz's method)."""
    max_iter = 300
    eps = 3.0e-16
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        step = d * c
        h *= step
        if abs(step - 1.0) < eps:
            break
    return h


def _betai(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function ``I_x(a, b)`` for ``0 <= x <= 1``."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_beta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(ln_beta + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _student_t_two_sided_p(t: float, df: float) -> float:
    """Two-tailed p-value for t-statistic ``t`` on ``df`` degrees of freedom.

    Uses the closed form ``P(|T| > |t|) = I_{df/(df+t^2)}(df/2, 1/2)``.
    """
    if df <= 0.0:
        return float("nan")
    return _betai(0.5 * df, 0.5, df / (df + t * t))


@lru_cache(maxsize=1024)
def t_critical_two_sided(confidence: float, df: float) -> float:
    """The two-sided t multiplier for a confidence level on ``df`` degrees of freedom.

    The inverse of :func:`_student_t_two_sided_p`, found by bisection rather than by a
    closed form — the forward function is already exact here, and a table of critical
    values would be a second source of truth that could drift from it.

    Cached: the bisection costs a few hundred incomplete-beta evaluations, and every interval an
    analysis states asks it again for one of a handful of ``(confidence, df)`` pairs.

    Why this exists rather than a fixed 1.96: the normal multiplier is the large-sample
    limit, and the samples an eval arm produces are routinely small. At df=2 (three
    observations) the true 95% multiplier is ~4.30, so quoting 1.96 would publish an
    interval less than half its honest width and label it "95%" — an overconfident interval
    is worse than a wide one, because it reads as precision that was measured.

    :param confidence: Central mass the interval should cover, e.g. ``0.95``.
    :param df: Degrees of freedom (``n - 1``); must be positive.
    :return: The multiplier ``t`` such that ``P(|T| <= t) == confidence``.
    :raises ValueError: If ``df`` is not positive or ``confidence`` is not in ``(0, 1)``.
    """
    if df <= 0.0:
        raise ValueError(f"df must be positive, got {df}")
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")

    target_p = 1.0 - confidence
    low, high = 0.0, 1000.0
    # 200 halvings drive the bracket far below any precision a report renders; the
    # function is monotone decreasing in t, so the bracket is always valid.
    for _ in range(200):
        mid = 0.5 * (low + high)
        if _student_t_two_sided_p(mid, df) > target_p:
            low = mid
        else:
            high = mid
    return 0.5 * (low + high)


#: The coverage of every interval the analysis engine reports on a mean — a measure's or a judged
#: dimension's. One level, owned here beside the one function that computes the width at it, because
#: the width and the label are decided together or not at all: an interval computed at one level and
#: captioned with another is a wrong statement that reads as a precise one. Two intervals drawn side by
#: side are always comparable because they were computed here.
INTERVAL_LEVEL = 0.95


@functools.lru_cache(maxsize=1024)
def _cached_t_critical(confidence: float, df: int) -> float:
    return t_critical_two_sided(confidence, df)


def _t_multiplier(df: int) -> float:
    """The two-sided t multiplier at :data:`INTERVAL_LEVEL` on ``df`` degrees of freedom.

    Cached on the level and df: the bisection behind :func:`t_critical_two_sided` costs a few hundred
    incomplete-beta evaluations, and every reading in a bundle asks again at one of a handful of case
    counts. The level is read at call time, so the width always follows the declared level.
    """
    return _cached_t_critical(INTERVAL_LEVEL, df)


def ci_half_width(sem: float, n_cases: int) -> float | None:
    """Half-width of the reported interval on a mean at :data:`INTERVAL_LEVEL`: the t multiplier times the SEM.

    Returns ``None`` rather than 0.0 below two cases, taking the same position
    :func:`standard_error_of_mean` already takes: the spread is *unestimable* there, not zero. A 0.0
    would render as a zero-width 95% interval — a point estimate wearing a confidence label, which is
    the strongest possible claim made from the least possible evidence.

    The multiplier is t, not a fixed 1.96: an arm can be three cases, where the honest 95%
    multiplier is ~4.30, and quoting the large-sample constant would publish an interval at under half
    its true width while labelling it "95%".

    :param sem: The standard error of the mean — over cases (:func:`clustered_standard_error`) when an
        observation can repeat a case.
    :param n_cases: Independent cases behind it (``n_cases - 1`` degrees of freedom). Where every case was
        observed once that is the observation count; where cases repeat, it is the case count, never
        the observations — counting k repeats as k draws is what narrows an interval below its truth.
    :return: The half-width, or ``None`` where no interval is estimable.
    """
    if n_cases < 2:
        return None
    return _t_multiplier(n_cases - 1) * sem


def _wilson_bounds(rate: float, n: float, critical: float) -> tuple[float, float]:
    """The Wilson score bounds on ``rate`` over ``n`` (possibly an effective n) at multiplier ``critical``.

    The bounds are pinned to contain the rate; see :func:`wilson_interval` for why.
    """
    denominator = 1 + critical * critical / n
    centre = (rate + critical * critical / (2 * n)) / denominator
    half = critical * math.sqrt(rate * (1 - rate) / n + critical * critical / (4 * n * n)) / denominator
    return min(rate, max(0.0, centre - half)), max(rate, min(1.0, centre + half))


def wilson_interval(n_true: int, n: int) -> tuple[float, float] | None:
    """The Wilson score interval on a proportion at :data:`INTERVAL_LEVEL` over ``n`` independent trials.

    Wilson rather than the normal approximation because a boolean measure's rate sits at 0 or 1
    exactly when it is most interesting (every encounter on target, none), where the normal interval
    collapses to a zero-width point and reads as certainty from three observations. Wilson stays
    inside [0, 1] and keeps a width at the ends.

    The trials must be independent: one per case. A reading whose observations can repeat a case takes
    :func:`proportion_interval`, which is this interval wherever every case was observed once.

    :param n_true: Observations that held.
    :param n: Observations.


    The interval always contains the rate, exactly. Algebraically the Wilson bound at a rate of 1 is
    1 and at a rate of 0 is 0, but ``centre ± half`` reaches them through cancelling floating-point
    terms and lands a hair to either side — 4 of 4 gave an upper bound of ``0.9999999999999999``. An
    interval that misses its own estimate by one ulp is refused by every surface that draws it
    (the report's :class:`~threetears.evals.analysis.report.model.IntervalRow` among them), so the bounds are pinned
    to contain the rate rather than every consumer tolerating the noise.

    :return: ``(low, high)``, or ``None`` with no observations — there is no rate to bound.
    :raises ValueError: ``n_true`` is negative or above ``n``.
    """
    if not 0 <= n_true <= n:
        raise ValueError(f"a proportion needs 0 <= n_true <= n; got n_true={n_true}, n={n}")
    if n == 0:
        return None
    z = NormalDist().inv_cdf(1 - (1 - INTERVAL_LEVEL) / 2)
    return _wilson_bounds(n_true / n, n, z)


def exact_rate_interval(n_true: int, n: int) -> tuple[float, float] | None:
    """The exact (Clopper-Pearson) interval at :data:`INTERVAL_LEVEL` on a proportion over ``n`` independent trials.

    Each bound is the rate at which the count seen sits at the edge of a two-sided test: the lower is the
    ``(1 - level) / 2`` quantile of a Beta(``n_true``, ``n - n_true + 1``), the upper the ``(1 + level) / 2``
    quantile of a Beta(``n_true + 1``, ``n - n_true``), with 0 and 1 where the count is none or all. It covers the
    true rate at least ``level`` of the time at every ``n`` and every rate (its coverage never falls below nominal,
    which Wilson's does on a few trials near 0 or 1), at the price of some width: 0 of 2 reads ``[0, 0.84]`` where
    Wilson reads ``[0, 0.66]``. A judge's catch rate on a blind read is a count of a few failures, which is where
    that matters; ``tests/test_simulated_blind_read.py`` checks the coverage by seeded simulation.

    That coverage holds for independent trials alone. Several answers on one case (a pair's two outputs, several
    readers) are not, so over them the interval is narrower than its level says: a caller stating one says so.

    :param n_true: Trials that held.
    :param n: Trials.
    :return: ``(low, high)``, containing ``n_true / n``; ``None`` with no trials.
    :raises ValueError: ``n_true`` is negative or above ``n``.
    """
    if not 0 <= n_true <= n:
        raise ValueError(f"a proportion needs 0 <= n_true <= n; got n_true={n_true}, n={n}")
    if n == 0:
        return None
    tail = (1 - INTERVAL_LEVEL) / 2
    rate = n_true / n
    low = 0.0 if n_true == 0 else _beta_quantile(tail, n_true, n - n_true + 1)
    high = 1.0 if n_true == n else _beta_quantile(1 - tail, n_true + 1, n - n_true)
    return min(rate, low), max(rate, high)


def pooled_rate_interval(passed: int, trials: int, *, cases: int) -> tuple[float, float] | None:
    """The Wilson score interval at :data:`INTERVAL_LEVEL` on ``passed`` of ``trials``, with the cases as the
    independent draws: the rate is the trials', the effective size the cases'.

    For a pass rate known only as its count over trials that may repeat a case. Repeats of a case are not independent
    draws, so the interval is read on as many observations as there are cases, never more: wider than the trials
    would give where repeats differ, :func:`wilson_interval` exactly where each case ran once.

    :param passed: Trials that passed.
    :param trials: Trials.
    :param cases: Distinct cases the trials ran.
    :return: ``(low, high)`` containing ``passed / trials``, or ``None`` with no trials or fewer than two cases.
    :raises ValueError: ``passed`` is negative or above ``trials``, or ``cases`` is above ``trials``.
    """
    if not 0 <= passed <= trials:
        raise ValueError(f"a pass rate needs 0 <= passed <= trials; got passed={passed}, trials={trials}")
    if cases > trials:
        raise ValueError(f"a case runs at least one trial; got cases={cases}, trials={trials}")
    if trials == 0 or cases < 2:
        return None
    z = NormalDist().inv_cdf(1 - (1 - INTERVAL_LEVEL) / 2)
    return _wilson_bounds(passed / trials, cases, z)


def _require_aligned(values: Sequence[object], cases: Sequence[Hashable]) -> None:
    if len(values) != len(cases):
        raise ValueError(f"every observation needs its case; got {len(values)} observations and {len(cases)} cases")


def clustered_standard_error(values: Sequence[float], cases: Sequence[Hashable]) -> float | None:
    """Standard error of the mean of observations that come in cases — the cluster-robust form.

    Repeats of one case share everything about the case, so they are not independent draws, and the
    plain SEM over them is too small by about the square root of the repeats when cases differ more
    than repeats do. This is Miller's cluster-robust standard error ("Adding Error Bars to Evals",
    2024) with the ``G / (G - 1)`` small-sample factor over ``G`` cases:
    ``sqrt(G / (G - 1) * Σ_g (Σ_i (y_gi - ȳ))²) / N``. It is the SE of the mean every reading reports — the
    mean over the observations — and it is read on ``G - 1`` degrees of freedom.

    It reduces to the forms a reader already knows. With every case observed once it is
    :func:`standard_error_of_mean` (and returns exactly that). With every case observed the same number
    of times it equals the SEM of the case means, the statistic a comparison between arms runs on.

    :param values: The observations.
    :param cases: Each observation's case, aligned with ``values``.
    :return: The standard error, or ``None`` below two cases: one case has no between-case spread to
        estimate, however often it was repeated, and its repeats say nothing about another case.
    :raises ValueError: ``values`` and ``cases`` differ in length.
    """
    _require_aligned(values, cases)
    n = len(values)
    distinct = set(cases)
    if len(distinct) == n:
        return standard_error_of_mean([float(value) for value in values])
    groups = len(distinct)
    if groups < 2:
        return None
    mean = sum(values) / n
    residual_by_case: dict[Hashable, float] = {}
    for value, case in zip(values, cases):
        residual_by_case[case] = residual_by_case.get(case, 0.0) + (value - mean)
    se = math.sqrt(groups / (groups - 1) * sum(r * r for r in residual_by_case.values())) / n
    if se == math.inf and all(map(math.isfinite, values)):
        centre = mean if math.isfinite(mean) else _scaled_mean([float(value) for value in values])
        scaled_residuals: dict[Hashable, float] = {}
        for value, case in zip(values, cases):
            scaled_residuals[case] = scaled_residuals.get(case, 0.0) + (value - centre)
        residuals = list(scaled_residuals.values())
        return _root_sum_of_squares(residuals, (groups - 1) / groups, what="standard error", values=values) / n
    return se


#: The fewest independent cases a chart draws an interval band from (#677).
#:
#: A t interval over 2-4 cases is wide and unstable: its multiplier is 12.7 at 2 cases, 4.3 at 3 and 3.2
#: at 4, against 2.8 at 5 and 1.96 in the limit, and the standard error it multiplies is itself estimated
#: from as few values. Drawn as a band it suggests a precision the data does not have, so below this floor
#: a chart draws each case's value instead (:func:`case_means`) and says why there is no band. The
#: interval is still computed and stated in the tables; only the drawn band is withheld.
SMALL_N_BAND_FLOOR: Final = 5


def case_means(values: Sequence[float], cases: Sequence[Hashable]) -> list[float]:
    """Each case's mean over its observations, in ascending order — what a small-n chart draws as points.

    A case's repeats are one independent draw, so a chart showing the draws shows one value per case:
    the mean of that case's observations (the observation itself where the case ran once). Sorted by value,
    because a point carries no case identity on the chart, and an order that depended on case ids would
    move a stored document's bytes without moving anything a reader sees.

    :param values: The observations.
    :param cases: Each observation's case, aligned with ``values``.
    :return: One mean per distinct case, ascending.
    :raises ValueError: ``values`` and ``cases`` differ in length.
    """
    _require_aligned(values, cases)
    totals: dict[Hashable, list[float]] = {}
    for value, case in zip(values, cases):
        totals.setdefault(case, []).append(float(value))
    return sorted(math.fsum(group) / len(group) for group in totals.values())


def small_sample_case_means(values: Sequence[float], cases: Sequence[Hashable]) -> list[float] | None:
    """:func:`case_means` where a chart will need them, else ``None``.

    Recorded beside a summary only below :data:`SMALL_N_BAND_FLOOR` cases, where a chart draws points
    instead of a band; at or above it the band is drawn and per-case values would only grow the bundle.

    :param values: The observations.
    :param cases: Each observation's case, aligned with ``values``.
    :return: The per-case means when there are 1 to ``SMALL_N_BAND_FLOOR - 1`` distinct cases, else ``None``.
    """
    if not 0 < len(set(cases)) < SMALL_N_BAND_FLOOR:
        return None
    return case_means(values, cases)


def proportion_interval(outcomes: Sequence[bool], cases: Sequence[Hashable]) -> tuple[float, float] | None:
    """The interval on a rate at :data:`INTERVAL_LEVEL` over observations that come in cases.

    With every case observed once it is :func:`wilson_interval`, unchanged. Where cases repeat, it is
    the Wilson interval on the observed rate with the sample size replaced by the effective one — the
    observations divided by the design effect the clustering measured — and the normal multiplier by
    t on ``cases - 1`` degrees of freedom, because the spread is now estimated from the cases.
    Wilson's shape is kept for the reason it was chosen: a perfect rate keeps a width.

    **The design effect is estimated with two pseudo-cases added**, one that held on every repeat and
    one that held on none, each of the mean repeat depth — the case-level analogue of Agresti and
    Coull's two added successes and failures. A design effect read off a handful of minority outcomes
    is mostly noise: one miss among forty observations says nothing about whether misses cluster, and
    the raw estimate calls it unclustered and returns a narrow interval exactly when the cases seen
    were the easy ones. The pseudo-cases pull a thin estimate toward full clustering, give a perfect
    rate an effective size of about its case count without a special case, and matter less as cases
    are added. The effective size never exceeds the observations: clustering never adds information.

    In simulation over 2 to 15 cases at 2 to 5 repeats, with case rates spread from mostly-shared to
    all-or-nothing, it covered the true rate at least 95% of the time in every configuration, where
    the Wilson interval over observations covered as little as 67%
    (``tests/test_sim_reading_intervals.py``).

    :param outcomes: Each observation's outcome.
    :param cases: Each observation's case, aligned with ``outcomes``.
    :return: ``(low, high)``; ``None`` with no observations, or when the observations repeat a single case —
        one case has no between-case spread to estimate.
    :raises ValueError: ``outcomes`` and ``cases`` differ in length.
    """
    _require_aligned(outcomes, cases)
    n = len(outcomes)
    n_true = sum(1 for outcome in outcomes if outcome)
    size_by_case: dict[Hashable, int] = {}
    true_by_case: dict[Hashable, int] = {}
    for outcome, case in zip(outcomes, cases):
        size_by_case[case] = size_by_case.get(case, 0) + 1
        true_by_case[case] = true_by_case.get(case, 0) + (1 if outcome else 0)
    groups = len(size_by_case)
    if groups == n:
        return wilson_interval(n_true, n)
    if groups < 2:
        return None
    depth = n / groups
    held = [float(true_by_case[case]) for case in size_by_case] + [depth, 0.0]
    sizes = [float(size) for size in size_by_case.values()] + [depth, depth]
    total = n + 2 * depth
    smoothed = (n_true + depth) / total
    pooled_groups = groups + 2
    variance = (
        pooled_groups
        / (pooled_groups - 1)
        * sum((h - size * smoothed) ** 2 for h, size in zip(held, sizes))
        / (total * total)
    )
    effective_n = min(float(n), smoothed * (1 - smoothed) / variance)
    return _wilson_bounds(n_true / n, effective_n, _t_multiplier(groups - 1))


def _beta_quantile(p: float, a: float, b: float) -> float:
    """The ``p`` quantile of a Beta(a, b), by bisection on :func:`_betai` (monotone in ``x``)."""
    low, high = 0.0, 1.0
    for _ in range(64):
        middle = 0.5 * (low + high)
        if _betai(a, b, middle) < p:
            low = middle
        else:
            high = middle
    return 0.5 * (low + high)


def case_rate_interval(case_rates: Sequence[float], *, max_effective_n: float) -> tuple[float, float] | None:
    """The interval at :data:`INTERVAL_LEVEL` on the mean of per-case rates, each in ``[0, 1]``.

    For a reading that averages one estimate per case — pass^k's ``C(c, k) / C(n, k)`` is the one this
    serves — where the cases are the independent draws and each case's own estimate is noisy. It takes
    :func:`proportion_interval`'s route to an effective sample size, and with it that function's guard:
    the spread of the case rates is read with two pseudo-cases added, one at 1 and one at 0, so a handful
    of identical cases (every one passing) is not read as no spread at all, and the effective size is
    ``s̃ (1 − s̃) / Var̃``, never more than ``max_effective_n``.

    **The bounds are Clopper–Pearson's on that effective size**, not Wilson's, at the tail mass the
    t multiplier on ``cases − 1`` degrees of freedom leaves on each side. Wilson's shape covered as little as
    87% of the time in simulation where the truth sat near 0 or 1 at 8–15 cases; Clopper–Pearson's held at
    least 96% over 2–15 cases, depth 1–5 and case rates from all-alike to all-or-nothing, for about a tenth
    more width (``tests/test_simulated_frontier.py`` checks it on the engine).

    :param case_rates: One estimate per case, each in ``[0, 1]``.
    :param max_effective_n: The most information the cases can carry — for pass^k, the scored attempts at the
        qualifying cases over ``k``: the number of separate ``k``-attempt runs they contain.
    :return: ``(low, high)`` containing the mean of ``case_rates``, or ``None`` below two cases, where there is
        no between-case spread to estimate.
    :raises ValueError: A rate is outside ``[0, 1]``.
    """
    stray = [rate for rate in case_rates if not 0.0 <= rate <= 1.0]
    if stray:
        raise ValueError(f"case rates must lie in [0, 1]; got {stray}")
    cases = len(case_rates)
    if cases < 2:
        return None
    rate = math.fsum(case_rates) / cases
    padded = [float(value) for value in case_rates] + [1.0, 0.0]
    smoothed = math.fsum(padded) / len(padded)
    variance = math.fsum((value - smoothed) ** 2 for value in padded) / ((len(padded) - 1) * len(padded))
    effective_n = max(1.0, min(max_effective_n, smoothed * (1.0 - smoothed) / variance))
    tail = 1.0 - NormalDist().cdf(_t_multiplier(cases - 1))
    held = rate * effective_n
    low = 0.0 if held <= 0.0 else _beta_quantile(tail, held, effective_n - held + 1.0)
    high = 1.0 if held >= effective_n else _beta_quantile(1.0 - tail, held + 1.0, effective_n - held)
    return min(rate, low), max(rate, high)


def mean_interval(
    mean: float,
    sem: float,
    n_cases: int,
    *,
    value_range: tuple[float, float] | None = None,
    floor: float | None = None,
) -> tuple[float, float] | None:
    """The interval on a mean at :data:`INTERVAL_LEVEL`, kept inside the scale the measure is declared on.

    ``mean ± t·sem`` (:func:`ci_half_width`), clipped to ``value_range`` when one is declared. The
    symmetric t interval knows nothing of a bound, so a mean near the top of a bounded scale got an
    upper bound past it — a 0.8 accuracy over ten observations read ``[0.498, 1.102]``, a share above
    all of them. The scale is a fact about every value the mean could take, so no part of the
    interval beyond it is a value the mean could have. A measure bounded below only — a time, a spend, a
    count (``MetricDescriptor.nonnegative``) — is clipped at ``floor`` the same way: a cost interval read
    ``[-0.0002991, 0.000801]`` dollars before it, a spend no arm can have. Only an interval on a mean is
    clipped; one on a difference of two means never is, since a difference can fall either way.

    :param mean: The point estimate.
    :param sem: Its standard error — :func:`clustered_standard_error` where observations can repeat a case.
    :param n_cases: Independent cases behind it; see :func:`ci_half_width`.
    :param value_range: The measure's declared inclusive bounds, or None when it declares none.
    :param floor: The lowest value the measure can take where it declares no range
        (``MetricDescriptor.interval_floor``), or None when nothing bounds it below.
    :return: ``(low, high)``, or ``None`` below two cases, where no interval is estimable.
    """
    half = ci_half_width(sem, n_cases)
    if half is None:
        return None
    low, high = mean - half, mean + half
    if value_range is not None:
        bottom, top = value_range
        low, high = max(bottom, low), min(top, high)
    elif floor is not None:
        low = max(floor, low)
    return low, high


#: How closely a log-scale bound's quantile is solved: four float steps.
_QUANTILE_TOLERANCE: Final = 4.0 * sys.float_info.epsilon

#: The largest ``x`` whose ``exp(x)`` is a finite float.
_LARGEST_EXPONENT: Final = math.log(sys.float_info.max)


def _log_scale_mean_bounds(positives: Sequence[float], level: float) -> tuple[float, float] | None:
    """Bounds at ``level`` on the mean of positive, right-skewed values, read on the log scale.

    The mean of a lognormal is ``exp(μ + σ²/2)``. The bounds are the quantiles of that quantity under the law
    :func:`lognormal_sum_prediction_band` reads a cost by, with ``μ`` and ``σ`` unknown (the reference prior,
    ``1/σ``): the spread's uncertainty is its chi-square law on ``n − 1`` degrees of freedom and the mean's is
    normal given the spread. It is Krishnamoorthy and Mathew's generalized confidence interval (2003). The
    closed-form alternative (Cox's, on a t multiplier) covered 92–94% at log-SD 1.5 on 5 to 20 values; this one
    held 95%.

    :return: ``(low, high)``, or ``None`` below two values; equal values give a band of no width at their value.
    """
    n = len(positives)
    if n < 2:
        return None
    if min(positives) == max(positives):
        return positives[0], positives[0]
    logs = [math.log(value) for value in positives]
    centre = math.fsum(logs) / n
    spread = math.fsum((value - centre) ** 2 for value in logs) / (n - 1)
    if spread == 0.0:
        # Unequal values whose logs are equal (see :func:`lognormal_sum_prediction_band`).
        return min(positives), max(positives)
    df = n - 1
    components = []
    for node in _chi_square_nodes(df):
        variance = df * spread / node
        components.append((centre + 0.5 * variance, math.sqrt(variance / n)))
    tail = 0.5 * (1.0 - level)
    # Solved to the last few bits, not the band's 1e-12: these ends are a bundle's figures, which fingerprint at twelve
    # significant figures, and an end is the exponential of the quantile, so an error in the quantile is the same
    # relative error in the end. Two builds whose C maths differ in the last bit must round to one figure.
    low = _normal_mixture_quantile(components, tail, tolerance=_QUANTILE_TOLERANCE)
    high = _normal_mixture_quantile(components, 1.0 - tail, tolerance=_QUANTILE_TOLERANCE)
    # A spread of hundreds of log units (1e-300 beside 1) puts the upper end past a float; it stops at the largest
    # one rather than raising, and the lower end underflows to zero by itself.
    return math.exp(min(low, _LARGEST_EXPONENT)), math.exp(min(high, _LARGEST_EXPONENT))


#: Why a spend or a time with a standard error states no interval, and what would give one: the sentence every
#: surface that meets one says (a bar proposal's refusal, a reading's cell, an evidence row's dispersion), through
#: :func:`interval_withheld`.
SKEWED_INTERVAL_WITHHELD: Final = (
    f"no interval: a spend or a time states one from {SMALL_N_BAND_FLOOR} cases above zero, and this has fewer"
)


def _floored_mean_interval(
    values: Sequence[float], *, cases: Sequence[Hashable], floor: float = 0.0
) -> tuple[float, float] | None:
    """The interval at :data:`INTERVAL_LEVEL` on the mean of a spend or a time: bounded below only, and skewed.

    Such a measure is right-skewed: a few long conversations cost several times the median. The symmetric t
    interval, clipped at the floor, is labelled 95% and is not: on lognormal case costs at log-SD 1.0 it covered the
    true mean 83% of the time at 10 cases and 91% at 50, and 72% at 10 cases at log-SD 1.5, because the cases that
    would have pulled the mean and its standard error up are the ones a small sample usually lacks.

    **The interval is the union of two**, each over the cases (a case's repeats are one draw, so each case
    contributes the mean of its observations above the floor):

    - the clipped t interval on the :func:`clustered_standard_error` (:func:`mean_interval`), which is right on
      symmetric values at any count, and on any values of finite variance only once the cases are many (100 were
      not enough where one case in twenty cost 50 times the rest);
    - the log-scale interval (:func:`_log_scale_mean_bounds`), which is right on lognormal values at the counts
      an eval has.

    A union covers at least as often as either part, so it holds its level where either does. Over 5 to 50 cases
    it covered at least 96% on lognormal values up to log-SD 1.5, on gamma and exponential values, on normal ones,
    and on cases repeated three times. **Those shapes are all it is checked on.** The log-scale interval bounds
    ``exp(mean of logs + variance of logs / 2)``, which is the mean only of a lognormal; where a few cases are many
    times dearer than the rest it sits below the mean and the union is the t interval, with the t interval's
    coverage: 36%, 63% and 86% at 5, 10 and 30 cases where one case in ten costs 30 times the rest (``tests/test_simulated_floored_mean.py`` checks it on the engine). The
    price is width. Against the t interval's, the median width was about 1.4 times at log-SD 0.5 on 10 cases, 2.7
    times at log-SD 1.0 and 10 times at log-SD 1.5, where the t interval's narrowness was the error; at 50 cases,
    1.1, 1.3 and 1.8 times.

    **Below five cases above the floor there is no interval** (:data:`SMALL_N_BAND_FLOOR`). Two to four values
    say almost nothing about how far a skewed measure's tail reaches, and bounds that hold their level say so in
    numbers nobody can use: at three cases at log-SD 1.0 the median interval was several hundred thousand times
    as wide as the t interval, whose 84% coverage there was the alternative. The mean is still stated.

    **Cases at the floor** (a cached call that cost nothing) cannot be read on the log scale. The mean is then
    the share of cases above the floor times their mean, and each factor is bounded at half the tail mass:
    Clopper–Pearson on the share, the log-scale bounds on the cases above the floor, their product united with the
    t interval. **Every case at the floor states no interval**, like any sample with under five above it: a
    ``[0, 0]`` at 95% says a free call is never followed by a paid one, and with four cases in five free a third of
    5-case samples are all free. Cases all equal ABOVE the floor keep an interval of no width, as any equal values
    do; that is a limit, not a claim (``docs/open-problems.md``).

    **What it does not hold.** No interval on the mean of an unbounded measure holds its level for every
    distribution at a fixed count: where the cost is dominated by rare large cases the sample may not contain (an
    agent that occasionally loops), it covers as the t interval does, far under its level. And the log scale reads a case far BELOW the rest as spread, so one near-free case widens
    the upper end well past what the mean could reach; it errs wide, never narrow
    (``docs/open-problems.md``, "An interval on a mean cost").

    A value below the floor is a host's defect (the bundle names it); the log scale cannot read it, and the
    clipped t interval stands alone there.

    :param values: The observations.
    :param cases: Each observation's case, aligned with ``values``.
    :param floor: The lowest value the measure can take (``MetricDescriptor.interval_floor``).
    :return: ``(low, high)`` containing the mean of ``values``, or ``None`` below two cases, or where fewer than
        :data:`SMALL_N_BAND_FLOOR` cases sit above the floor, unless every case is equal above it
        (:data:`SKEWED_INTERVAL_WITHHELD` is the reason a surface gives).
    :raises ValueError: ``values`` and ``cases`` differ in length.
    """
    _require_aligned(values, cases)
    sem = clustered_standard_error(values, cases)
    if sem is None:
        return None
    mean = sum(values) / len(values)
    groups = len(set(cases))
    symmetric = mean_interval(mean, sem, groups, floor=floor)
    if symmetric is None or any(value < floor for value in values):
        return symmetric
    sums: dict[Hashable, float] = {}
    counts: dict[Hashable, int] = {}
    for value, case in zip(values, cases):
        sums[case] = sums.get(case, 0.0) + (value - floor)
        counts[case] = counts.get(case, 0) + 1
    above = [sums[case] / counts[case] for case in sums if sums[case] > 0.0]
    if len(above) == groups and min(above) == max(above):
        return symmetric
    if len(above) < SMALL_N_BAND_FLOOR:
        return None
    at_floor = groups - len(above)
    tail = (1.0 - INTERVAL_LEVEL) / 2.0
    if at_floor == 0:
        skewed = _log_scale_mean_bounds(above, INTERVAL_LEVEL)
        share_low = share_high = 1.0
    else:
        skewed = _log_scale_mean_bounds(above, 1.0 - tail)
        share_low = _beta_quantile(tail / 2.0, len(above), at_floor + 1.0)
        share_high = _beta_quantile(1.0 - tail / 2.0, len(above) + 1.0, at_floor)
    assert skewed is not None, "at least five values were passed"
    low = min(symmetric[0], floor + share_low * skewed[0])
    high = max(symmetric[1], floor + share_high * skewed[1])
    return low, high


#: Why a measure whose every case read zero states no interval: the sentence every surface that meets one says.
_ALL_ZERO_INTERVAL_WITHHELD: Final = (
    "no interval: every case read zero, so nothing shows how far above it a case can be"
)


def interval_withheld(sem: float) -> str:
    """Why a mean that has a standard error states no interval, in the one sentence every surface prints.

    Two readings withhold one, and the standard error says which. It is exactly zero only where every case read zero
    (:data:`_ALL_ZERO_INTERVAL_WITHHELD`): equal values above zero keep an interval of no width, so no spread and no
    interval together mean every case sat at the floor. Any other is a spend or a time with under five cases above
    zero (:data:`SKEWED_INTERVAL_WITHHELD`), the only reading with a spread that states none.

    :param sem: The mean's standard error over its cases (:func:`clustered_standard_error`).
    :return: The reason, with no closing stop.
    """
    return _ALL_ZERO_INTERVAL_WITHHELD if sem == 0.0 else SKEWED_INTERVAL_WITHHELD


def _count_mean_interval(mean: float, sem: float, n_cases: int, *, floor: float) -> tuple[float, float] | None:
    """The interval at :data:`INTERVAL_LEVEL` on the mean of a count: bounded below only, its spread growing with its
    mean (#1183).

    A count (turns, calls, findings, tokens) is right-skewed, and the smaller its mean the more so. The symmetric t
    interval clipped at the floor, which a count stated until now, puts its error on the upper side: a sample that
    happens to hold few events has a small mean and a small standard error together. On Poisson counts at mean 0.1
    over 50 cases it covered 87% of the time; on over-dispersed counts (negative binomial, size 0.5) 82% to 90% from
    5 to 20 cases; and every sample of zeros stated ``[0, 0]``, which never holds a mean above zero (22% of 5-case
    samples at mean 0.3).

    **The lower end is the t interval's. The upper end is the score bound for a spread that grows with the mean**,
    which is to a count what :func:`wilson_interval` is to a rate: the values of the mean ``m`` at which the observed
    mean is within ``t`` standard errors, the standard error read at ``m`` and not at the sample's own mean,

        ``(mean − m)² ≤ t² · sem² · (m / mean)``,

    whose larger root is ``mean + k/2 + √(t²·sem² + k²/4)`` with ``k = t²·sem² / mean`` (both measured from the
    floor). The variance is taken in proportion to the mean, as a Poisson count's is and an over-dispersed one's
    about is, and its size is the sample's own (:func:`clustered_standard_error`, over the cases), so a count that
    varies little keeps an interval near the t interval's and repeats of a case are not counted as draws. The upper
    end is never below the t interval's.

    **Every case at the floor states no interval** (:data:`_ALL_ZERO_INTERVAL_WITHHELD`), as a spend's does. A run of
    zeros bounds how often a case is above zero and says nothing of how far above: an upper end would need to know
    that the measure counts whole events one at a time, which a measure does not declare.

    **What it holds, by seeded simulation** (``tests/test_simulated_count_mean.py``), counting an interval of no
    width as a miss: at least 95%, less the simulation's error, wherever it states one, from 5 to 50 cases, on
    Poisson counts from mean 0.1 to 10; on negative-binomial counts whose variance is up to six times their mean; on
    counts that are zero in seven cases of ten; on turns that are never zero; and on cases repeated three times that
    share their case's rate. Its median width was 1.02 to 1.5 times the t interval's at means of 1 and above, and
    up to 2.5 times at 5 cases of mean 0.3, where the t interval's narrowness was the error.

    **What it does not.** Counts whose variance is far above their mean (negative binomial at size 1 or 0.5, token
    counts as skewed as a spend at log-SD 1.0) are covered 88% to 96% from 5 to 50 cases, where the t interval
    covered 82% to 94%; a variance in proportion to the mean understates theirs. Where one case in ten holds thirty
    times the events of the rest it covers little better than the t interval does (about 55%, 65% and 88% at 5, 10
    and 20 cases): no interval on an unbounded mean holds its level against rare large cases a sample may not
    contain. Equal counts above zero keep an interval of no width, as any equal values do
    (``docs/open-problems.md``).

    A value below the floor is a host's defect (the bundle names it), and the clipped t interval stands alone there
    (:func:`observed_mean_interval`).

    :param mean: The point estimate.
    :param sem: Its standard error over the cases (:func:`clustered_standard_error`).
    :param n_cases: The independent cases behind it.
    :param floor: The lowest value the measure can take (``MetricDescriptor.interval_floor``).
    :return: ``(low, high)`` containing ``mean``; ``None`` below two cases, and where the mean is at the floor, which
        every observation then is.
    """
    symmetric = mean_interval(mean, sem, n_cases, floor=floor)
    if symmetric is None:
        return None
    above = mean - floor
    if above <= 0.0:
        return None
    half = _t_multiplier(n_cases - 1) * sem
    reach = half * (half / above)
    return symmetric[0], max(symmetric[1], mean + 0.5 * reach + math.hypot(half, 0.5 * reach))


def _ranged_mean_interval(
    mean: float, sem: float, n_cases: int, *, value_range: tuple[float, float], n_observations: int | None = None
) -> tuple[float, float] | None:
    """The interval at :data:`INTERVAL_LEVEL` on a mean on a declared range that is no yes/no rate: a 1-to-5 score,
    a share of a reply.

    Such a mean is lopsided wherever it sits near an end of its range, which is where a good arm's score sits. The
    symmetric t interval, clipped to the range, puts its error on the flattering side: a sample that happens to hold
    no bad case has a high mean and a small standard error together. On a score that is 5 unless a trial slips (8%
    of trials, to 1 to 4) it covered 71% at 5 cases of 6 tries, 86% at 20 and 92% at 50, where it states 95%, the
    truth below its lower end every time it missed; and an arm that scored 5 on every trial stated ``[5, 5]``.

    **It is Wilson's interval on the mean's place in its range, at the sample size its own spread implies**, united
    with the clipped t interval. With the mean at share ``m`` of the way up the range and the standard error ``s``
    in the same units, a yes/no rate at ``m`` would have that standard error over ``m (1 − m) / s²`` trials; the
    interval is :func:`wilson_interval`'s shape at that many, on the t multiplier at the cases less one. Its
    variance falls toward either end as a bounded mean's must, so the end away from the nearer bound reaches
    further, and a mean in the middle of its range reads as the t interval does.

    **Near an end the size is capped.** A mean near an end of its range is made of rare departures from the bound,
    and a sample that holds few of them shows less spread than there is. There the size is held to
    ``observations / (2m − 1)²``: the observations themselves at an end, where no observation says more than one
    yes/no trial does, rising to no cap at the middle of the range, where tight values are simply tight. With the
    cap the truth lay past the flattering end at most 3.6% of the time in the simulation below (stated 2.5%);
    without it, up to 5.3%.

    **Values with no spread read as a rate over the cases.** Cases that all scored alike say how often a case
    differs, at most, and nothing of how far: the size is then the cases themselves, so twenty cases at 5 of 5 read
    ``[4.3, 5]`` and five read ``[2.6, 5]``, never ``[5, 5]``. One case that differs brings the spread back; near an end
    the cap below keeps the two readings close (nineteen cases at 5 and one at 4 read ``[4.2, 5]``).

    **What it holds, by seeded simulation** (``tests/test_simulated_ranged_mean.py``), at 5 to 50 cases of 1 and 6
    tries: at least 95%, less the simulation's error, on scores near their ceiling (slipping on 8% or 20% of
    trials, fours among fives, one case in twenty scoring 1 to 3 among perfect ones), mid-scale, two-humped half
    and half, and on shares that are zero on most trials. Its width is the t interval's mid-scale; near the ceiling
    it is 1.1 to 1.4 times the t interval's at 20 cases of 6 tries, up to 2.5 times at 20 cases of one try, and
    several times at 5 cases, where the t interval's narrowness was the error.
    Between the two the cap still binds on tight values: field accuracies close together around 0.78 read 17 points wide
    where the t interval read 5, which errs toward saying less than the cases show.

    **What it does not.** Where a fifth of the cases are of another kind (a low hump) and each case ran several
    tries, it covers about 89% at 10 cases and 94% at 20: a tenth of 10-case samples hold no such case, and nothing
    in them says one exists. No interval read off a sample's own spread covers a kind of case the sample does not
    contain (``docs/open-problems.md``).

    :param mean: The point estimate, inside ``value_range``.
    :param sem: Its standard error over the cases (:func:`clustered_standard_error`).
    :param n_cases: The independent cases behind it.
    :param value_range: The measure's declared inclusive bounds.
    :param n_observations: The observations behind the mean, which cap the size near an end; None where a caller
        holds none, and no cap is applied.
    :return: ``(low, high)`` inside the range and containing ``mean``; ``None`` below two cases.
    """
    symmetric = mean_interval(mean, sem, n_cases, value_range=value_range)
    bottom, top = value_range
    span = top - bottom
    if symmetric is None or span <= 0.0 or not bottom <= mean <= top:
        return symmetric
    share = (mean - bottom) / span
    spread = sem / span
    if spread <= 0.0 or share <= 0.0 or share >= 1.0:
        size = float(n_cases)
    else:
        size = share * (1.0 - share) / (spread * spread)
        if n_observations is not None and share != 0.5:
            size = min(size, n_observations / (2.0 * share - 1.0) ** 2)
    low, high = _wilson_bounds(share, size, _t_multiplier(n_cases - 1))
    return min(symmetric[0], max(bottom, bottom + low * span)), max(symmetric[1], min(top, bottom + high * span))


def reading_mean_interval(
    mean: float,
    sem: float,
    n_cases: int,
    *,
    n_observations: int | None = None,
    value_range: tuple[float, float] | None = None,
    floor: float | None = None,
) -> tuple[float, float] | None:
    """The interval a reading states from its mean and its standard error, by what bounds the measure: the rule
    :func:`observed_mean_interval` applies to observations, for a surface that holds only the summary (a judged
    reading's mean, standard error and cases).

    A measure on a declared range takes :func:`_ranged_mean_interval`; one bounded below only, a count, takes
    :func:`_count_mean_interval`; one with no bound takes the t interval (:func:`mean_interval`). A spend or a time
    is not read here: its interval needs the cases' values (:func:`observed_mean_interval`, ``skewed``).

    :param mean: The point estimate.
    :param sem: Its standard error over the cases (:func:`clustered_standard_error`).
    :param n_cases: The independent cases behind it.
    :param n_observations: The observations behind it, read only on a declared range, where they cap the size near
        an end (:func:`_ranged_mean_interval`); None where a caller holds none.
    :param value_range: The measure's declared inclusive bounds, or None.
    :param floor: The measure's lower bound where it declares no range, or None.
    :return: ``(low, high)``; ``None`` below two cases, and for a count whose mean is at its floor
        (:func:`interval_withheld` is the reason a surface gives).
    """
    if value_range is not None:
        return _ranged_mean_interval(mean, sem, n_cases, value_range=value_range, n_observations=n_observations)
    if floor is not None:
        return _count_mean_interval(mean, sem, n_cases, floor=floor)
    return mean_interval(mean, sem, n_cases)


def observed_mean_interval(
    values: Sequence[float],
    *,
    cases: Sequence[Hashable],
    value_range: tuple[float, float] | None = None,
    floor: float | None = None,
    skewed: bool = False,
) -> tuple[float, float] | None:
    """The interval on the mean of a numeric measure's observations — the ONE rule every numeric summary takes.

    Observations that are each 0 or 1 on a measure declared on ``[0, 1]`` are trials, and their mean
    is a proportion: ``accuracy``, derived from each observation's ``match``, is exactly that. A
    proportion is bounded by :func:`proportion_interval`, the rule its boolean twin takes, so ``accuracy``
    and ``match`` over the same observations state one interval rather than two different ones — and
    a perfect score keeps a width instead of the t interval's zero-width point. A spend or a time
    (``skewed``) is bounded below only and right-skewed, and takes :func:`_floored_mean_interval`, which holds
    its level there. Every other measure is read from its mean and its :func:`clustered_standard_error` over its
    cases by :func:`reading_mean_interval`: any other measure bounded below only is a count (turns, calls, findings,
    tokens), whose upper end allows for a spread that grows with the mean (:func:`_count_mean_interval`); any other
    on a declared range (a 1-to-5 score, a share) takes Wilson's shape at the size its spread implies
    (:func:`_ranged_mean_interval`), so an arm at the top of its scale keeps a width; a measure with no bound
    takes the t interval (:func:`mean_interval`).

    :param values: The observations.
    :param cases: Each observation's case, aligned with ``values`` — required, because whether fifteen
        observations are fifteen cases or five cases three times is the difference between two
        interval widths, and nothing in the values says which.
    :param value_range: The measure's declared inclusive bounds, or None when it declares none.
    :param floor: The measure's lower bound where it declares no range (``MetricDescriptor.interval_floor``),
        or None; see :func:`mean_interval`.
    :param skewed: Whether the measure is a spend or a time: positive with a long right tail. Read only for a
        measure with a floor and no range.
    :return: ``(low, high)``, or ``None`` below two observations, where no interval is estimable — the
        position :func:`standard_error_of_mean` takes, held for a proportion too, so a numeric
        measure's interval appears and disappears at one n whatever its values — and ``None`` when the
        observations all repeat one case, which has no between-case spread to estimate. A ``skewed`` measure has
        none under five differing cases above its floor (:func:`_floored_mean_interval`), and no measure bounded
        below only has one where every observation is at its floor (:func:`interval_withheld` is the reason a
        surface gives for either).
    :raises ValueError: ``values`` and ``cases`` differ in length.
    """
    _require_aligned(values, cases)
    n = len(values)
    if n < 2:
        return None
    if value_range == (0.0, 1.0) and all(value in (0.0, 1.0) for value in values):
        return proportion_interval([value == 1.0 for value in values], cases)
    if skewed and value_range is None and floor is not None:
        return _floored_mean_interval(values, cases=cases, floor=floor)
    sem = clustered_standard_error(values, cases)
    if sem is None:
        return None
    mean, groups = sum(values) / n, len(set(cases))
    lowest = value_range[0] if value_range is not None else floor
    highest = value_range[1] if value_range is not None else None
    if any((lowest is not None and value < lowest) or (highest is not None and value > highest) for value in values):
        # A value outside what the measure declares is a host's defect (the bundle names it): no rule that reads the
        # bound applies, and the clipped t interval stands alone.
        return mean_interval(mean, sem, groups, value_range=value_range, floor=floor)
    return reading_mean_interval(mean, sem, groups, n_observations=n, value_range=value_range, floor=floor)


#: The share of an arm's trials whose loss is taken to be able to change a claim that no count bounds (a mean
#: cost, a score, a pass^k): more than one trial in twenty. A stand-in, and only for those claims: nothing says how
#: far a lost trial's cost or score could have sat, so no outcome can be given it. A claim about a rate is never
#: read by it. Its lost trials are counted as all failed and then all passed (:func:`lost_trials_could_flip`),
#: and a rate near its line turns on far fewer than one in twenty.
_LOST_SHARE_THAT_COULD_FLIP: Final = 0.05


def lost_trials_could_flip(
    lost: int,
    ran: int,
    *,
    passed: int | None = None,
    against: tuple[int, int, int] | None = None,
    line: float | None = None,
) -> bool:
    """Whether the trials an arm lost to the test setup could change the side a claim about it is on (#1180): the
    one rule every surface that weighs lost trials asks.

    **Where the claim is about a pass rate, the lost trials are given both outcomes.** Every lost trial is counted
    as failed, then every one as passed, and the claim's side is read at each end, as a floor reads its drop
    (:meth:`~threetears.evals.analysis.floors.RateReading.drop_bounds`):

    - against another arm (``against``: what it passed, ran and lost), the difference between the two rates, each
      arm's lost trials taken the way that hurts the claim and then the way that helps it. The side can change
      where the difference is not on one side of zero at both ends;
    - against a line (``line``: a bar's threshold as a share), the arm's rate at both ends. The side can change
      where the line lies between them.

    **Where no count bounds it** (``passed`` is None: the claim is about a mean cost, a score, a pass^k), a stated
    share stands in: the side could change where the arm lost more than :data:`_LOST_SHARE_THAT_COULD_FLIP` of the
    trials it ran. The same holds for the other arm of a contrast, which a caller asks about apart.

    A claim on an interval can also fail to hold for want of cases; that is the interval's to say. This rule is
    about the side of the point estimate alone, so one lost trial in nine hundred does not lead a page and a third
    of an arm's trials does.

    :param lost: The trials the arm lost.
    :param ran: The trials it ran, the lost ones among them.
    :param passed: The usable trials it passed, where the claim is about its pass rate; None otherwise.
    :param against: For a contrast of pass rates, the other arm's ``(passed, ran, lost)``.
    :param line: For a bar on a pass rate, the line as a share from 0 to 1.
    :return: True where the claim's side could change; False where neither arm lost a trial.
    :raises ValueError: A count is negative, an arm lost or passed more than it ran, or both ``against`` and ``line``
        are given.
    """
    theirs = against if against is not None else (0, 0, 0)
    for held_passed, held_ran, held_lost in ((passed or 0, ran, lost), theirs):
        if min(held_passed, held_ran, held_lost) < 0 or held_passed + held_lost > held_ran:
            raise ValueError(f"an arm passed {held_passed} and lost {held_lost} of the {held_ran} trials it ran")
    if against is not None and line is not None:
        raise ValueError("a claim is read against another arm or against a line, not both")
    if lost + theirs[2] == 0:
        return False
    if passed is None or (against is None and line is None):
        return ran == 0 or lost / ran > _LOST_SHARE_THAT_COULD_FLIP
    if ran == 0 or lost == ran:
        return True
    low, high = passed / ran, (passed + lost) / ran
    if against is None:
        assert line is not None, "a pass rate's claim names what it is read against"
        return (low >= line) != (high >= line)
    their_passed, their_ran, their_lost = against
    if their_ran == 0 or their_lost == their_ran:
        return True
    worst = low - (their_passed + their_lost) / their_ran
    best = high - their_passed / their_ran
    return not (worst > 0.0 and best > 0.0) and not (worst < 0.0 and best < 0.0)


#: The fewest human-labelled results a prediction-powered estimate is stated from (#598); below it the estimate
#: reads "not available" and only the judge-only figure stands.
#:
#: Ten, because the correction is estimated from the labelled results alone — its mean (the rectifier) and its
#: spread, which is most of the interval's width. A standard deviation estimated from ``n`` values is itself off by
#: about ``1 / sqrt(2 (n - 1))`` of its size: a quarter at ten, over a third at five. Below ten the interval's width
#: is a guess about its own width, and one unusual rating moves the rectifier by a tenth or more of the gap it
#: claims to close — a correction no more trustworthy than the bias it corrects. Half the calibration tier's floor
#: (:data:`~threetears.evals.kernel.evidence_tiers.CALIBRATION_MIN_RESULTS`) on purpose: the tier asks whether the
#: judge can be leaned on alone, while this estimate stays valid with a judge that cannot, so it needs only
#: enough labels to measure the judge's bias, not to clear an agreement bar.
PPI_MIN_LABELLED_RESULTS: Final = 10


class PredictionPoweredMean(NamedTuple):
    """A prediction-powered mean: the judge's mean over every observation, corrected by people's labels on some.

    :ivar mean: ``judge_mean + rectifier`` — the estimate of the mean people would have given every observation.
    :ivar judge_mean: The judge's mean over every observation, labelled or not.
    :ivar rectifier: The mean of ``human - judge`` over the labelled observations: the judge's bias, measured.
    :ivar sem: The estimate's cluster-robust standard error, or None below two labelled cases.
    :ivar interval: The interval at :data:`INTERVAL_LEVEL` on ``labelled cases - 1`` degrees of freedom, clipped to
        the declared range; None where ``sem`` is.
    """

    mean: float
    judge_mean: float
    rectifier: float
    sem: float | None
    interval: tuple[float, float] | None


def prediction_powered_mean(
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
    is (:func:`clustered_standard_error` read on t), so this one is read on the same footing beside them. The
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
    :func:`clustered_standard_error` of their scores read on the same cases.

    :param judge: The judge's score per observation.
    :param cases: Each observation's case, aligned with ``judge``.
    :param human: People's score per observation (a mean over raters where several rated it), or None where nobody
        did, aligned with ``judge`` and on its scale.
    :param value_range: The scale's inclusive bounds, which the interval is clipped to; the estimate itself is not,
        since clipping it would bias it.
    :return: The estimate, or None when no observation is labelled — there is nothing to combine.
    :raises ValueError: ``judge``, ``cases`` and ``human`` differ in length.
    """
    _require_aligned(judge, cases)
    _require_aligned(human, cases)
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
    try:
        sem = math.sqrt(labelled_cases / (labelled_cases - 1) * math.fsum(r * r for r in residual_by_case.values()))
    except OverflowError:
        sem = math.inf
    if sem == math.inf:
        scores = [float(score) for score in (*judge, *human) if score is not None]
        if all(map(math.isfinite, scores)):
            sem = _root_sum_of_squares(
                list(residual_by_case.values()),
                (labelled_cases - 1) / labelled_cases,
                what="standard error",
                values=scores,
            )
    mean = judge_mean + rectifier
    half = ci_half_width(sem, labelled_cases)
    assert half is not None  # two or more labelled cases
    low, high = mean - half, mean + half
    if value_range is not None:
        bottom, top = value_range
        # Clipped into the scale, and kept an interval when the estimate itself falls past an end.
        low, high = min(max(bottom, low), top), max(min(top, high), bottom)
    return PredictionPoweredMean(mean, judge_mean, rectifier, sem, (low, high))


#: How far below its own mean (above, where lower is better) an incumbent's bar is seeded, as a fraction of
#: the permissive half of its interval. ``√2 − 1``, derived rather than chosen: a candidate measured as the
#: incumbent was (same cases, same spread) misses a bar at ``T`` when its interval's near end falls past it,
#: so an unchanged one misses when its mean trails the incumbent's by more than ``h + c·h`` (``h`` the
#: half-width). The difference of two such means has standard error ``√2·SE``, and a one-sided test at the
#: interval's own ``(1 − level) / 2`` rejects past ``t·√2·SE = √2·h``; ``1 + c = √2`` makes the two one rule.
BAR_SEED_HALF_WIDTH_FRACTION: Final = math.sqrt(2.0) - 1.0


def bar_seed(mean: float, interval: tuple[float, float], *, higher_is_better: bool) -> float:
    """The threshold a measured incumbent proposes as its bar: its mean, less the share of its own noise it carries.

    "Never ship worse than what runs today" anchors the bar at the incumbent's mean. But that mean was
    measured, and a bar is then held fixed: read by :func:`interval_clears`, an unchanged incumbent re-measured
    misses a bar at its old mean whenever the new mean trails the old by more than the new interval's
    half-width — about 8% of the time at large n, past the 2.5% the interval promises, because the old mean's
    own error was never counted. The seed moves the bar
    :data:`BAR_SEED_HALF_WIDTH_FRACTION` of the incumbent's permissive half-width toward the permissive
    end, which is exactly what makes a miss of an unchanged incumbent measured on as many cases a one-sided
    test at the nominal 2.5%.

    The neighbouring choices fail it. At the mean, the unchanged incumbent misses up to 8% of the time. At
    the interval's permissive end the bar sits a whole half-width under today's mean, so at three cases a
    candidate 1.6σ worse than the incumbent is still shown to clear it about a fifth of the time.

    The calibration assumes the candidate is measured on about as many cases as the incumbent was, the
    usual shape of a bar read on campaigns over one case bank. Fewer cases make a miss rarer than nominal.
    Many more cases make it commoner, since the incumbent's own error, frozen into the bar, is then the
    larger share of the difference.

    :param mean: The incumbent's mean on the measure.
    :param interval: Its interval on that mean, as the summary states it (:func:`observed_mean_interval`).
    :param higher_is_better: The measure's declared direction.
    :return: The seed threshold.
    """
    low, high = interval
    if higher_is_better:
        return mean - BAR_SEED_HALF_WIDTH_FRACTION * (mean - low)
    return mean + BAR_SEED_HALF_WIDTH_FRACTION * (high - mean)


def interval_clears(
    interval: tuple[float, float], threshold: float, *, margin: float | None, higher_is_better: bool
) -> bool | None:
    """Whether a cell's interval clears a bar, misses it, or cannot tell — against the measure's declared margin.

    Three states, with the discipline of ``not_separated``: an absence of evidence is never a claim. The
    line is the threshold less the margin on the worse side — ``threshold − margin`` where higher is
    better, ``threshold + margin`` where lower is.

    - **True — cleared**: the whole interval lies on the good side of the line (at it counts). The cell
      is shown to be no worse than the bar by more than a shortfall too small to act on.
    - **False — missed**: the whole interval lies on the bad side. The cell is shown to fall short by
      more than that.
    - **None — undecided**: the interval straddles the line. The data cannot say which, and a wide
      interval on a handful of cases usually lands here. It is neither a pass nor a failure.

    :param interval: The cell's interval on the mean. A cell with none (fewer than two observations) is
        not passed here: it has no interval to read, which its caller states as such.
    :param threshold: The bar's threshold, in the measure's units.
    :param margin: The measure's declared margin (:attr:`MetricDescriptor.materiality_threshold`), in its
        units, or None when it declares none — the bar is then held at the threshold itself.
    :param higher_is_better: Which way clearing runs.
    :return: True when cleared, False when missed, None when undecided.
    """
    slack = margin or 0.0
    low, high = interval
    if higher_is_better:
        line = threshold - slack
        good, bad = low >= line, high < line
    else:
        line = threshold + slack
        good, bad = high <= line, low > line
    if good:
        return True
    if bad:
        return False
    return None


class KappaMoments(NamedTuple):
    """What Cohen's kappa is computed from, over one rater pair's items, under one disagreement cost.

    ``kappa = 1 - observed / expected``. The squared costs are what an interval on kappa reads: how
    spread out a disagreement is, as well as how often one happens (:mod:`threetears.evals.analysis.agreement`).
    """

    #: The items.
    n: int
    #: The mean disagreement cost over the items.
    observed: float
    #: The mean squared disagreement cost over the items.
    observed_square: float
    #: The mean cost two raters with these marginals would show by chance alone.
    expected: float
    #: The mean squared cost two raters with these marginals would show by chance alone.
    expected_square: float
    #: Each item's disagreement cost, in the order the pairs were given.
    costs: tuple[float, ...] = ()


def kappa_moments(
    pairs: Sequence[tuple[int, int]],
    categories: Sequence[int],
    *,
    weights: Literal["none", "quadratic"] = "none",
    unordered: Sequence[int] = (),
) -> KappaMoments | None:
    """The disagreement moments Cohen's kappa is computed from — see :func:`cohen_kappa` for the costs.

    :param pairs: ``(first, second)`` per item.
    :param categories: Every category either rater could give, in order.
    :param weights: ``"none"`` or ``"quadratic"``.
    :param unordered: Categories outside the scale, each maximally far from every other.
    :return: The moments; ``None`` with no pairs.
    :raises ValueError: As :func:`cohen_kappa`.
    """
    if len(categories) < 2:
        raise ValueError(f"kappa needs at least two categories; got {list(categories)}")
    if overlap := sorted(set(categories) & set(unordered)):
        raise ValueError(f"categories {overlap} cannot be both on the scale and off it")
    ordered = len(categories)
    index = {category: position for position, category in enumerate([*categories, *unordered])}
    stray = sorted({value for pair in pairs for value in pair if value not in index})
    if stray:
        raise ValueError(f"values {stray} are not among the categories {list(categories)} or {list(unordered)}")
    n = len(pairs)
    if n == 0:
        return None
    k = len(index)

    def cost(i: int, j: int) -> float:
        if i == j:
            return 0.0
        if i >= ordered or j >= ordered:
            return 1.0
        if weights == "quadratic":
            return (i - j) ** 2 / (ordered - 1) ** 2
        return 1.0

    first = [0] * k
    second = [0] * k
    costs = []
    for a, b in pairs:
        i, j = index[a], index[b]
        first[i] += 1
        second[j] += 1
        costs.append(cost(i, j))
    observed = sum(costs)
    observed_square = sum(c * c for c in costs)
    crossed = [(first[i] * second[j], cost(i, j)) for i in range(k) for j in range(k)]
    return KappaMoments(
        n=n,
        observed=observed / n,
        observed_square=observed_square / n,
        expected=sum(count * c for count, c in crossed) / (n * n),
        expected_square=sum(count * c * c for count, c in crossed) / (n * n),
        costs=tuple(costs),
    )


def cohen_kappa(
    pairs: Sequence[tuple[int, int]],
    categories: Sequence[int],
    *,
    weights: Literal["none", "quadratic"] = "none",
    unordered: Sequence[int] = (),
) -> float | None:
    """Cohen's kappa between two raters over the same items: agreement beyond what chance would give.

    ``1 - observed disagreement / expected disagreement``, where the expectation crosses the two
    raters' own marginal distributions. Unweighted, every disagreement costs the same; quadratic,
    a disagreement costs ``(i - j)² / (k - 1)²`` across ``k`` ordered categories, so a 4 against a
    5 is a near miss and a 1 against a 5 is not — the reading an ordinal judge's calibration wants.
    Over two categories the two weightings are the same number.

    An ``unordered`` category sits on no scale — an answer that is not a score at all, such as a
    judge declining to score — so it is at the greatest distance from every other category under
    either weighting (cost 1), and agrees only with itself (cost 0).

    :param pairs: ``(first, second)`` per item.
    :param categories: Every category either rater could give, in order — the scale, not merely the
        values seen, because the quadratic cost is a distance along it.
    :param weights: ``"none"`` or ``"quadratic"``.
    :param unordered: Categories outside the scale, each maximally far from every other.
    :return: Kappa, in ``[-1, 1]``; ``None`` with no pairs, or when chance alone predicts no
        disagreement (both raters gave one and the same category to every item), where the ratio
        is undefined rather than perfect.
    :raises ValueError: A pair holds a value outside ``categories`` and ``unordered``, an ``unordered``
        category is also on the scale, or fewer than two categories.
    """
    moments = kappa_moments(pairs, categories, weights=weights, unordered=unordered)
    if moments is None or moments.expected == 0:
        return None
    return 1 - moments.observed / moments.expected


#: The family-wise correction every family of comparisons is adjusted by. Named so a surface can
#: state the method beside the adjusted figure rather than leaving a reader to guess which one ran.
MULTIPLE_COMPARISON_CORRECTION: Final = "holm"


def holm_adjust(p_values: Sequence[float], *, max_true: int | None = None) -> list[float]:
    """Holm-Bonferroni adjusted p-values for one family of comparisons, in the order given.

    Testing ten comparisons at α=0.05 each finds a "significant" one by chance in most families,
    so a verdict drawn from a family is read off the ADJUSTED p, which controls the probability
    that any verdict in the family is false at α. Holm's step-down is uniformly more powerful than
    plain Bonferroni and assumes nothing about how the comparisons depend on each other, which is
    the honest assumption for several measures read off the same cells.

    The ``i``-th smallest p (1-based) is multiplied by ``m - i + 1``, capped at 1, and made
    monotone by a running maximum, so an adjusted p is never smaller than one ranked below it.
    Comparing each adjusted p with α gives exactly Holm's rejection set.

    ``max_true`` caps the multiplier where the hypotheses are logically restricted so that no more than
    that many can be true at once — Shaffer's (1986) refinement. A family holding a difference test and an
    equivalence test of the same comparison is the case: the difference is either zero or at least the
    margin, never both, so ``m`` comparisons tested both ways hold at most ``m`` true nulls among their
    ``m + e`` hypotheses. The proof is Holm's: the first true null rejected comes after only false ones,
    so at most ``min(m + e − i + 1, max_true)`` nulls are true at that step, and that is the multiplier.

    :param p_values: The raw p of every hypothesis in the family. The family is exactly
        these: a comparison that ran no test has no p and is not passed, since it is not a
        hypothesis this family tested.
    :param max_true: The most hypotheses that can be true together, or None for no restriction.
    :return: One adjusted p per input, in input order. Empty for an empty family.
    :raises ValueError: A p is not a probability, or ``max_true`` is below one.
    """
    stray = [p for p in p_values if not 0.0 <= p <= 1.0]
    if stray:
        raise ValueError(f"p-values must lie in [0, 1]; got {stray}")
    if max_true is not None and max_true < 1:
        raise ValueError(f"max_true must be at least 1; got {max_true}")
    m = len(p_values)
    order = sorted(range(m), key=lambda index: p_values[index])
    adjusted = [0.0] * m
    running = 0.0
    for rank, index in enumerate(order):
        multiplier = m - rank if max_true is None else min(m - rank, max_true)
        running = max(running, min(1.0, multiplier * p_values[index]))
        adjusted[index] = running
    return adjusted


@functools.lru_cache(maxsize=1024, typed=True)
def hedges_j(df: int) -> float | None:
    """Hedges' small-sample factor ``J(df) = Γ(df/2) / (√(df/2) · Γ((df − 1)/2))`` (Hedges 1981).

    A standardized mean difference divides by a sample SD, and ``1/s`` overshoots ``1/σ`` on average, so
    the textbook estimator (Cohen's d) overstates the effect by the factor ``1/J``: 77% at two degrees
    of freedom, 25% at four, 9% at nine. Multiplying by ``J`` removes the bias exactly for normal data
    (``tests/test_simulated_separation.py``).

    **Computed without cancellation**, so ``J`` is the same to a few ULP on every platform. The textbook form,
    ``exp(lgamma(df/2) − lgamma((df − 1)/2))``, subtracts two log-gammas that grow as ``df·ln df``: at 128 degrees of
    freedom each is about 200, so the platform's last-bit difference in ``lgamma`` (about 3e-14 there) became a 1e-14
    relative difference in ``J``, enough to round a ``hedges_g`` to neighbouring twelfth figures on two platforms and
    split a bundle's fingerprint. Instead, with ``x = df/2``:

    - **Below** :data:`_HEDGES_SERIES_FROM` **degrees of freedom**, exactly: the ratio ``Γ(x)/Γ(x − ½)`` follows
      ``R(df + 2) = R(df) · df/(df − 1)`` from ``R(2) = 1/√π`` and ``R(3) = √π/2``, so it is a rational product
      (:func:`_hedges_ratio_product`, exact as a :class:`~fractions.Fraction`) times ``√π`` or ``1/√π``, and
      ``J = R/√x``: a handful of correctly rounded operations, and no maths library call.
    - **From there**, Stirling's series for the difference of the two log-gammas, arranged so nothing large cancels:
      ``ln J = −(x − 1)·log1p(−1/(2x)) − ½ + S(x) − S(x − ½)``, where ``S(z) = Σ B₂ₖ / (2k(2k − 1) z²ᵏ⁻¹)`` for
      ``k = 1..5``. The ``½ ln x`` terms cancel exactly in the algebra rather than in floating point; every term left
      is at most about ½, so the platform's last bit in ``log1p`` and ``exp`` moves ``J`` by about one ULP. The first
      term the series leaves out is below 1e-21 from ``x = 50``, and the two forms agree there to within an ULP.

    :param df: The degrees of freedom of the SD the effect is standardized by.
    :return: ``J``, or ``None`` below two degrees of freedom: at one, ``E[1/s]`` diverges, so no factor makes
        the estimate unbiased and none is reported.
    """
    if df < 2:
        return None
    if df < _HEDGES_SERIES_FROM:
        product = _hedges_ratio_product(df)
        ratio = float(product) / _SQRT_PI if df % 2 == 0 else float(product) * _SQRT_PI
        return ratio / math.sqrt(df / 2.0)
    x = df / 2.0
    stirling = sum(
        coefficient * (x ** (1 - 2 * k) - (x - 0.5) ** (1 - 2 * k))
        for k, coefficient in enumerate(_STIRLING_COEFFICIENTS, start=1)
    )
    return math.exp(-(x - 1.0) * math.log1p(-0.5 / x) - 0.5 + stirling)


#: The degrees of freedom from which :func:`hedges_j` reads Stirling's series rather than the exact product.
_HEDGES_SERIES_FROM: Final[int] = 100

#: ``√π``, correctly rounded (``sqrt`` is exact to the half-ULP in IEEE arithmetic, and ``math.pi`` is a constant).
_SQRT_PI: Final[float] = math.sqrt(math.pi)

#: Stirling's series coefficients ``B₂ₖ / (2k(2k − 1))`` for ``k = 1..5``: 1/12, −1/360, 1/1260, −1/1680, 1/1188.
_STIRLING_COEFFICIENTS: Final[tuple[float, ...]] = (1 / 12, -1 / 360, 1 / 1260, -1 / 1680, 1 / 1188)


@functools.cache
def _hedges_ratio_product(df: int) -> Fraction:
    """The rational part of ``Γ(df/2)/Γ((df − 1)/2)``: ``Π m/(m − 1)`` over ``m = base, base + 2, …, df − 2``, from
    ``base`` 2 for an even ``df`` (the ratio is this over ``√π``) or 3 for an odd one (this times ``√π/2``)."""
    product = Fraction(1) if df % 2 == 0 else Fraction(1, 2)
    for m in range(2 if df % 2 == 0 else 3, df, 2):
        product *= Fraction(m, m - 1)
    return product


class SignificanceResult(NamedTuple):
    """A composite comparison's effect size, its verdict, and the p behind it.

    ``hedges_g`` is the bias-corrected standardized difference (:func:`hedges_j`): paired, the mean
    per-case difference over the SD of the differences (``g_z``); unpaired, the difference of means over
    the pooled SD (``g``). Named for what it is: Cohen's d, the uncorrected estimator, reads 0.88 for a
    true 0.5 at three paired cases.

    ``p_value`` is the number ``significant`` was thresholded against, carried
    rather than discarded so a surface can show the verdict *and* the statistic
    it rests on. A bare boolean cannot be checked by the reader, and a boolean
    reported without its statistic is indistinguishable from one no test
    produced — which is the distinction every reporting surface here is required
    to preserve.

    ``p_value`` is ``None`` exactly when no t-test was evaluated. It is never
    ``1.0`` as a stand-in for "no test": 1.0 is a real result (t=0, the two
    samples coincide) and using it for absence would make a run nobody tested
    read as one tested and found identical.
    """

    hedges_g: float | None
    significant: bool | None
    p_value: float | None


# Nothing was testable — fewer than two usable observations, a length mismatch,
# or a degenerate variance. Named so the branches below cannot drift apart on
# what "undefined" returns.
_UNTESTED = SignificanceResult(None, None, None)


class _TStatistic(NamedTuple):
    """The pieces of one two-sample t test: the difference it tests, its standard error, df, and effect size."""

    delta: float
    se: float
    df: float
    hedges_g: float | None


def _t_statistic(a: list[float], b: list[float], *, paired: bool) -> _TStatistic | SignificanceResult:
    """The statistic :func:`composite_significance` tests and :func:`difference_interval` bounds — one computation.

    :return: The statistic, or the :class:`SignificanceResult` that stands for no test (too few observations,
        a length mismatch, or zero spread).
    """
    if paired:
        if len(a) != len(b) or len(a) < 2:
            return _UNTESTED
        diffs = [y - x for x, y in zip(a, b)]
        n = len(diffs)
        mean_diff = sum(diffs) / n
        sd = _sample_std(diffs)
        if sd == 0.0:
            return SignificanceResult(0.0, False, None) if mean_diff == 0.0 else _UNTESTED
        j = hedges_j(n - 1)
        return _TStatistic(mean_diff, sd / math.sqrt(n), float(n - 1), None if j is None else j * mean_diff / sd)
    if len(a) < 2 or len(b) < 2:
        return _UNTESTED
    na, nb = len(a), len(b)
    mean_a = sum(a) / na
    mean_b = sum(b) / nb
    sd_a = _sample_std(a)
    sd_b = _sample_std(b)
    pooled = _pooled_root(
        lambda: math.sqrt(((na - 1) * sd_a**2 + (nb - 1) * sd_b**2) / (na + nb - 2)),
        (sd_a, sd_b),
        na + nb - 2,
        weights=(na - 1, nb - 1),
        what="pooled standard deviation",
        values=(*a, *b),
    )
    if pooled == 0.0:
        return SignificanceResult(0.0, False, None) if mean_a == mean_b else _UNTESTED
    j = hedges_j(na + nb - 2)
    se = _pooled_root(
        lambda: math.sqrt(sd_a**2 / na + sd_b**2 / nb),
        (sd_a, sd_b),
        1.0,
        weights=(1.0 / na, 1.0 / nb),
        what="standard error",
        values=(*a, *b),
    )
    if se == 0.0:
        return _UNTESTED
    # Hsu's degrees of freedom, not Welch–Satterthwaite's: see composite_significance.
    return _TStatistic(
        mean_b - mean_a, se, float(min(na, nb) - 1), None if j is None else j * (mean_b - mean_a) / pooled
    )


def _pooled_root(
    plain: Callable[[], float],
    deviations: Sequence[float],
    divisor: float,
    *,
    weights: Sequence[float],
    what: str,
    values: Sequence[float],
) -> float:
    """``plain()``, the root of weighted squared standard deviations, read again by :func:`_root_sum_of_squares` only
    where it overflowed on finite standard deviations, so every result it reads stays its own."""
    try:
        root = plain()
    except OverflowError:
        root = math.inf
    if root == math.inf and all(map(math.isfinite, deviations)):
        return _root_sum_of_squares(deviations, divisor, what=what, values=values, weights=weights)
    return root


def composite_significance(
    sample_a: list[float],
    sample_b: list[float],
    *,
    paired: bool,
) -> SignificanceResult:
    """Effect size + significance for two composite-score samples.

    **Paired**: the one-sample t test on the per-case differences ``b − a`` on ``n − 1`` degrees of
    freedom — exact for normal differences.

    **Unpaired**: Welch's statistic (the difference of means over ``√(s_a²/n_a + s_b²/n_b)``) read on
    Hsu's conservative ``min(n_a, n_b) − 1`` degrees of freedom rather than the Welch–Satterthwaite
    estimate. Satterthwaite's df overstates what a two- or three-case side knows: by simulation, Welch's
    test called a difference that was not there 10% of the time at 2 vs 10 cases (11% when the small
    side's SD was 3×), 7% at 3 vs 10 (3×) and 5.6% at 5 vs 10 (3×), against a nominal 5%. On
    ``min(n) − 1`` df the test is conservative for normal data at every sample size and variance ratio
    (Mickey & Brown 1966); simulated, it held at most 4.3% across those designs. An exact permutation
    test was weighed and rejected: it is exact only when the two sides share one distribution, and the
    3×-SD design above is exactly where it is not. The price is power on the unpaired path — 0.53 → 0.48 at
    10 vs 10 cases and d = 1 — which falls on the fallback, not the paired design a fixed case set exists
    for.

    :param sample_a: Run A's per-case composite scores. When ``paired``, aligned
        one-to-one with ``sample_b`` (same case order).
    :param sample_b: Run B's per-case composite scores.
    :param paired: True for the paired test on ``b - a`` differences; False for the unpaired test.
    :return: A :class:`SignificanceResult`. Every field is ``None`` when the test is
        undefined — fewer than two usable observations, or zero variance with a
        non-zero mean difference (a deterministic constant gap has no finite
        effect size). A zero mean difference with zero variance returns
        ``(0.0, False, None)``: the samples are identical, which is definitively
        not a significant difference, but no t-statistic exists to quote — its
        denominator is zero — so the p stays absent rather than being invented.
        ``hedges_g`` is ``None`` beside a p where its SD has one degree of freedom (two pairs), where no
        unbiased effect size exists (:func:`hedges_j`).
    """
    statistic = _t_statistic([float(x) for x in sample_a], [float(x) for x in sample_b], paired=paired)
    if isinstance(statistic, SignificanceResult):
        return statistic
    p_value = _student_t_two_sided_p(statistic.delta / statistic.se, statistic.df)
    if math.isnan(p_value):
        return _UNTESTED
    return SignificanceResult(statistic.hedges_g, p_value < SIGNIFICANCE_ALPHA, p_value)


def difference_interval(
    sample_a: list[float],
    sample_b: list[float],
    *,
    paired: bool,
    confidence: float = INTERVAL_LEVEL,
    value_range: tuple[float, float] | None = None,
) -> tuple[float, float] | None:
    """The interval on ``mean(b) − mean(a)`` that :func:`composite_significance`'s test inverts.

    ``delta ± t · se`` on the test's own standard error and degrees of freedom — paired over the per-case
    differences, unpaired on Welch's SE and Hsu's df — so at ``confidence = 1 − α`` the interval excludes
    zero exactly when the test's p is below α.

    **With a declared range it is clipped to the differences the range allows**, ``± (high − low)``: two
    means on 0-1 cannot differ by more than 1, and a t interval on a few coarse cases runs past that (a
    pass/fail delta of +0.5 over six cases read ``[-0.07, 1.07]``). The true difference always lies inside
    the clip, so the clipped interval covers it whenever the unclipped one does, and zero, inside it too,
    is excluded exactly when it was. It is not clipped to ``[low, high]`` itself: a difference can run
    either way.

    :param sample_a: The baseline's per-case values.
    :param sample_b: The compared side's, aligned with ``sample_a`` when ``paired``.
    :param paired: Which test the interval belongs to.
    :param confidence: The coverage, ``INTERVAL_LEVEL`` unless a family's correction asks for more.
    :param value_range: The measure's declared inclusive bounds, or None when it declares none, and then the
        interval is not clipped: no bound is known to clip it to.
    :return: ``(low, high)``, or ``None`` wherever the test runs no t — too few observations, or no spread,
        where a zero-width interval would state certainty no data measured.
    """
    statistic = _t_statistic([float(x) for x in sample_a], [float(x) for x in sample_b], paired=paired)
    if isinstance(statistic, SignificanceResult):
        return None
    half = t_critical_two_sided(confidence, statistic.df) * statistic.se
    low, high = statistic.delta - half, statistic.delta + half
    if value_range is not None:
        span = value_range[1] - value_range[0]
        low, high = max(low, -span), min(high, span)
    return low, high


#: How far a change may sit past an interval's end and be taken for the end itself: past what the search for one resolves.
INTERVAL_ROUNDING = 1e-6


def interval_holds(interval: tuple[float, float] | None, change: float | None) -> bool:
    """Whether the change over all of a comparison's cases lies inside an interval drawn from every read of them. Where it
    does not, or no gap was left in the interval, the earlier cases and the later ones show different changes, and neither
    speaks for them all.

    :param interval: The interval; None where nothing was left in it.
    :param change: The change over all the cases; None where there is none.
    :return: True where the interval holds the change.
    """
    if interval is None or change is None:
        return False
    return interval[0] - INTERVAL_ROUNDING <= change <= interval[1] + INTERVAL_ROUNDING


def interval_permits_separation(interval: tuple[float, float] | None) -> bool:
    """Whether a separation may stand beside this interval on the difference: it excludes zero, or there is none.

    A family's verdict is read off a Holm-adjusted p, and its interval is drawn at ``1 − α/m``: a rate's by the bounded
    test, another reading's by the t test. Holm's later steps reject some comparisons whose interval still reaches
    zero, and a rate's bounded interval can reach zero where its t test's p clears. A separation is never shown beside
    an interval that includes no change (#597), so a caller requires this as well as the p. Where no interval exists
    nothing is shown to contradict the p; a caller that requires an interval, as a rate's contrast does, says so.

    :param interval: The interval on the difference the verdict is shown beside, or None.
    :return: False exactly when the interval includes zero.
    """
    return interval is None or interval[0] > 0.0 or interval[1] < 0.0


def covering_interval(readings: Sequence[tuple[float, float] | None]) -> tuple[float, float] | None:
    """The one interval that covers every reading of a difference, so what it shows holds in each: with trials whose pass
    is unknown, the difference read with every one failed and with every one passed.

    :param readings: The intervals, one per reading, each at the same level.
    :return: From the least low end to the greatest high end; None where any reading has none.
    """
    ends = [one for one in readings if one is not None]
    if not ends or len(ends) < len(readings):
        return None
    return min(low for low, _ in ends), max(high for _, high in ends)


def _constant_split_p(n_a: int, n_b: int) -> float:
    """The exact two-sided permutation p of two unpaired samples, each constant and the two different.

    Of the ``C(n_a + n_b, n_a)`` equally likely ways to split the pooled values between the sides, only the
    two that put one side's values all above the other's are as extreme as the observed: ``2 / C(n_a + n_b,
    n_a)``. The unpaired counterpart of :func:`_sign_flip_p`, and the one p both :func:`separation_p` and
    :func:`level_difference` state for that pattern.
    """
    return min(1.0, 2 / math.comb(n_a + n_b, n_a))


def exact_decimal(value: float | Fraction) -> Fraction:
    """A value as the decimal it is written as, exactly — the one way the engine reads a value exactly.

    Over the float's own binary value, two cases written 0.1 and 0.6 differ by a hair over 0.5, and a
    constant per-case shift picks up a residue a t-test reads as a tiny, perfectly consistent spread: its p
    collapses to ~1e-113 where the exact sign-flip p is ``2 ** (1 - n)``. Over the shortest decimal that
    round-trips the float, they differ by exactly 0.5. A :class:`~fractions.Fraction` passes through, so a
    caller that already averaged exactly keeps its exact mean.

    :param value: A float, or an exact value already.
    :return: The exact rational.
    """
    # A float is the common case and is never a Fraction: asked first, it skips the abstract-class check.
    if type(value) is float:
        return _decimal_of(value)
    return value if isinstance(value, Fraction) else _decimal_of(float(value))


@lru_cache(maxsize=4096)
def _decimal_of(value: float) -> Fraction:
    """The shortest decimal that round-trips ``value``, as an exact rational, parsed once per value.

    A read converts the same few per-case shares and scores many thousands of times over, and parsing the decimal is
    the cost. A :class:`~fractions.Fraction` is immutable, so one parse serves every caller; equal floats share a
    key and a value (``-0.0`` and ``0.0`` parse to the same zero).
    """
    return Fraction(repr(value))


def no_spread_p(a: Sequence[Fraction], b: Sequence[Fraction], *, paired: bool) -> float | None:
    """The exact permutation p where two exact samples have no spread to test, else ``None``.

    Paired, every difference one amount: ``2 ** (1 - n)`` (:func:`_sign_flip_p`), or 1 when that amount is
    zero. Unpaired, each side constant: ``2 / C(n_a + n_b, n_a)`` (:func:`_constant_split_p`), or 1 when the
    two constants agree. Decided on exact values (:func:`exact_decimal`), so a float residue cannot pass for a
    spread, and two values are one amount when they differ by no more than the rounding their operands carry
    (:data:`_ROUNDING_ULPS` units in the last place of the largest operand): ``0.01 + 0.0001`` and ``0.05 + 0.0001``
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
    if _spread_is_certain([float(x) for x in a], [float(y) for y in b], paired=paired):
        return None
    return _no_spread_p_exact(a, b, paired=paired)


def _no_spread_p_exact(a: Sequence[Fraction], b: Sequence[Fraction], *, paired: bool) -> float | None:
    """:func:`no_spread_p` decided on exact values alone, with no float screen: what the screen must agree with."""
    if paired:
        if _differences_vary(a, b):
            return None
        tolerance = _rounding_tolerance(a, b)
        diffs = [y - x for x, y in zip(a, b)]
        return 1.0 if _all_equal([Fraction(0), *diffs], tolerance=tolerance) else _sign_flip_p(len(diffs))
    tolerance = _rounding_tolerance(a, b)
    if not (_all_equal(a, tolerance=tolerance) and _all_equal(b, tolerance=tolerance)):
        return None
    return 1.0 if abs(a[0] - b[0]) <= tolerance else _constant_split_p(len(a), len(b))


#: How many units in the last place of the largest operand :func:`_spread_is_certain` adds to the rounding tolerance
#: before a float spread is certain: the float reading of a spread is off the exact one by at most six (paired), and
#: this is twice that, so an exact spread the screen calls is more than six units past the tolerance.
_SPREAD_SCREEN_ULPS: Final = 12
#: The largest magnitude :func:`_spread_is_certain` screens below: four times it, the most a difference of two
#: per-case differences can reach, stays finite.
_SPREAD_SCREEN_LIMIT: Final = 2.0**1020


def _spread_is_certain(a: Sequence[float], b: Sequence[float], *, paired: bool) -> bool:
    """Whether floats standing for two exact samples show a spread no rounding can explain, so that
    :func:`_no_spread_p_exact` reads ``None`` for the exact values; False whenever that is not certain.

    The exact read is slow (a :class:`~fractions.Fraction` per value and per difference), and nearly every sample a
    read meets has a spread millions of units in the last place wide, which floats show at once. **Each float must be
    the nearest to its exact value** (``float`` of a Fraction, or the float :func:`exact_decimal` parsed the shortest
    decimal of), so it is off by at most half a unit in its own last place. With ``u`` one unit in the last place of
    the largest magnitude (the unit :func:`_rounding_tolerance` scales by), a float difference read here is off the
    exact one by at most: unpaired, ``u`` for the two operands and ``u`` for the subtraction; paired, ``2u`` for each
    of the two per-case differences compared and ``2u`` for the subtraction comparing them, ``6u``. A float spread
    past the tolerance plus :data:`_SPREAD_SCREEN_ULPS` is therefore an exact spread past the tolerance. Non-finite
    values, and a largest magnitude of ``2**1020`` or more, whose differences could overflow, are never screened.
    """
    values = (*a, *b)
    if not all(map(math.isfinite, values)):
        return False
    largest = max(map(abs, values), default=0.0)
    if largest >= _SPREAD_SCREEN_LIMIT:
        return False
    margin = (_ROUNDING_ULPS + _SPREAD_SCREEN_ULPS) * math.ulp(largest)
    if paired:
        return _float_spread_exceeds([y - x for x, y in zip(a, b)], margin)
    return _float_spread_exceeds(a, margin) or _float_spread_exceeds(b, margin)


def _float_spread_exceeds(values: Sequence[float], margin: float) -> bool:
    """Whether some value differs from the first by more than ``margin``, in float arithmetic: rounding is monotone,
    so the largest and smallest values give the largest differences from the first."""
    if not values:
        return False
    first = values[0]
    return max(values) - first > margin or first - min(values) > margin


def contrast_samples(
    control_values: Mapping[str, float], contrast_values: Mapping[str, float]
) -> tuple[list[float], list[float], bool]:
    """The two samples a contrast against a control reads, from each side's per-case values, and whether they pair.

    Paired over the cases both sides ran when they share at least two — far more powerful, and the design a fixed
    case set exists for — else each side's per-case values, unpaired. The one choice every reading of a contrast
    makes: a comparison's, a guardrail's in the bundle, and the frontier's boundary pillar.

    :param control_values: The control's value per case.
    :param contrast_values: The contrast's value per case.
    :return: ``(control sample, contrast sample, paired)``, the two aligned by case when paired, each in its cases'
        sorted order otherwise.
    """
    cases_a, cases_b, paired = contrast_cases(control_values, contrast_values)
    a = [control_values[case] for case in cases_a]
    b = [contrast_values[case] for case in cases_b]
    return a, b, paired


def contrast_cases(control: Collection[str], contrast: Collection[str]) -> tuple[list[str], list[str], bool]:
    """The cases each side of a contrast reads, in the order :func:`contrast_samples` reads them, and whether they
    pair: so a figure carried per case beside the samples (a case's trials) lines up with them.

    :param control: The cases the control carries a value on.
    :param contrast: The cases the contrast carries one on.
    :return: ``(control's cases, contrast's cases, paired)``: the shared cases on both sides when they share at least
        two, each side's own cases otherwise, sorted.
    """
    shared = sorted(set(control) & set(contrast))
    # Unpaired, each side in its cases' sorted order too: a bounded test bets in an order fixed before the values.
    return (shared, shared, True) if len(shared) >= 2 else (sorted(control), sorted(contrast), False)


class ReadingCounts(NamedTuple):
    """One cell's trials per case on one reading, as counts: what the reading's per-case values are with its unread trials
    left out, and with each of them at an end of its scale.

    An unread trial is one the setup did not lose, that the reading applies to and that holds none of it: on the pass, one
    whose pass is unknown (:class:`~threetears.evals.analysis.bundle.schema.UnknownPasses`); on any other reading,
    :func:`~threetears.evals.analysis.bundle.cell_reads.unread_by_case`'s, a trial the arm failed among them.

    :ivar graded: What each case's read trials add up to (on a pass or a check, how many held it), and how many they are.
    :ivar unknown: Each case's unread trials, for the cases with one.
    :ivar ran: Every trial the cell ran.
    :ivar ends: What an unread trial counts as at the reading's worst and at its best
        (:func:`~threetears.evals.analysis.bundle.comparisons.unread_ends`).
    """

    graded: dict[str, tuple[float, int]]
    unknown: dict[str, int]
    ran: int
    ends: tuple[float, float] = (0.0, 1.0)

    def shares(self, *, unknown: bool | None = None) -> dict[str, float]:
        """Each case's value: over its read trials, or with every unread trial counted at the reading's best (True) or
        at its worst (False), when a case holding only those has a value too."""
        if unknown is None:
            return {case: total / read for case, (total, read) in self.graded.items()}
        end = self.ends[1] if unknown else self.ends[0]
        found = {}
        for case in sorted({*self.graded, *self.unknown}):
            total, read = self.graded.get(case, (0, 0))
            unread = self.unknown.get(case, 0)
            found[case] = (total + unread * end if unread else total) / (read + unread)
        return found

    def trials(self, case: str) -> int:
        """A case's trials the reading applies to, read and unread."""
        return self.graded.get(case, (0, 0))[1] + self.unknown.get(case, 0)


def unread_samples(
    control: ReadingCounts, contrast: ReadingCounts
) -> tuple[tuple[list[float], list[float], bool], tuple[list[float], list[float], bool]] | None:
    """The two samples a contrast's unread trials leave open, each the control's values, the arm's and whether they are
    paired (:func:`contrast_samples`): with every one of the arm's at the reading's worst and of the control's at its
    best, then the reverse.

    :param control: The control's trials on the reading.
    :param contrast: The arm's.
    :return: The two, or None where neither side holds an unread trial among those the samples read.
    """
    worst = contrast_samples(control.shares(unknown=True), contrast.shares(unknown=False))
    best = contrast_samples(control.shares(unknown=False), contrast.shares(unknown=True))
    return None if worst[:2] == best[:2] else (worst, best)


#: The fewest paired cases a between-arm correlation is reported over. Two points always lie on a line, so a
#: correlation over two is ±1 whatever the arms did; from three it can say something.
MIN_PAIRS_FOR_CORRELATION: Final[int] = 3


def pairing_correlation(a: Sequence[float], b: Sequence[float]) -> float | None:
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
    try:
        spread_a = math.fsum(x * x for x in centred_a)
        spread_b = math.fsum(y * y for y in centred_b)
    except OverflowError:
        spread_a = spread_b = math.inf
    if spread_a <= 0.0 or spread_b <= 0.0 or _all_equal(list(a)) or _all_equal(list(b)):
        return None
    denominator = spread_a * spread_b
    if denominator in (0.0, math.inf) and all(map(math.isfinite, (*a, *b))):
        # The product of the two spreads passed the float range one way or the other; r is the same on values
        # divided by each side's largest deviation, whose spreads lie between 1 and the count.
        r = _scaled_correlation(centred_a, centred_b, values=(*a, *b))
    else:
        r = math.fsum(x * y for x, y in zip(centred_a, centred_b)) / math.sqrt(denominator)
    # A float residue can carry |r| a hair past 1 on perfectly collinear samples.
    return max(-1.0, min(1.0, r))


def _scaled_correlation(centred_a: Sequence[float], centred_b: Sequence[float], *, values: Iterable[float]) -> float:
    """Pearson's r on centred values whose squares or spreads pass the float range: each side divided by its largest
    deviation first, which leaves r unchanged.

    :raises ValueError: A deviation is past the float range.
    """
    scale_a = max(map(abs, centred_a))
    scale_b = max(map(abs, centred_b))
    if not (math.isfinite(scale_a) and math.isfinite(scale_b)):
        raise _past_float_range("correlation", values)
    xs = [x / scale_a for x in centred_a]
    ys = [y / scale_b for y in centred_b]
    spread = math.fsum(x * x for x in xs) * math.fsum(y * y for y in ys)
    return math.fsum(x * y for x, y in zip(xs, ys)) / math.sqrt(spread)


#: Why a guardrail on a reading with no declared range is never read ``held`` (#695's rule, applied to guardrails).
GUARDRAIL_HELD_NEEDS_RANGE = (
    "declare value_range on this measure (on an eval, grader(..., range=) beside the guard) for it to be shown held: "
    "it declares no range, and with no range no test of a mean holds its error rate (an unbounded value can hide a "
    "rare large move), so held is never read off it and only a breach can be shown"
)

#: Why a guardrail whose values contradict their declared range is not decided.
GUARDRAIL_OUTSIDE_RANGE = (
    "a value lies outside the reading's declared range, so the range bounds nothing and no bounded test can run"
)


class GuardrailVerdict(NamedTuple):
    """What :func:`guardrail_decision` came to: the decision, the interval it read, and how that interval was formed."""

    decision: GuardrailDecision
    interval: tuple[float, float] | None
    basis: Literal["t", "bounded"] | None
    #: Why the decision is ``undecided`` where the rule itself refused to decide (:data:`GUARDRAIL_HELD_NEEDS_RANGE`,
    #: :data:`GUARDRAIL_OUTSIDE_RANGE`); None otherwise, and the caller says why an interval straddled or was absent.
    refusal: str | None = None


#: Bisection steps for a bound inverted from :func:`bounded_mean_p`: the bound is found to ``width · 2^-32``.
_BOUND_STEPS = 32


def bounded_mean_lower_bound(
    values: Sequence[float | Fraction], value_range: tuple[float, float], *, alpha: float, planned_n: int | None = None
) -> float:
    """A one-sided ``1 − alpha`` lower confidence bound on the mean of values inside ``value_range``.

    The inversion of :func:`bounded_mean_p`: every null mean its test rejects at ``alpha`` lies below the bound.
    Its p rises with the null mean (a larger null makes every bet's payoff smaller and its stake no larger), so
    the rejected nulls are an interval from the bottom of the range, and bisection finds its end. The bound
    returned is the largest null found rejected, so it sits at or below the exact one: rounding only widens.

    :param values: The observations, in an order fixed before they were seen, each inside ``value_range``.
    :param value_range: The declared inclusive bounds.
    :param alpha: The one-sided error rate.
    :param planned_n: The cases the bet was fixed for before its first value (:func:`bounded_mean_p`); None for a
        bet over these values alone.
    :return: The bound, in ``[low, high]``.
    :raises ValueError: The range is empty, a value lies outside it, or there are more values than ``planned_n``
        (:func:`bounded_mean_p`).
    """
    scaled = _scaled_to_unit(values, value_range, planned_n=planned_n)
    stakes = _plug_in_stakes(scaled, alpha, len(scaled) if planned_n is None else planned_n)
    if _betting_p_staked(scaled, stakes, 0.0) >= alpha:
        return float(value_range[0])
    # Bisected on the rescaled null, where the betting runs, and mapped back once.
    rejected, kept = 0.0, 1.0
    for _ in range(_BOUND_STEPS):
        middle = (rejected + kept) / 2.0
        if _betting_p_staked(scaled, stakes, middle) < alpha:
            rejected = middle
        else:
            kept = middle
    low = float(value_range[0])
    return low + rejected * (float(value_range[1]) - low)


def _bounded_mean_interval(
    values: Sequence[float | Fraction],
    value_range: tuple[float, float],
    *,
    alpha: float,
    planned_n: int | None = None,
) -> tuple[float, float]:
    """Lower and upper one-sided ``1 − alpha`` bounds on a bounded mean (:func:`bounded_mean_lower_bound`)."""
    low, high = value_range
    lower = bounded_mean_lower_bound(values, value_range, alpha=alpha, planned_n=planned_n)
    upper = -bounded_mean_lower_bound(
        [-exact_decimal(v) for v in values], (-high, -low), alpha=alpha, planned_n=planned_n
    )
    return lower, upper


def bounded_mean_interval(
    values: Sequence[float | Fraction], value_range: tuple[float, float], *, confidence: float = INTERVAL_LEVEL
) -> tuple[float, float] | None:
    """The two-sided interval on one bounded mean, each end the test by betting's one-sided bound at
    ``(1 − confidence) / 2``: what one arm's own per-case values pin its mean to, on the rule
    :func:`bounded_difference_interval` reads a difference by.

    :param values: One arm's per-case values, in a fixed case order.
    :param value_range: The reading's declared inclusive bounds.
    :param confidence: The two-sided coverage.
    :return: ``(low, high)``, or None below two values: too few to bound a mean.
    :raises ValueError: A value lies outside ``value_range``: a defect in the caller's data, never an absent interval.
    """
    low, high = exact_decimal(value_range[0]), exact_decimal(value_range[1])
    exact = [exact_decimal(v) for v in values]
    if any(not low <= v <= high for v in exact):
        raise ValueError(f"a value lies outside the declared range {value_range}: {list(values)}")
    if len(values) < 2:
        return None
    return _bounded_mean_interval(exact, (float(low), float(high)), alpha=(1.0 - confidence) / 2.0)


def bounded_difference_interval(
    sample_a: Sequence[float | Fraction],
    sample_b: Sequence[float | Fraction],
    *,
    paired: bool,
    value_range: tuple[float, float],
    confidence: float = INTERVAL_LEVEL,
    planned_n: int | None = None,
    mixture: bool = False,
) -> tuple[float, float] | None:
    """The interval on ``mean(b) − mean(a)`` from the bounded test by betting, valid at every n on a declared range.

    Each end is a one-sided bound at ``(1 − confidence) / 2``, so each one-sided claim read off it errs at most that
    often for every distribution on the range — the guarantee a t interval cannot give coarse, skewed values,
    where a regression that broke one case in ten leaves a sample of agreeing cases a third of the time.

    Paired, the bounds are :func:`bounded_mean_lower_bound`'s on the differences, which lie within ± the range's
    width. Unpaired, each arm's mean is bounded on the range at half that rate (Bonferroni), and the difference's
    bound is the gap between them: wider, and valid with no assumption about how the two arms relate.

    **A prefix of a bet fixed for N cases** (``planned_n``, paired only): the pairs are bet on in the order given,
    which the caller fixed before the first was seen (:func:`bet_order` over the planned cases), and every stake is
    tuned to N. The interval over the first k ≤ N pairs is then the k-th of one confidence sequence: it covers at every
    k at once, so a reading stopped at any k, on any rule, keeps its level (Ville's inequality). At k = N it is the
    interval with no ``planned_n`` over the same pairs listed in case order, number for number.

    **The mixture bet's** (``mixture``, paired only): every difference the two-sided mixture
    (:func:`bounded_separation_p` with ``mixture``) has not rejected at ``1 − confidence`` over the pairs in the
    order given, the order the cases were added. One wealth process gives both, so the interval excludes zero exactly
    where that test's p is at most ``1 − confidence``; and it is one reading of a confidence sequence that covers at
    every count at once, so cases may be added and it read again as often as wanted at the coverage it states. None
    where the sequence has excluded every difference, which happens at most ``1 − confidence`` of the time.

    :param sample_a: The control's per-case values, in a fixed case order.
    :param sample_b: The arm's, aligned with ``sample_a`` when ``paired``.
    :param paired: Whether the two are one-to-one on the same cases.
    :param value_range: The reading's declared inclusive bounds.
    :param confidence: The two-sided coverage.
    :param planned_n: The cases the bet was fixed for before the first pair, the pairs given in the order bet on;
        None for a bet over these pairs alone, in :func:`bet_order` of their count.
    :param mixture: Read the mixture bet's interval, over the pairs in the order given.
    :return: ``(low, high)``, or None with fewer than two values a side, or a value outside the declared range.
    :raises ValueError: ``planned_n`` on an unpaired reading, or below the pairs given; ``mixture`` unpaired or with
        ``planned_n``.
    """
    _check_planned(planned_n, paired=paired, given=len(sample_b))
    _check_mixture(mixture, planned_n=planned_n, paired=paired)
    if len(sample_a) < 2 or len(sample_b) < 2:
        return None
    low, high = exact_decimal(value_range[0]), exact_decimal(value_range[1])
    a = [exact_decimal(v) for v in sample_a]
    b = [exact_decimal(v) for v in sample_b]
    if _floats_inside((*sample_a, *sample_b), low, high) is None and any(not low <= v <= high for v in (*a, *b)):
        return None
    tail = (1.0 - confidence) / 2.0
    if paired:
        width = float(high - low)
        diffs = [y - x for x, y in zip(a, b)]
        if mixture:
            kept = _hedged_interval(_scaled_to_unit(diffs, (-width, width), ordered=True), 1.0 - confidence)
            return None if kept is None else (-width + 2.0 * width * kept[0], -width + 2.0 * width * kept[1])
        return _bounded_mean_interval(diffs, (-width, width), alpha=tail, planned_n=planned_n)
    bounds = (float(low), float(high))
    low_a, high_a = _bounded_mean_interval(a, bounds, alpha=tail / 2.0)
    low_b, high_b = _bounded_mean_interval(b, bounds, alpha=tail / 2.0)
    return low_b - high_a, high_b - low_a


def guardrail_decision(
    control: Sequence[float],
    contrast: Sequence[float],
    *,
    paired: bool,
    margin: float | None,
    higher_is_better: bool,
    value_range: tuple[float, float] | None = None,
) -> GuardrailVerdict:
    """Decide one guardrail for an arm against the control: held, breached or undecided — non-inferiority.

    The bar rule (:func:`interval_clears`) read on the difference instead of a level: an interval on
    ``mean(contrast) − mean(control)`` at :data:`INTERVAL_LEVEL`, against a line at zero change less the margin
    on the worse side. ``held`` when the whole interval is on the good side of it — the arm is shown no worse
    than the control by more than the margin; ``breached`` when the whole interval is beyond it; ``undecided``
    when it straddles the line or no interval exists. With no margin the line is zero change itself, so
    ``held`` needs the arm shown no worse at all. Each one-sided claim errs at most 2.5% of the time.

    **On a declared range the interval is the bounded test's** (:func:`bounded_difference_interval`), which holds
    that rate for every distribution on the range at every n. The t interval this read until then did not: on
    coarse, skewed values at the margin (a rare 4-point drop on a 1-5 scale, a pass/fail regression that broke
    one case in four) it read ``held`` up to 9.5% of the time against the nominal 2.5%. The price is the truth
    about coarse data: no valid test shows a rare large drop absent from a few agreeing cases.

    **With no declared range ``held`` is never read** (:data:`GUARDRAIL_HELD_NEEDS_RANGE`): no test of a mean holds
    its error rate there (Bahadur and Savage 1956), and ``held`` is a claim of safety. The t interval
    (:func:`difference_interval`) is still read for a breach, which blocks an arm rather than clearing one; a
    reading the t interval would have called held is ``undecided``, saying why and naming the remedy.

    :param control: The control's per-case values, in a fixed case order.
    :param contrast: The arm's, aligned with ``control`` when ``paired``.
    :param paired: Whether the two are one-to-one on the same cases.
    :param margin: The reading's declared margin, in its units, or None when it declares none.
    :param higher_is_better: Which way is better on the reading.
    :param value_range: The reading's declared inclusive bounds, or None when it declares none.
    :return: The decision, the interval it read (None when none exists), the interval's basis, and the refusal when
        the rule itself declined to decide.
    """
    if value_range is not None:
        interval = bounded_difference_interval(control, contrast, paired=paired, value_range=value_range)
        if interval is None:
            refusal = GUARDRAIL_OUTSIDE_RANGE if len(control) >= 2 and len(contrast) >= 2 else None
            return GuardrailVerdict("undecided", None, None, refusal)
        cleared = interval_clears(interval, 0.0, margin=margin, higher_is_better=higher_is_better)
        decision: GuardrailDecision = "undecided" if cleared is None else ("held" if cleared else "breached")
        return GuardrailVerdict(decision, interval, "bounded")
    t_interval = difference_interval(list(control), list(contrast), paired=paired)
    if t_interval is None:
        return GuardrailVerdict("undecided", None, None)
    cleared = interval_clears(t_interval, 0.0, margin=margin, higher_is_better=higher_is_better)
    if cleared is False:
        return GuardrailVerdict("breached", t_interval, "t")
    return GuardrailVerdict("undecided", t_interval, "t", GUARDRAIL_HELD_NEEDS_RANGE)


def guardrail_whichever_way(
    decide: Callable[[tuple[list[float], list[float], bool]], GuardrailVerdict],
    samples: tuple[list[float], list[float], bool],
    counts: tuple[ReadingCounts | None, ReadingCounts | None],
) -> tuple[GuardrailVerdict, bool]:
    """A guardrail decided so that no trial it was not read on could undo it: over the trials read, and with the unread
    ones at each end of the reading (:func:`unread_samples`). It is held, or breached, only where all three say so, and
    its interval covers all three: an arm whose judge could not tell on its unsafe answers holds nothing by the safe
    ones alone. A bundle's guardrails and the frontier's boundary pillar are both decided here.

    :param decide: The guardrail, decided on the control's sample, the arm's and whether they are paired.
    :param samples: The samples over the trials read, and whether they are paired.
    :param counts: The control's trials on the reading and the arm's; None on a side with none to count.
    :return: The verdict, and whether the unread trials alone keep it undecided.
    """
    graded = decide(samples)
    ours, theirs = counts
    ends = None if ours is None or theirs is None else unread_samples(ours, theirs)
    if ends is None or graded.interval is None:
        return graded, False
    each = [decide(end) for end in ends]
    verdict = graded._replace(interval=covering_interval([graded.interval, *(one.interval for one in each)]))
    if all(one.decision == graded.decision for one in each):
        return verdict, False
    return verdict._replace(decision="undecided"), graded.decision != "undecided"


def unseen_share(cases: int) -> float:
    """Of cases like those read, the most that could be of a kind none of them was: the one-sided 95% bound on a count of
    none, exact (``1 - 0.05 ** (1 / cases)``, about 3 in ``cases``).

    Reading it again as cases are added costs nothing: the bound is wrong only where every case up to the first count it
    would be wrong at came out clear, and that happens at most 5% of the time however many later counts are read.

    :param cases: The cases read, at least one, none of which was of the kind.
    :return: The share, over 0 and under 1.
    """
    return 1.0 - math.pow(SIGNIFICANCE_ALPHA, 1.0 / cases)


class CasesRead(NamedTuple):
    """One arm's cases on a reading that must never get worse, each case's value a mean over its trials.

    :ivar values: Each case's value over the trials read on it.
    :ivar worst: The same with each trial that gave no reading at the reading's worst; a case with one is left out where
        nothing bounds what it would have read.
    :ivar best: The same at its best.
    """

    values: Mapping[str, float]
    worst: Mapping[str, float]
    best: Mapping[str, float]


def _falls_short(value: float, against: float, *, higher_is_better: bool) -> bool:
    """Whether a case's value is on the worse side of another, past what rounding a mean of the same trials leaves."""
    if math.isclose(value, against, rel_tol=1e-9, abs_tol=1e-12):
        return False
    return value < against if higher_is_better else value > against


class CasesWorse(NamedTuple):
    """The cases an arm did worse on than the control, read on both, by id, the one it fell furthest on first and ties in
    the cases' order.

    :ivar shown: Those it did worse on whatever the trials with no reading would have read.
    :ivar in_doubt: Those it did worse on as read, where such a trial could undo it.
    """

    shown: list[str]
    in_doubt: list[str]


def cases_worse(control: CasesRead, contrast: CasesRead, *, higher_is_better: bool) -> CasesWorse:
    """The cases an arm did worse on than the control: what a guardrail that must never get worse counts, with no allowance
    for luck.

    :param control: The control's cases.
    :param contrast: The arm's.
    :param higher_is_better: Which way is better on the reading.
    :return: The cases it is shown worse on, and those in doubt.
    """
    worse = [
        case
        for case in sorted(control.values.keys() & contrast.values.keys())
        if _falls_short(contrast.values[case], control.values[case], higher_is_better=higher_is_better)
    ]
    worse.sort(key=lambda case: -abs(contrast.values[case] - control.values[case]))
    shown = [
        case
        for case in worse
        if case in control.worst
        and case in contrast.best
        and _falls_short(contrast.best[case], control.worst[case], higher_is_better=higher_is_better)
    ]
    settled = set(shown)
    return CasesWorse(shown, [case for case in worse if case not in settled])


def cases_short(values: Iterable[float], best: float, *, higher_is_better: bool) -> int:
    """How many cases fell short of a reading's best: on a check, those it failed at least once.

    :param values: Each case's value.
    :param best: The end of the reading's range that is better.
    :param higher_is_better: Which way is better on the reading.
    :return: The count.
    """
    return sum(1 for value in values if _falls_short(value, best, higher_is_better=higher_is_better))


class SeparationTest(NamedTuple):
    """What :func:`separation_test` came to: the two-sided p where a test ran, and why none did where one was refused.

    ``p`` is None either because no test can run at all (``refusal`` None: too few values, or a spread that vanishes
    in floating point — untested) or because the rule refuses to read a move with no spread on a reading that
    declares no range (``refusal`` says so and names the remedy — read ``not_separated``, never separated).
    """

    p: float | None
    #: ``"t"`` (the t-test on values with spread), ``"bounded"`` (the bounded test by betting on the declared range,
    #: where the values have no spread), ``"identical"`` (no gap and no spread: p is 1), or None where no test ran.
    basis: Literal["t", "bounded", "identical"] | None
    refusal: str | None = None


def separation_test(
    sample_a: Sequence[float | Fraction],
    sample_b: Sequence[float | Fraction],
    *,
    paired: bool,
    value_range: tuple[float, float] | None = None,
    mixture: bool = False,
) -> SeparationTest:
    """The separation test between two samples: the t-test where the values have spread, the bounded test where not.

    :func:`composite_significance`'s p — paired t on shared per-case values, Welch otherwise — wherever the values
    have spread. **Where they have none** (every paired difference one nonzero amount, or two unpaired sides each
    constant and different) no t exists, and:

    - **on a declared range the bounded test by betting decides** (:func:`bounded_separation_p`), which holds α for
      every distribution on the range at every n;
    - **with no range nothing can** (:data:`UNIFORM_MOVE_NEEDS_RANGE`): the move reads ``not_separated``, with the
      refusal naming the remedy.

    The exact sign-flip p this read until #597 (``2^(1 − n)``) is a test of symmetry, not of the mean, and a
    uniform move is exactly where the two part: a judge whose mean did not move (+1 four times in five, −4 the
    fifth) gives twenty cases all at +1 about one time in 87, where the sign flip states one in 524,288. So it
    called a uniform move separated far more often than α under a null of no change in the mean.

    **Read by the mixture bet** (``mixture``, paired, on a declared range): the bounded test decides whatever the
    spread, by the hedged mixture over the pairs in the order given (:func:`bounded_separation_p` with ``mixture``),
    so its p keeps α however often cases are added and it is read again; no t-test runs.

    Identical values on both sides (no gap, no spread) read p = 1. **The spread is decided on exact values**
    (:func:`exact_decimal`): over floats a constant shift such as ``i/10`` against ``i/10 + 0.5`` carries a residue
    a t-test reads as a tiny, perfectly consistent spread, with a p near 1e-113.

    :param sample_a: One side's per-case values.
    :param sample_b: The other's, aligned with ``sample_a`` when ``paired``.
    :param paired: Whether the two are one-to-one on the same cases.
    :param value_range: The reading's declared inclusive bounds, or None when it declares none.
    :param mixture: Read the bounded mixture bet, over the pairs in the order given, whatever the spread.
    :return: The :class:`SeparationTest`.
    :raises ValueError: ``mixture`` unpaired, or with no declared range.
    """
    if not mixture:
        spread = _certain_spread_floats(sample_a, sample_b, paired=paired)
        if spread is not None:
            t_p = composite_significance(spread[0], spread[1], paired=paired).p_value
            return SeparationTest(t_p, None if t_p is None else "t")
    return _separation_test_exact(sample_a, sample_b, paired=paired, value_range=value_range, mixture=mixture)


def _certain_spread_floats(
    sample_a: Sequence[float | Fraction], sample_b: Sequence[float | Fraction], *, paired: bool
) -> tuple[list[float], list[float]] | None:
    """The floats :func:`separation_test`'s t-test reads, where the two samples certainly have spread
    (:func:`_spread_is_certain`); else None, and the exact read decides.

    Only samples of plain floats, of lengths a test reads: the exact read parses each as :func:`exact_decimal`, the
    float nearest that decimal is the float itself (the shortest decimal round-trips), and the one float the parse
    changes is ``-0.0``, which ``+ 0.0`` makes ``0.0`` as the parse does. A non-finite float is never screened
    (:func:`_spread_is_certain`), so the exact read meets it and raises as before; any other type goes to the exact
    read too.
    """
    if len(sample_a) < 2 or len(sample_b) < 2 or (paired and len(sample_a) != len(sample_b)):
        return None
    if {*map(type, sample_a), *map(type, sample_b)} != {float}:
        return None
    a = [float(x) + 0.0 for x in sample_a]
    b = [float(y) + 0.0 for y in sample_b]
    return (a, b) if _spread_is_certain(a, b, paired=paired) else None


def _separation_test_exact(
    sample_a: Sequence[float | Fraction],
    sample_b: Sequence[float | Fraction],
    *,
    paired: bool,
    value_range: tuple[float, float] | None,
    mixture: bool,
) -> SeparationTest:
    """:func:`separation_test` read on exact values throughout, with no float screen: what the screen must agree
    with."""
    _check_mixture(mixture, paired=paired)
    if mixture and value_range is None:
        raise ValueError("a mixture bet reads a declared range: give value_range with mixture")
    _require_exact(sample_a)
    _require_exact(sample_b)
    if len(sample_a) < 2 or len(sample_b) < 2 or (paired and len(sample_a) != len(sample_b)):
        return SeparationTest(None, None)
    if paired and not mixture and _differences_vary(sample_a, sample_b):
        # Spread, so the t-test reads it: on the floats themselves, which are their exact decimals read back.
        t_p = composite_significance([float(x) for x in sample_a], [float(y) for y in sample_b], paired=True).p_value
        return SeparationTest(t_p, None if t_p is None else "t")
    a = [exact_decimal(x) for x in sample_a]
    b = [exact_decimal(y) for y in sample_b]
    exact = no_spread_p(a, b, paired=paired)
    if exact == 1.0:
        return SeparationTest(1.0, "identical")
    if mixture and value_range is not None:
        bet = bounded_separation_p(a, b, paired=True, value_range=value_range, mixture=True)
        if bet is not None:
            return SeparationTest(bet, "bounded")
        return SeparationTest(None, None, UNIFORM_MOVE_OUTSIDE_RANGE if exact is not None else None)
    if exact is not None:
        if value_range is None:
            return SeparationTest(None, None, UNIFORM_MOVE_NEEDS_RANGE)
        p = bounded_separation_p(a, b, paired=paired, value_range=value_range)
        return SeparationTest(None, None, UNIFORM_MOVE_OUTSIDE_RANGE) if p is None else SeparationTest(p, "bounded")
    # The spread is exactly nonzero, so the t statistic exists unless its float residue vanishes.
    t_p = composite_significance([float(x) for x in a], [float(y) for y in b], paired=paired).p_value
    return SeparationTest(t_p, None if t_p is None else "t")


def _require_exact(sample: Sequence[float | Fraction]) -> None:
    """Raise wherever reading a value exactly (:func:`exact_decimal`) would: every finite float has an exact decimal, so
    only the rest are read here.

    :raises ValueError: A value that is not a number (``nan``, an infinity).
    """
    if _finite_floats(sample):
        return
    for value in sample:
        if type(value) is not float or not math.isfinite(value):
            exact_decimal(value)


def _differences_vary(sample_a: Sequence[float | Fraction], sample_b: Sequence[float | Fraction]) -> bool:
    """Whether two aligned samples' paired differences, each value read exactly (:func:`exact_decimal`), are not one
    amount: some difference lies further from the first than the rounding their operands carry
    (:func:`_rounding_tolerance`). The one rule of a paired spread: :func:`no_spread_p` paired is None exactly where
    this is True, and :func:`separation_test` asks it first, over the values as given.

    Read one pair at a time, so values with spread are told apart at the second pair rather than after reading every
    value exactly. Floats or their exact decimals give the same answer: the tolerance over the floats is the one over
    their exact values read back (a float's shortest decimal round-trips to it), and an exact value reads as itself.
    """
    tolerance = _rounding_tolerance(sample_a, sample_b)
    first = exact_decimal(sample_b[0]) - exact_decimal(sample_a[0])
    return any(
        abs((exact_decimal(y) - exact_decimal(x)) - first) > tolerance for x, y in zip(sample_a, sample_b, strict=False)
    )


def separation_p(
    sample_a: Sequence[float | Fraction],
    sample_b: Sequence[float | Fraction],
    *,
    paired: bool,
    value_range: tuple[float, float] | None = None,
) -> float | None:
    """The two-sided p of the separation test between two samples (:func:`separation_test`), where one ran.

    :param sample_a: One side's per-case values.
    :param sample_b: The other's, aligned with ``sample_a`` when ``paired``.
    :param paired: Whether the two are one-to-one on the same cases.
    :param value_range: The reading's declared inclusive bounds, or None when it declares none.
    :return: The p, or ``None`` where no test ran: fewer than two values a side, paired samples of different lengths,
        a spread that vanishes in floating point, or no spread on a reading with no declared range (or with a value
        outside it) — :func:`separation_test`'s ``refusal`` says which of the last two.
    """
    return separation_test(sample_a, sample_b, paired=paired, value_range=value_range).p


#: What a change between two paired samples reads as — see :class:`ChangeVerdict`.
ChangeLabel = Literal["improved", "regressed", "equivalent", "below_threshold", "not_separated", "untested"]


class ChangeVerdict(NamedTuple):
    """Whether the change between two paired samples is a real regression/improvement.

    A change earns a directional label only when it is BOTH statistically
    significant (a significant paired decline is the regression definition)
    AND large enough to clear a magnitude threshold — the joint gate that keeps a
    tiny-but-significant wobble in a large sample from reading as a regression. The
    numbers are carried so a surface can disclose the test and thresholds beside
    the label rather than presenting a bare verdict (descriptive, not an alert).

    **A move that misses significance is not "no change".** At two to six cases almost
    nothing is significant, so a label claiming stability there would be the default
    claim and a false one. "No meaningful change" is a claim of its own, made only by an
    equivalence test (TOST, Lakens 2017) against the measure's declared margin, and never
    without one.

    ``label`` is one of:

    - ``"regressed"`` — significant, over threshold, in the worse direction.
    - ``"improved"`` — significant, over threshold, in the better direction.
    - ``"equivalent"`` — no directional label, and the move is shown to lie inside ± the
      measure's declared margin: both one-sided tests reject at α, which is the 90% interval
      on the paired difference sitting inside the margin. The one label that claims no
      meaningful change.
    - ``"below_threshold"`` — significant, but under the caller's magnitude gate, and not
      shown equivalent: a real move too small to flag, never a claim of no change.
    - ``"not_separated"`` — not significant and not shown equivalent: the data cannot tell
      this move from noise, in either direction. Says nothing about whether it changed. Also
      where every case moved by the same nonzero amount on a measure that declares no range:
      no test of the mean can call that, and ``not_separated_reason`` says so and names the remedy.
    - ``"untested"`` — no test could decide: fewer than two pairs, or a spread that vanishes in
      floating point. The engine-wide word for an undecidable reading, the one
      :func:`level_difference` and the pivot use; it says nothing about whether the measure changed.
    """

    label: ChangeLabel
    delta: float | None
    relative_delta: float | None
    significant: bool | None
    exceeds_threshold: bool | None
    hedges_g: float | None
    n_pairs: int
    #: The p the verdict was thresholded against, carried for the same reason the
    #: effect size is: a label a reader cannot check is an assertion. The t-test's p,
    #: or where the paired differences have no spread the bounded test's on the declared
    #: range (:func:`separation_test`). ``None`` when the verdict is ``untested``, and
    #: where ``not_separated_reason`` says no test ran.
    p_value: float | None = None
    #: The margin the equivalence test runs against, in the measure's units — the
    #: measure's declared materiality threshold. ``None`` when none was declared, and
    #: then no equivalence test ran and no label claims one. Declared with no range, no
    #: test ran either, and ``equivalence_untested_reason`` says so.
    equivalence_margin: float | None = None
    #: The TOST p: the larger of the two one-sided p's, thresholded at α — each the bounded
    #: test's on the measure's declared range (:func:`paired_equivalence`). ``None`` wherever no equivalence test could decide — no
    #: margin, no declared range, fewer than two pairs, or a difference outside the declared range.
    equivalence_p: float | None = None
    #: Why a measure with a margin was not tested for equivalence at all: it declares no range
    #: (:data:`EQUIVALENCE_NEEDS_RANGE`, which names the remedy). ``None`` otherwise.
    equivalence_untested_reason: str | None = None
    #: Why the move reads ``not_separated`` with no test run: every case moved by the same amount and the
    #: measure declares no range (:data:`UNIFORM_MOVE_NEEDS_RANGE`, which names the remedy), or a value lies
    #: outside it (:data:`UNIFORM_MOVE_OUTSIDE_RANGE`). ``None`` otherwise.
    not_separated_reason: str | None = None


#: The largest fraction of its capital :func:`bounded_mean_p` stakes on one case: the betting fraction is capped
#: at this share of the most the bet could stake without risking ruin on a case at the bottom of the range.
#: Waudby-Smith and Ramdas suggest 1/2 or 3/4; 0.9 was chosen by simulation over the coarse supports the engine
#: produces (pass/fail and 1-5 differences, 5 to 50 pairs), where it reached equivalence at the fewest pairs
#: on agreeing and on noisy samples alike. The cap moves power only: any cap below 1 is valid.
_BET_CAP = 0.9


def bounded_mean_p(
    values: Sequence[float | Fraction],
    null_mean: float | Fraction,
    value_range: tuple[float, float],
    *,
    alpha: float = SIGNIFICANCE_ALPHA,
    planned_n: int | None = None,
    mixture: bool = False,
) -> float:
    """The one-sided p for H0 ``E[X] ≤ null_mean`` against ``E[X] > null_mean``, for any ``X`` inside ``value_range``.

    A test by betting (Waudby-Smith and Ramdas, "Estimating means of bounded random variables by betting",
    JRSS-B 2024, the predictable plug-in bet): rescaled to ``[0, 1]``, each value in turn multiplies a capital
    of 1 by ``1 + λ (x − m)``, where ``m`` is the rescaled null mean and the stake ``λ`` is set from the values
    before it, ``min(sqrt(2 ln(1/α) / (n σ̂²)), cap / m)``, with ``σ̂²`` their regularised variance. Under H0
    the capital is a nonnegative supermartingale started at 1, so by Ville's inequality it ever reaches ``1/α``
    with probability at most α, and the p is ``1 / max capital``. **That holds at every n and for every
    distribution on the range** — a two-point lattice, a pass/fail difference, a 1-5 difference with a rare
    four-point drop — which is what a t-test on coarse values cannot promise: it reads a sample of agreeing
    cases as having no spread, when a regression that broke one case in ten leaves ten agreeing cases one time
    in three.

    **The values are bet on in a pseudo-random order fixed by their count alone** (:func:`bet_order`), never
    the order they are passed in. The guarantee needs the order independent of the values, and the order cases
    arrive in is not: a caller lists its hard cases together, and case ids sort by that listing. Bet in that
    order, a run of agreeing cases ahead of the drops lifts the capital to its maximum before the drops are
    seen: twelve leaks listed last of fifty read an interval on the difference of ``[-0.107, -0.095]`` around a
    true ``-0.24``. A fixed shuffle keeps the test reproducible and makes any listing order an equally valid one.

    **A bet fixed for N cases before the first** (``planned_n``): the values are bet on in the order given, which the
    caller fixed before any was seen (:func:`bet_order` of N over the planned cases, read in that order), and each
    stake is tuned to N in place of the count given. The p over the first k ≤ N values is then the capital of one
    supermartingale read at k, so a reading stopped at any k, on any rule declared or not, keeps its α: Ville's
    inequality bounds the chance it EVER reaches ``1/α``. Two bets on one prefix (one tuned to k, the next to k + 1,
    each reshuffled) are two tests, and stopping at the first that separates is optional stopping; one bet is not.
    At k = N the p is the one with no ``planned_n`` over the same values listed in case order.

    **A mixture stake, fixed for no count** (``mixture``): the values are bet on in the order given (the order the
    cases were added, which the caller fixed before their values were seen) and the capital is the weighted mean of
    :data:`_MIXTURE_STAKES` bets, each staking a fixed share ``j / D`` of the cap on every value
    (:func:`_mixture_log_path`; Waudby-Smith and Ramdas 2024, §5.6, "diversified Kelly"). An average of nonnegative
    supermartingales started at 1 is one, and no stake depends on a declared N, on α or on how many values follow,
    so the p over the first k values is that one capital read at k, for every k at once: cases may be added and the
    p read again as often as wanted, and it keeps its α (Ville's inequality). ``alpha`` and ``planned_n`` play no
    part; ``planned_n`` with it is refused.

    :param values: The observations, each inside ``value_range``.
    :param null_mean: The largest mean H0 allows.
    :param value_range: The declared inclusive bounds every observation lies in.
    :param alpha: The level the stake is tuned for.
    :param planned_n: The cases the bet was fixed for before its first value, the values given in the order bet on;
        None for a bet over these values alone, in :func:`bet_order` of their count.
    :param mixture: Bet with the mixture stake, in the order given, valid at every k at once.
    :return: The p, in ``[0, 1]``.
    :raises ValueError: The range is empty, a value lies outside it, there are more values than ``planned_n``, or
        ``planned_n`` is given with ``mixture``.
    """
    _check_mixture(mixture, planned_n=planned_n)
    low, high = exact_decimal(value_range[0]), exact_decimal(value_range[1])
    scaled = _scaled_to_unit(values, value_range, planned_n=planned_n, ordered=mixture)
    m = float((exact_decimal(null_mean) - low) / (high - low))
    if mixture:
        return _capital_p(_mixture_log_path(scaled, m))
    horizon = len(scaled) if planned_n is None else planned_n
    return _betting_p(scaled, m, alpha, horizon)


def _check_mixture(mixture: bool, *, planned_n: int | None = None, paired: bool = True) -> None:
    """Refuse a mixture bet read with a ``planned_n`` (the mixture is fixed for no count) or unpaired (an unpaired
    reading's cut between the two means moves with each case read, so no one capital is read again).

    :raises ValueError: Either.
    """
    if not mixture:
        return
    if planned_n is not None:
        raise ValueError("a mixture bet is fixed for no count of cases: give planned_n or mixture, not both")
    if not paired:
        raise ValueError("a mixture bet is read paired: an unpaired reading's cut moves with each case")


def _check_toward(toward: float, *, mixture: bool) -> None:
    """Refuse a declared direction's share that is no share (the capital must ride on both sides, or one side's
    supermartingale would start at zero), or one given to a bet that is not the mixture.

    :raises ValueError: Either.
    """
    if not 0.0 < toward < 1.0:
        raise ValueError(f"toward is the share of the capital on one side, strictly between 0 and 1, not {toward}")
    if toward != 0.5 and not mixture:
        raise ValueError("a declared direction tilts the mixture bet: give toward with mixture")


def bet_evidence(
    sample_a: Sequence[float | Fraction], sample_b: Sequence[float | Fraction], *, value_range: tuple[float, float]
) -> tuple[float, float] | None:
    """The graded evidence the mixture bet holds over paired samples read in the order given: the capital, now, of the
    upward bet (that ``mean(b) > mean(a)``) and of the downward one, each the mixture of :func:`_mixture_log_path` on
    the differences, rescaled from ± the range's width.

    Each is an e-value against no difference in the means: under it, its expected value is at most 1 at any count of
    pairs, read at any stop, and it ever reaches ``c`` at most ``1/c`` of the time (Ville's inequality). It is the
    current capital, not its running maximum: evidence can fall as pairs are added, and the reading says so. The
    decision on the same pairs is :func:`bounded_separation_p` with ``mixture``, whose p is one over the most the
    hedged capital ever reached; :data:`EVIDENCE_STEPS` grade these figures in words.

    :param sample_a: The control's per-case values, in the order bet on.
    :param sample_b: The arm's, aligned with ``sample_a``.
    :param value_range: The reading's declared inclusive bounds.
    :return: ``(upward, downward)``, each at least 0; None with fewer than two pairs, samples of different lengths, or
        a value outside the declared range.
    """
    paths = _mixture_paths(sample_a, sample_b, value_range=value_range)
    return None if paths is None else (math.exp(paths[0][-1]), math.exp(paths[1][-1]))


def advice_path(
    sample_a: Sequence[float | Fraction],
    sample_b: Sequence[float | Fraction],
    *,
    value_range: tuple[float, float],
    bar: float,
    margin: float = 0.0,
) -> list[bool] | None:
    """Whether the advice says switch from ``a`` to ``b`` after each pair, over paired samples read in the order given.

    The advice says switch once the upward evidence against a mean difference of ``-margin`` (the mixture of
    :func:`_mixture_log_path` on the differences, as :func:`bet_evidence` reads it at a margin of 0) has *reached*
    ``bar`` at some count so far, as a decision stands from where its capital reached 1/α; and it withdraws while ``b``
    is no longer ahead of ``a`` less the margin, or while the downward evidence against that same difference has
    reached ``bar`` now. Read off the path, a reader who looks once gets the advice a reader who looked after every pair
    would have got.

    A comparison's family lets a standing decision lead it (``FamilyComparison.advice``): decided better reads switch and
    decided worse keep, whatever this path says.

    **Its promise.** Under any mean difference at or below ``-margin`` the upward mixture is a nonnegative
    supermartingale started at 1, so its running maximum reaches ``bar`` at most ``1/bar`` of the time, at every count,
    for every distribution on the range (Ville's inequality): the advice says switch to a ``b`` that is not better
    (worse by more than the margin) at most one time in ``bar``, however often it is read. Nothing bounds how often it
    keeps a ``b`` that is better: that is the price of the promise.

    :param sample_a: The control's per-case values, in the order bet on.
    :param sample_b: The arm's, aligned with ``sample_a``, the side whose rising mean the advice switches to.
    :param value_range: The reading's declared inclusive bounds.
    :param bar: The evidence the advice switches at (:data:`ADVICE_BARS`, once for each comparison read together).
    :param margin: How far below ``a`` the declared question lets ``b`` fall, in the reading's units; 0 for a question
        that asks whether ``b`` does better.
    :return: The advice after each pair (True for switch), in order; None with fewer than two pairs, samples of
        different lengths, a value outside the declared range, or a margin as wide as the range.
    :raises ValueError: ``bar`` is not above 1, or ``margin`` is negative.
    """
    if bar <= 1.0:
        raise ValueError(f"an advice bar is evidence above 1, which a fair bet holds at the start, not {bar}")
    if margin < 0.0:
        raise ValueError(f"a margin is how far the arm may fall below the control, never below 0, not {margin}")
    a = [exact_decimal(v) for v in sample_a]
    b = [exact_decimal(v) for v in sample_b]
    if len(a) < 2 or len(a) != len(b):
        return None
    low, high = exact_decimal(value_range[0]), exact_decimal(value_range[1])
    if high <= low or any(not low <= v <= high for v in (*a, *b)):
        return None
    width = float(high - low)
    if margin >= width:
        return None
    diffs = [y - x for x, y in zip(a, b)]
    scaled = _scaled_to_unit(diffs, (-width, width), ordered=True)
    # The null difference -margin, rescaled onto [0, 1] as the differences are.
    null = (width - margin) / (2.0 * width)
    up = _mixture_log_path(scaled, null)
    down = _mixture_log_path([1.0 - z for z in scaled], 1.0 - null)
    threshold = math.log(bar)
    advice, reached, total = [], -math.inf, Fraction(0)
    floor = -exact_decimal(margin)
    for index, (u, d, diff) in enumerate(zip(up, down, diffs)):
        reached = max(reached, u)
        total += diff
        ahead = total / (index + 1) > floor
        advice.append(reached >= threshold and ahead and d < threshold)
    return advice


def bet_decided_at(
    sample_a: Sequence[float | Fraction],
    sample_b: Sequence[float | Fraction],
    *,
    value_range: tuple[float, float],
    toward: float = 0.5,
    alpha: float = SIGNIFICANCE_ALPHA,
) -> tuple[int, bool, float] | None:
    """When the mixture bet over paired samples read in the order given decided, staked ``toward`` the upward side as
    :func:`bounded_separation_p` stakes it: the count of pairs at which its capital first reached ``1/alpha``, whether
    the upward side carried it there (``mean(b) > mean(a)``), and that side's own capital then, the evidence it had
    reached. A decision stands once made (its p is one over the most the capital ever reached), however the capital
    moves after it.

    :param sample_a: The control's per-case values, in the order bet on.
    :param sample_b: The arm's, aligned with ``sample_a``.
    :param value_range: The reading's declared inclusive bounds.
    :param toward: The share of the capital staked on ``mean(b) > mean(a)``.
    :param alpha: The level the capital is read at.
    :return: ``(pairs, upward, evidence)``; None where the capital never reached ``1/alpha``, or the samples cannot be
        read (as :func:`bet_evidence`).
    """
    _check_toward(toward, mixture=True)
    paths = _mixture_paths(sample_a, sample_b, value_range=value_range)
    if paths is None:
        return None
    up, down = paths
    threshold = math.log(1.0 / alpha)
    log_up, log_down = math.log(toward), math.log1p(-toward)
    for index, hedged in enumerate(_log_add_exps([u + log_up for u in up], down, log_down)):
        if hedged >= threshold:
            upward = up[index] + log_up >= down[index] + log_down
            return index + 1, upward, math.exp(up[index] if upward else down[index])
    return None


def bet_reached(
    sample_a: Sequence[float | Fraction],
    sample_b: Sequence[float | Fraction],
    *,
    value_range: tuple[float, float],
    upward: bool,
) -> float | None:
    """The most the even hedge of the mixture bet ever held over paired samples read in the order given, at a read where one
    side carried it: that ``mean(b) > mean(a)`` (``upward``), or that it is below. It reaches ``1/alpha`` exactly where
    :func:`bet_decided_at` first decides for a side, or later, at a read that side led; and it is never more than the most the
    hedge held at all, so versions alike in the mean ever bring it to ``c`` at most ``1/c`` of the time.

    :param sample_a: The control's per-case values, in the order bet on.
    :param sample_b: The arm's, aligned with ``sample_a``.
    :param value_range: The reading's declared inclusive bounds.
    :param upward: The side.
    :return: The capital, 1 where that side never led; None where the samples cannot be read (as :func:`bet_evidence`).
    """
    paths = _mixture_paths(sample_a, sample_b, value_range=value_range)
    if paths is None:
        return None
    up, down = paths
    log_half = math.log(0.5)
    hedged = _log_add_exps([u + log_half for u in up], down, log_half)
    led = [held for held, above, below in zip(hedged, up, down, strict=True) if (above >= below) == upward]
    return math.exp(min(max(led, default=0.0), _MOST_LOG_EVIDENCE))


def _mixture_paths(
    sample_a: Sequence[float | Fraction], sample_b: Sequence[float | Fraction], *, value_range: tuple[float, float]
) -> tuple[list[float], list[float]] | None:
    """The log capital of the mixture bet's two sides after each pair, against no difference in the means: that ``b`` is
    above, and that it is below. None with fewer than two pairs, samples of different lengths, or a value outside the
    declared range."""
    a = [exact_decimal(v) for v in sample_a]
    b = [exact_decimal(v) for v in sample_b]
    if len(a) < 2 or len(a) != len(b):
        return None
    low, high = exact_decimal(value_range[0]), exact_decimal(value_range[1])
    if high <= low or any(not low <= v <= high for v in (*a, *b)):
        return None
    width = float(high - low)
    scaled = _scaled_to_unit([y - x for x, y in zip(a, b)], (-width, width), ordered=True)
    return _mixture_log_path(scaled, 0.5), _mixture_log_path([1.0 - z for z in scaled], 0.5)


#: How hard the direction bet stakes on a case, as the multiples of its gap :func:`direction_bet` averages over: the least
#: pay where many cases each move a little, ``16`` where a few move a lot. Any fixed set is valid. On cases run once every
#: gap is a whole case, and a stake too big for the difference loses more on the cases that fall the other way than it wins,
#: so its evidence shrinks as cases are added: from 60%, ``1/4`` gains on a drop of 5.5 points or more, ``1`` only from 21.
_DIRECTION_SIZES = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0)

#: The most two cases' gaps, or a sum of them, sit apart and still count as the same: a third off by a float's last digits
#: is a third.
_SAME_GAP = 1e-9

#: The most evidence stored, as a log: a thousand agreeing cases would otherwise run past what a float holds.
_MOST_LOG_EVIDENCE = 700.0

#: How many times the direction bet's interval halves the bracket each of its ends is searched for in: to a millionth of a
#: point, past any digit printed.
_DIRECTION_HALVINGS = 28


class DirectionBet(NamedTuple):
    """What the bet on which way each case falls holds, over a yes/no reading's cases in the order they were added
    (:func:`direction_bet`): one figure per side after every case, which the decision, the advice, the evidence shown and
    the interval all read, so none of them can part.

    **What it promises.** Versions that behave alike on each case are as likely to differ one way there as the other, whatever
    the size of the difference, so neither side's evidence grows on average at any case. Each side starts at a half, so it
    ever reaches ``c`` at most ``1 / 2c`` of the time and the two together at most ``1 / c`` (Ville's inequality), however
    often it is read. It says nothing of versions that differ case by case and are alike on average: a claim about the mean
    ("no worse than a margin") reads :func:`bounded_mean_p`, never this.

    **What it does not.** Reading often is safe; it does not make every difference show. On cases run once a drop under about
    5 points may never be decided however many are added (:data:`_DIRECTION_SIZES`). A planned campaign is the place for a
    difference that small.

    :ivar lows: Each case's gap, the arm's share less the control's, its unread trials counted against the arm.
    :ivar highs: The same with them counted for it; ``lows`` where every trial was read.
    :ivar up: The evidence that the arm is above the control, after each case.
    :ivar down: The evidence that it is below.
    """

    lows: tuple[float, ...]
    highs: tuple[float, ...]
    up: tuple[float, ...]
    down: tuple[float, ...]

    @property
    def evidence(self) -> tuple[float, float]:
        """The evidence held now that the arm is above the control, and that it is below."""
        return self.up[-1], self.down[-1]

    @property
    def p(self) -> float:
        """One over the most either side's evidence ever reached, a two-sided p valid however often it is read."""
        return min(1.0, 1.0 / max(*self.up, *self.down))

    def reached(self, *, upward: bool) -> float:
        """The most one side's evidence ever was, after any case: that the arm is above (``upward``), or that it is below."""
        return max(self.up if upward else self.down)

    def decided_at(self, bar: float) -> tuple[int, bool, float] | None:
        """When a side's evidence first reached ``bar``: after how many cases, whether it was the arm's being above, and
        the evidence then. It stands once made, however the evidence moves after. None where neither ever did."""
        for count, (up, down) in enumerate(zip(self.up, self.down), start=1):
            if max(up, down) >= bar:
                return count, up >= down, max(up, down)
        return None

    def advises(self, bar: float, *, upward: bool = True) -> bool:
        """Whether to switch to the arm now: its evidence on its better side (``upward`` where higher is better) reached
        ``bar`` after some case, and it is still ahead there."""
        ahead = math.fsum(self.lows) > _SAME_GAP if upward else math.fsum(self.highs) < -_SAME_GAP
        return ahead and self.reached(upward=upward) >= bar

    def interval(self, bar: float) -> tuple[float, float] | None:
        """How big the gap could be: every gap that no read so far has ruled out, one read after each case.

        **What one read rules out.** This bet turned around rules out a gap which, taken off each case, leaves a side's
        evidence at ``bar``. That alone takes every case to shift alike, up to noise as likely either way, and a version that
        passes nearly everything can only fall: read after every case, the turned bet leaves a true drop from 95% to 85%
        out of its 95% in 16% of comparisons, nearly always by understating it. So a gap is ruled out only where the
        mixture bet (:func:`bounded_difference_interval`), which holds for any cases, rules it out at the same level too.
        The one exception is a read at which this bet leaves zero out and the mixture bet does not yet: this bet's end
        stands there, or the call it makes would stand beside an interval that reaches zero.

        **What reading them together gives.** The interval leaves zero out exactly where a side's evidence ever reached
        ``bar`` (:meth:`decided_at`), so a call and its interval cannot part, and it only narrows as cases are added. Read
        after every case to 100, at gaps from 3 to 97 points, it leaves the true gap out at some read in at most 2.5% of
        comparisons (``test_shown_rule_delivers.py``).

        :param bar: The evidence a decision takes, one over the share of comparisons the interval may miss in.
        :return: ``(low, high)``; None where the reads have ruled out every gap between them, as they do once both sides'
            evidence has reached ``bar``.
        """
        low, high = _least_open(self.lows, self.up, bar), -_least_open([-gap for gap in self.highs], self.down, bar)
        return (low, high) if low <= high else None


def direction_bet(
    control: Sequence[float],
    arm: Sequence[float],
    *,
    highest: tuple[Sequence[float], Sequence[float]] | None = None,
) -> DirectionBet:
    """Bet on which way each case of a yes/no reading falls, staking more where its gap is bigger (:class:`DirectionBet`).

    On a case whose gap is ``d`` the bet that the arm is above multiplies its capital by ``1 + tanh(size * d)`` and the
    other side's by ``1 - tanh(size * d)``, for each of :data:`_DIRECTION_SIZES`; a side's evidence is the average over
    them, times the half it starts with.

    :param control: The control's share of trials passed on each case, in the order the cases were added. A trial nobody
        could read is counted so the gap is lowest: held here, and not on the arm's side.
    :param arm: The arm's, aligned with it.
    :param highest: Both sides again with those trials counted the other way; None where every trial was read. Each side's
        evidence is then the one that holds whichever way they went.
    :return: The bet, read after every case.
    :raises ValueError: No case, or sides of different lengths.
    """
    lows, highs = (
        tuple(float(b) - float(a) for a, b in zip(*sides, strict=True))
        for sides in ((control, arm), highest or (control, arm))
    )
    if not lows or len(lows) != len(highs):
        raise ValueError(f"a bet reads the same cases both ways, at least one: {len(lows)} and {len(highs)}")
    return DirectionBet(
        lows, highs, tuple(_direction_evidence(lows)), tuple(_direction_evidence([-gap for gap in highs]))
    )


def _direction_evidence(gaps: Sequence[float]) -> list[float]:
    """The evidence after each case that its gaps lie above zero."""
    # log(1 + tanh x), written so that no gap, however far from the centre tried, rounds to a stake that loses everything.
    log1p, exp, log2 = math.log1p, math.exp, math.log(2.0)
    paths = [list(accumulate([log2 - log1p(exp(-2.0 * size * gap)) for gap in gaps])) for size in _DIRECTION_SIZES]
    return [
        math.fsum(exp(min(held, _MOST_LOG_EVIDENCE)) for held in each) / (2.0 * len(_DIRECTION_SIZES))
        for each in zip(*paths, strict=True)
    ]


def _least_open(gaps: Sequence[float], evidence: Sequence[float], bar: float) -> float:
    """The least gap that no read of the cases in order has ruled out as too small (:meth:`DirectionBet.interval`).

    :param gaps: Each case's gap, in the order the cases were added.
    :param evidence: The direction bet's evidence that they lie above zero, after each.
    :param bar: The evidence a gap is ruled out at.
    :return: The gap; zero or less exactly where ``evidence`` never reached ``bar``.
    """
    scaled = [(gap + 1.0) / 2.0 for gap in gaps]
    means = [total / count for count, total in enumerate(accumulate(gaps), start=1)]
    threshold = math.log(bar)

    def by_the_mixture(centre: float) -> list[bool]:
        held = _hedged_log_path(scaled, (centre + 1.0) / 2.0)
        return [capital >= threshold and mean > centre for capital, mean in zip(held, means, strict=True)]

    at_zero = by_the_mixture(0.0)
    # Where this bet leaves zero out and the mixture bet does not, its own end stands.
    alone = [held >= bar and not other for held, other in zip(evidence, at_zero, strict=True)]

    def ruled_out(centre: float) -> bool:
        reached = [held >= bar for held in _direction_evidence([gap - centre for gap in gaps])]
        if any(own and hit for own, hit in zip(alone, reached, strict=True)):
            return True
        return any(reached) and any(a and b for a, b in zip(reached, by_the_mixture(centre), strict=True))

    # Zero is asked first, so that the end lies off it exactly where the evidence ever reached the bar.
    decided = any(held >= bar for held in evidence)
    refused, held = (0.0, 1.0) if decided else (-1.0, 0.0)
    for _ in range(_DIRECTION_HALVINGS):
        centre = (refused + held) / 2.0
        refused, held = (centre, held) if ruled_out(centre) else (refused, centre)
    return held if decided or refused > -1.0 else -1.0


def _check_planned(planned_n: int | None, *, paired: bool, given: int) -> None:
    """Refuse a ``planned_n`` no bet can be read under: on an unpaired reading, whose cut between the two means moves
    with each case read, or below the cases already given.

    :raises ValueError: Either.
    """
    if planned_n is None:
        return
    if not paired:
        raise ValueError(
            "a bet fixed for planned_n cases is read paired: an unpaired reading's cut moves with each case"
        )
    if planned_n < given:
        raise ValueError(f"a bet fixed for {planned_n} cases holds at most {planned_n} of them, not {given}")


def _scaled_to_unit(
    values: Sequence[float | Fraction],
    value_range: tuple[float, float],
    *,
    planned_n: int | None = None,
    ordered: bool = False,
) -> list[float]:
    """Values checked exactly against their declared range, then rescaled to ``[0, 1]`` in the order bet on: their
    :func:`bet_order` with no ``planned_n``, and the order given with one, or where ``ordered`` (the caller's, fixed
    before the first).

    :raises ValueError: The range is empty, a value lies outside it, or there are more values than ``planned_n``.
    """
    if planned_n is not None and len(values) > planned_n:
        raise ValueError(f"a bet fixed for {planned_n} cases holds at most {planned_n} values, not {len(values)}")
    low, high = exact_decimal(value_range[0]), exact_decimal(value_range[1])
    if high <= low:
        raise ValueError(f"value_range {value_range} is empty")
    floats = _floats_inside(values, low, high)
    if floats is None:
        exact = [exact_decimal(v) for v in values]
        if any(not low <= v <= high for v in exact):
            raise ValueError(f"a value lies outside value_range {value_range}")
        floats = [float(v) for v in exact]
    # Checked exactly above; the betting itself is float arithmetic, clamped so a rounding cannot leave the range.
    low_f, width = float(low), float(high - low)
    # min(1.0, max(0.0, x)) spelled as comparisons, which pick the same floats, without two builtin calls per value.
    scaled = [
        floored if (floored := x if (x := (value - low_f) / width) > 0.0 else 0.0) < 1.0 else 1.0 for value in floats
    ]
    return scaled if planned_n is not None or ordered else [scaled[i] for i in bet_order(len(scaled))]


def _floats_inside(values: Sequence[float | Fraction], low: Fraction, high: Fraction) -> list[float] | None:
    """Each value as the float the betting reads (its exact value's float), where every one is a float or an exact
    value lying inside ``[low, high]`` exactly; None otherwise, and the caller reads the values exactly, which raises
    where they must.

    A float is compared as a float where ``low`` and ``high`` are exact decimals of floats (a range declared in floats):
    the exact decimals of finite floats are ordered as the floats are (a float's shortest decimal rounds back to it,
    and rounding never reverses an order), so the float comparison is the exact one, at a fraction of its cost. An
    exact value strictly inside the floats of the bounds is strictly inside the bounds (rounding never reverses an
    order); only one that rounds onto a bound is compared exactly.
    """
    low_f, high_f = float(low), float(high)
    floats_compare = _decimal_of(low_f) == low and _decimal_of(high_f) == high
    if floats_compare and values and set(map(type, values)) == {float}:
        # Every value a float, compared as one: the least and the most against the bounds, and a nan, which no
        # comparison catches, by the sum it poisons.
        if min(values) >= low_f and max(values) <= high_f and not math.isnan(sum(values)):
            return list(map(float, values))
        return None
    floats = []
    for value in values:
        if type(value) is float and floats_compare:
            # A nan compares false, so it falls to the exact read, which refuses it.
            if not low_f <= value <= high_f:
                return None
            floats.append(value)
        elif type(value) is Fraction:
            numerator, denominator = value.numerator, value.denominator
            if abs(numerator).bit_length() - denominator.bit_length() >= 1000:
                # Too large for a float to hold, or nearly: read exactly.
                return None
            # float(value), spelled as the division it is: one correctly rounded quotient of two integers.
            as_float = numerator / denominator
            # Fraction's own comparison, cross-multiplied (its denominators are positive), at a bound the float meets.
            if not (
                low_f < as_float < high_f
                or (
                    low.numerator * denominator <= numerator * low.denominator
                    and numerator * high.denominator <= high.numerator * denominator
                )
            ):
                return None
            floats.append(as_float)
        else:
            return None
    return floats


@lru_cache(maxsize=256)
def bet_order(n: int) -> tuple[int, ...]:
    """The order the bounded test bets on ``n`` cases in: a shuffle of ``range(n)`` seeded by ``n`` alone, so it is
    reproducible and independent of the values and of the order they were listed in.

    Position ``i`` of the order names the case at index ``order[i]`` of the cases in their fixed order (a pass's sorted
    case ids). A reader that stops early judges the planned cases in this order, so each reading is a prefix of one
    bet (:func:`bounded_mean_p`'s ``planned_n``), whatever order the cases were launched or finished in.

    **The shuffle is the package's own** (:class:`~threetears.evals.kernel.seeded_draw.SeededDraw`), not
    ``random.shuffle``, whose algorithm Python does not promise to keep: the order ``random.shuffle`` gives on Python
    3.14 from the same string seed, where it was taken from, so no reading already made moves.
    ``tests/test_bet_fixed_for_n.py`` pins it for several counts, so a change to the package's generator turns that
    test red rather than moving a recorded bet.

    :param n: The cases planned.
    :return: The order, a permutation of ``range(n)``.
    """
    order = list(range(n))
    SeededDraw(f"bounded-mean-bet-order-{n}").shuffle(order)
    return tuple(order)


def _betting_p(scaled: Sequence[float], m: float, alpha: float, horizon: int) -> float:
    """:func:`bounded_mean_p` on values already rescaled to ``[0, 1]``, against the rescaled null mean ``m``."""
    return _betting_p_staked(scaled, _plug_in_stakes(scaled, alpha, horizon), m)


def _plug_in_stakes(scaled: Sequence[float], alpha: float, horizon: int) -> list[float]:
    """Each value's predictable plug-in stake before its cap, ``sqrt(2 ln(1/α) / (N σ̂²))``, with N the cases the bet
    was fixed for (``horizon``): it does not depend on the null, nor on how many values have been read."""
    n = horizon
    stakes: list[float] = []
    append, sqrt = stakes.append, math.sqrt
    total = squares = 0.0
    numerator = 2.0 * math.log(1.0 / alpha)
    # The values read so far, plus one, counted as a float: the same divisor as the integer, which converts exactly.
    count = 1.0
    for z in scaled:
        append(sqrt(numerator / (n * ((0.25 + squares) / count))))
        total += z
        count += 1.0
        squares += (z - (0.5 + total) / count) ** 2
    return stakes


def _betting_p_staked(scaled: Sequence[float], stakes: Sequence[float], m: float) -> float:
    """The betting p against the rescaled null ``m``, given the uncapped stakes (:func:`_plug_in_stakes`)."""
    if m <= 0.0:
        # H0 puts every value at the bottom of the range, so one value above it refutes H0 outright.
        return 0.0 if any(z > 0.0 for z in scaled) else 1.0
    if m >= 1.0:
        return 1.0
    # _capital_p of the bet's path: the most its log capital reaches, its start (0.0) among the capitals compared, so
    # a capital that never rises above its start reads p = 1.
    return min(1.0, math.exp(-max(_log_capitals(scaled, stakes, m))))


def _log_capitals(scaled: Sequence[float], stakes: Sequence[float] | float, m: float) -> Iterator[float]:
    """The one bet every test by betting here makes: its log capital against the rescaled null ``m`` in ``(0, 1)``,
    first the 0.0 it starts at (a capital of 1), then after each value, each value multiplying the capital by
    ``1 + λ (z − m)`` with ``λ`` its stake capped at :data:`_BET_CAP` ``/ m``, so no value at the bottom of the range can
    ruin it.

    Every reading of a bet reads it here: :func:`_betting_p_staked` its peak, :func:`_mixture_log_path` each of its
    stakes' paths (dropping the start).

    :param scaled: The values on ``[0, 1]``, in the order bet on.
    :param stakes: Each value's stake before its cap, or one stake staked on every value.
    :param m: The rescaled null mean, strictly inside ``(0, 1)``.
    :return: The log capital at the start and after each value, in order, as it is read.
    """
    cap = _BET_CAP / m
    # min() spelled as a comparison, which picks the same float, without a builtin call per value: a bisection reads
    # this over every value 33 times a bound, and a mixture ten times a reading. One stake on every value is capped once,
    # and multiplies each value's distance from the null without a stake read beside it.
    if isinstance(stakes, float):
        bet = cap if cap < stakes else stakes
        moves = [bet * (z - m) for z in scaled]
    else:
        moves = [(cap if cap < stake else stake) * (z - m) for z, stake in zip(scaled, stakes)]
    return accumulate(map(math.log1p, moves), initial=0.0)


def _capital_p(log_path: Sequence[float]) -> float:
    """The p of a capital that started at 1: one over the most it ever reached (Ville's inequality)."""
    return min(1.0, math.exp(-max(0.0, max(log_path, default=0.0))))


#: How many betting fractions the mixture stake averages over (:func:`_mixture_log_path`): ``j / D`` of the cap for
#: ``j`` from 1 to ``D``, evenly spaced. Ten was simulated against the plan of looks at k = 1 and 3, L = 2 and 3, before
#: it was chosen (``looks-bet-simulation-1116.md``, "Mixture stakes"): it held α in every cell and needed 0.96 to 1.32
#: times the cases of a test read once at a fixed n.
_MIXTURE_STAKES = 10

#: Each fraction's weight in the mixture is in proportion to ``j`` (:func:`_mixture_log_path`), so more of the capital
#: rides on the larger stakes, the only ones that can grow it over a handful of cases: an even weighting puts half its
#: capital on stakes at or below half the cap, which over eight cases grow it at most about twentyfold. Simulated
#: against the even weighting (``.prawduct/smalln-report.md``, T7) it decided more often at every n from 8 to 40 and
#: lost nothing measured to n = 100; where only the smallest stake grows (a tiny effect over very many cases) it can
#: need more cases, since that stake's weight falls from 1/10 to 1/55. Any fixed weighting is valid.
_MIXTURE_WEIGHTS = tuple(j / (_MIXTURE_STAKES * (_MIXTURE_STAKES + 1) / 2) for j in range(1, _MIXTURE_STAKES + 1))
#: Each weight's log, which every mixed capital adds to its bet's.
_LOG_MIXTURE_WEIGHTS = tuple(math.log(weight) for weight in _MIXTURE_WEIGHTS)

#: The share of a declared direction's capital on that direction (:func:`_hedged_log_path`'s ``toward``): the rest
#: is staked the other way, so a gross move against the question is still shown, at ten times the evidence. A one-sided
#: bet would put all of it on the declared side; this keeps nine tenths of that power (all wins over eight cases read
#: 0.015 against 0.0135).
DECLARED_DIRECTION_SHARE = 0.9

#: The e-values the graded evidence words step at (``analysis/style.py``'s ``evidence_grade``): below the first is weak,
#: from it moderate, from the second strong, the conventional steps for an evidence ratio (Jeffreys; Kass and Raftery
#: 1995). Under no difference an e-value ever reaches ``c`` at most ``1/c`` of the time (Ville's inequality), so chance
#: alone reads strong at most one time in ten, however often it is read.
EVIDENCE_STEPS = (3.0, 10.0)

#: The evidence the advice switches at (:func:`advice_path`), by how easy the switch is to undo: the evidence words' own
#: steps, so the bars never drift from the grades a reader sees. ``easy`` (the default) switches at moderate evidence and
#: says switch to an arm that is not better at most one time in three, however often it is read; ``hard`` at strong, at
#: most one time in ten. With several comparisons read together the bar is this times their count
#: (``comparisons.tested_together``), so the chance any arm that is not better is advised stays the same (the mean of their
#: e-values is an e-value).
ADVICE_BARS: Mapping[Literal["easy", "hard"], float] = MappingProxyType(
    {"easy": EVIDENCE_STEPS[0], "hard": EVIDENCE_STEPS[1]}
)


def _log_add_exps(a: Iterable[float], b: Iterable[float], weight: float) -> list[float]:
    """``log(e^x + e^(weight + y))`` for each pair ``x``, ``y`` of ``a`` and ``b`` taken together, without overflow:
    ``weight + y`` where ``x`` is ``-inf`` (nothing yet), else the larger plus ``log1p`` of ``e`` to their difference.
    The one sum of capitals held as logs, ``b``'s each scaled by ``e^weight`` (a log weight); a list at a time, so a
    path's values cost no call each."""
    log1p, exp, nothing = math.log1p, math.exp, -math.inf
    return [
        y if x == nothing else (x + log1p(exp(y - x)) if x >= y else y + log1p(exp(x - y)))
        for x, log_capital in zip(a, b, strict=True)
        for y in (weight + log_capital,)
    ]


def _mixture_log_path(scaled: Sequence[float], m: float) -> list[float]:
    """The mixture stake's log capital after each value against the rescaled null ``m``: the weighted mean of
    :data:`_MIXTURE_STAKES` bets (:func:`_log_capitals`), the j-th staking ``j / D`` of the cap :data:`_BET_CAP`
    ``/ m`` on every value with weight :data:`_MIXTURE_WEIGHTS` (in proportion to ``j``). No stake or weight depends on
    a declared count, on α or on the values, so the mixture is one capital however many values follow (Waudby-Smith and
    Ramdas 2024, §5.6).

    At ``m`` on the range's ends no bet can be staked: at 0 one value above it refutes the null outright (an infinite
    capital), at 1 nothing can.

    :param scaled: The values on ``[0, 1]``, in the order bet on.
    :param m: The rescaled null mean.
    :return: The log capital after each value, in order.
    """
    if m <= 0.0:
        refuted = False
        path = []
        for z in scaled:
            refuted = refuted or z > 0.0
            path.append(math.inf if refuted else 0.0)
        return path
    if m >= 1.0:
        return [0.0] * len(scaled)
    # Each value's mix adds the bets in order of j, a bet at a time across every value rather than a value at a time,
    # from nothing (-inf), so each value's sum is the same float a value-at-a-time loop makes.
    mixed = [-math.inf] * len(scaled)
    for j, log_weight in enumerate(_LOG_MIXTURE_WEIGHTS, start=1):
        bet = _log_capitals(scaled, j / _MIXTURE_STAKES * _BET_CAP / m, m)
        next(bet)  # the start, which no value has moved
        mixed = _log_add_exps(mixed, bet, log_weight)
    return mixed


def _hedged_log_path(scaled: Sequence[float], m: float, toward: float = 0.5) -> list[float]:
    """The two-sided mixture's log capital after each value: ``toward`` of the upward mixture (on ``z > m``) plus the
    rest of the downward one (on ``z < m``, the upward one on ``1 − z`` against ``1 − m``), each
    :func:`_mixture_log_path`.

    Hedged capital (Waudby-Smith and Ramdas 2024, §4.2, with θ = ``toward``): under H0 ``E[z] = m`` each part is a
    nonnegative supermartingale started at its share, so their sum ever reaches ``1/α`` with probability at most α. An
    even hedge (1/2) is the test with no direction declared; :data:`DECLARED_DIRECTION_SHARE` tilts it toward a declared
    one. The test of ``m`` and the interval on the mean are both read off the even hedge's paths
    (:func:`_hedged_p`, :func:`_hedged_interval`).
    """
    up = _mixture_log_path(scaled, m)
    down = _mixture_log_path([1.0 - z for z in scaled], 1.0 - m)
    log_up, log_down = math.log(toward), math.log1p(-toward)
    return _log_add_exps([u + log_up for u in up], down, log_down)


def _hedged_p(scaled: Sequence[float], m: float, toward: float = 0.5) -> float:
    """The two-sided mixture p against the rescaled null ``m``: one over the most the hedged capital ever reached."""
    return _capital_p(_hedged_log_path(scaled, m, toward))


def _hedged_interval(scaled: Sequence[float], alpha: float) -> tuple[float, float] | None:
    """Every rescaled mean the even hedge has never rejected at ``alpha`` over the values read so far, as an interval
    on ``[0, 1]``: the confidence sequence's reading at this many values, covering at every count at once.

    Found from a mean it keeps (the values' mean, else the first of 63 evenly spaced points it keeps) by bisection
    toward each end, as :func:`bounded_mean_lower_bound` finds its bound; each end is the farthest mean found
    rejected, so rounding only widens. None where it keeps no mean at all: the sequence's running reading has excluded
    every one, which happens with probability at most ``alpha``.
    """
    threshold = math.log(1.0 / alpha)

    def kept(m: float) -> bool:
        return max(_hedged_log_path(scaled, m), default=0.0) < threshold

    centre = sum(scaled) / len(scaled)
    start = next((m for m in (centre, *(j / 64 for j in range(1, 64))) if kept(m)), None)
    if start is None:
        return None
    ends = []
    for edge in (0.0, 1.0):
        if kept(edge):
            ends.append(edge)
            continue
        rejected, inside = edge, start
        for _ in range(_BOUND_STEPS):
            middle = (rejected + inside) / 2.0
            if kept(middle):
                inside = middle
            else:
                rejected = middle
        ends.append(rejected)
    return ends[0], ends[1]


def paired_equivalence(
    diffs: Sequence[float | Fraction],
    margin: float | None,
    *,
    value_range: tuple[float, float] | None = None,
    mixture: bool = False,
) -> tuple[bool | None, float | None]:
    """The paired TOST against ``± margin``: whether the mean difference is shown inside it, and its p.

    Two one-sided tests on the paired differences, each at :data:`SIGNIFICANCE_ALPHA`: H0 ``δ ≤ −margin``
    and H0 ``δ ≥ margin``. Equivalence is claimed only when both reject — the larger of the two p's
    below α.

    **With the measure's declared range, each one-sided test is the bounded test by betting**
    (:func:`bounded_mean_p`) on differences that lie within ± the range's width. It holds α for every
    distribution of differences on that range, at every n — the guarantee coarse scores need. A one-sided
    t-test does not hold it there: at the margin, on a two-point lattice over 12 pairs it claimed
    ``equivalent`` 7% of the time, and where a regression broke a few cases outright (pass/fail differences
    of 0 save a rare −1) the t-test and the old exact sign-flip reading of a sample with no spread claimed it
    up to 30-60% of the time, because a sample of agreeing cases is what such a regression usually leaves.
    The price is the truth about coarse data: no valid test can show a mean inside a margin that is small
    against the range from a few cases. Even n cases that all agree give p ``(1 − margin / width) ** n`` at
    best (one case in ``width / margin`` could have dropped the full width unseen), so 1-5 rubric
    differences (width 4) within 0.5 need 23 agreeing pairs under any valid test, and 26 under this one. Below that the
    test still runs and its p says the data could not show equivalence, which claims nothing either way.

    **Without a declared range nothing is tested** (:data:`EQUIVALENCE_NEEDS_RANGE`). There is no
    finite-sample-valid test of a mean then (Bahadur and Savage 1956: an unbounded value can hide a rare large
    move), and the paired t TOST this used to fall back on claimed ``equivalent`` 11-13% of the time against a
    nominal 5% on skewed coarse values (#695). An ``equivalent`` reading is the one claim that two arms are
    alike, so it is never made at an error rate above α: a measure with a margin declares its range to be tested.

    :param diffs: The paired differences, current minus baseline, in a fixed case order — exact
        (:class:`~fractions.Fraction`) where the caller read its samples exactly.
    :param margin: The declared margin, or None.
    :param value_range: The measure's declared inclusive bounds, or None when it declares none.
    :param mixture: Read each one-sided test by the mixture stake over the differences in the order given
        (:func:`bounded_mean_p`), so the TOST p keeps its α however often cases are added and it is read again.
    :return: ``(equivalent, p)``. Both None when no test could decide: no positive margin, no declared range
        (:func:`equivalence_untested_reason` says so), fewer than two pairs, or a difference outside ± the
        range's width (the declared range is contradicted, so its bound is not a bound).
    """
    n = len(diffs)
    if margin is None or margin <= 0.0 or value_range is None or n < 2:
        return None, None
    exact = [exact_decimal(d) for d in diffs]
    width = exact_decimal(value_range[1]) - exact_decimal(value_range[0])
    if any(abs(d) > width for d in exact):
        return None, None
    p = _bounded_tost_p(exact, margin, (float(-width), float(width)), mixture=mixture)
    return p < SIGNIFICANCE_ALPHA, p


def _bounded_tost_p(
    diffs: Sequence[Fraction], margin: float, bounds: tuple[float, float], *, mixture: bool = False
) -> float:
    """The TOST p of :func:`paired_equivalence` on a declared range: the larger bounded one-sided p."""
    above_lower = bounded_mean_p(diffs, -exact_decimal(margin), bounds, mixture=mixture)
    below_upper = bounded_mean_p([-d for d in diffs], -exact_decimal(margin), bounds, mixture=mixture)
    return max(above_lower, below_upper)


def bounded_separation_p(
    sample_a: Sequence[float | Fraction],
    sample_b: Sequence[float | Fraction],
    *,
    paired: bool,
    value_range: tuple[float, float],
    alpha: float = SIGNIFICANCE_ALPHA,
    planned_n: int | None = None,
    mixture: bool = False,
    toward: float = 0.5,
) -> float | None:
    """The two-sided p of the bounded test by betting that ``mean(b) ≠ mean(a)``, valid at every n on a declared range.

    Paired, :func:`bounded_mean_p` on the differences, which lie within ± the range's width, once upward and once
    downward: the p is twice the smaller. Unpaired, each direction is an intersection of two one-sided tests at a
    cut ``c`` between the two means (their midpoint): ``mean(a) < c`` and ``mean(b) > c``. Under a null with
    ``mean(b) ≤ mean(a)`` any cut, however chosen, has one of the two true, and each test's p only falls as its
    null moves away from the truth, so twice the larger of the two holds the one-sided rate; the two-sided p is
    twice the smaller direction's. Valid for every distribution on the range, which a t-test on coarse values is
    not, and the test that reads a move with no spread, where no t exists (:func:`separation_test`).

    **A prefix of a bet fixed for N cases** (``planned_n``, paired only): the pairs are bet on in the order given and
    each stake is tuned to N (:func:`bounded_mean_p`), so the p over the first k ≤ N pairs holds α at any stop, and at
    k = N it is the p with no ``planned_n`` over the same pairs listed in case order.

    **The mixture bet** (``mixture``, paired only): the differences are bet on in the order given, the order the
    cases were added, by the mixture stake (:func:`bounded_mean_p`), and the two directions are hedged rather than
    doubled: the capital is half the upward mixture's plus half the downward one's (:func:`_hedged_log_path`), and
    the p is one over the most it reached. No stake depends on a count, so the p over the first k pairs is one
    capital read at k: cases may be added and the p read again as often as wanted, and a reading at or below α
    happens at most α of the time under the null over every such re-read together. Its interval
    (:func:`bounded_difference_interval` with ``mixture``) is read off the same stakes. ``alpha`` plays no part.

    **A declared direction** (``toward``, with ``mixture``): the share of the capital staked on ``mean(b) > mean(a)``,
    the rest on the other side. 1/2 is the even hedge, the test with no direction declared; a question that asks
    whether ``b`` does better stakes :data:`DECLARED_DIRECTION_SHARE` on its better side (``toward`` 0.9 where higher is
    better, 0.1 where lower is), so a separation the asked way needs about 1/0.9 of the capital a one-sided bet would,
    and one the other way ten times it. Any share strictly between 0 and 1 keeps α.

    :param sample_a: One side's per-case values, in a fixed case order.
    :param sample_b: The other's, aligned with ``sample_a`` when ``paired``.
    :param paired: Whether the two are one-to-one on the same cases.
    :param value_range: The reading's declared inclusive bounds.
    :param alpha: The two-sided level the stakes are tuned for; the p is valid whatever it is.
    :param planned_n: The cases the bet was fixed for before the first pair, the pairs given in the order bet on;
        None for a bet over these pairs alone, in :func:`bet_order` of their count.
    :param mixture: Read the hedged mixture bet, over the pairs in the order given.
    :param toward: With ``mixture``, the share of the capital staked on ``mean(b) > mean(a)``.
    :return: The p, in ``[0, 1]``; None with fewer than two values a side, paired samples of different lengths, or a
        value outside the declared range.
    :raises ValueError: ``planned_n`` on an unpaired reading, or below the pairs given; ``mixture`` unpaired or with
        ``planned_n``; ``toward`` not strictly between 0 and 1, or other than 1/2 without ``mixture``.
    """
    _check_planned(planned_n, paired=paired, given=len(sample_b))
    _check_mixture(mixture, planned_n=planned_n, paired=paired)
    _check_toward(toward, mixture=mixture)
    a = [exact_decimal(v) for v in sample_a]
    b = [exact_decimal(v) for v in sample_b]
    if len(a) < 2 or len(b) < 2 or (paired and len(a) != len(b)):
        return None
    low, high = exact_decimal(value_range[0]), exact_decimal(value_range[1])
    if high <= low or (
        _floats_inside((*sample_a, *sample_b), low, high) is None and any(not low <= v <= high for v in (*a, *b))
    ):
        return None
    if paired:
        width = float(high - low)
        diffs = [y - x for x, y in zip(a, b)]
        if mixture:
            return _hedged_p(_scaled_to_unit(diffs, (-width, width), ordered=True), 0.5, toward)
        upward = bounded_mean_p(diffs, 0.0, (-width, width), alpha=alpha / 2.0, planned_n=planned_n)
        downward = bounded_mean_p([-d for d in diffs], 0.0, (-width, width), alpha=alpha / 2.0, planned_n=planned_n)
        return min(1.0, 2.0 * min(upward, downward))
    cut = (sum(a, Fraction(0)) / len(a) + sum(b, Fraction(0)) / len(b)) / 2
    negated = (-float(high), -float(low))

    def above(lower: list[Fraction], upper: list[Fraction]) -> float:
        # H0 mean(lower) >= cut, read as mean(-lower) <= -cut; and H0 mean(upper) <= cut.
        below_cut = bounded_mean_p([-v for v in lower], -cut, negated, alpha=alpha / 4.0)
        above_cut = bounded_mean_p(upper, cut, (float(low), float(high)), alpha=alpha / 4.0)
        return min(1.0, 2.0 * max(below_cut, above_cut))

    return min(1.0, 2.0 * min(above(a, b), above(b, a)))


def paired_change(
    baseline: list[float],
    current: list[float],
    *,
    min_absolute_change: float,
    min_relative_change: float,
    higher_is_better: bool,
    equivalence_margin: float | None = None,
    value_range: tuple[float, float] | None = None,
) -> ChangeVerdict:
    """Classify the change from ``baseline`` to ``current``: a direction, equivalence, or not separated.

    The two samples are paired one-to-one (same case order), so pass the per-case
    values aligned on the cases the two runs share. A regression is a significant
    paired move in the *worse* direction that also clears a magnitude threshold;
    an improvement is the same in the better direction. A move that earns neither
    reads ``"equivalent"`` only when the equivalence test shows it inside ± the
    declared margin; otherwise ``"below_threshold"`` when it was significant but
    under the gate, and ``"not_separated"`` when it was not — which claims nothing
    about whether the measure changed. A move no test can decide — fewer than two
    pairs — is ``"untested"``. A uniform move (every case by the same nonzero amount)
    is read by the bounded test on the declared range, and with no range reads
    ``"not_separated"`` with its reason (:func:`separation_test`). Values are read
    exactly (:func:`exact_decimal`), so a float residue never passes for a spread.

    The magnitude gate passes when any *active* threshold is cleared: the absolute
    change clearing ``min_absolute_change`` OR the relative change (against the
    baseline mean) clearing ``min_relative_change``. A threshold of ``0.0`` turns
    that gate OFF — it stops being a criterion rather than passing everything, so
    setting only the absolute threshold is not silently nullified by an off
    relative one. With both off the gate imposes no magnitude floor and
    significance alone flags — honest because the thresholds ride on every answer,
    so a reader sees whether a magnitude floor was applied.

    The gate and the margin are different things on purpose. The gate is the
    caller's, per request: how large a move must be before this read flags it.
    The margin is the host's declaration about the measure: the difference too
    small to act on (:attr:`~threetears.evals.kernel.metrics.MetricDescriptor.materiality_threshold`),
    the same margin a bar's verdict is read against. Only the margin licenses a
    claim of no meaningful change.

    :param baseline: Earlier run's per-case values.
    :param current: Later run's per-case values, aligned one-to-one with ``baseline``.
    :param min_absolute_change: Smallest absolute change that counts, in the measure's
        own unit. ``0.0`` turns the absolute gate off.
    :param min_relative_change: Smallest change relative to the baseline mean that
        counts, as a fraction. ``0.0`` turns the relative gate off. On a zero
        baseline a nonzero move reads as an unbounded change and clears it.
    :param higher_is_better: The measure's direction — ``True`` for quality (a decline
        is the regression), ``False`` for cost/latency (an increase is).
    :param equivalence_margin: The measure's declared margin, in its own unit, or None
        when it declares none — then no equivalence test runs and no label
        claims one.
    :param value_range: The measure's declared inclusive bounds, or None. The equivalence test reads it
        (:func:`paired_equivalence`): on a declared range its error rate holds at every n, and with
        none it does not run, so the move never reads ``"equivalent"`` and the verdict carries
        :data:`EQUIVALENCE_NEEDS_RANGE` as its ``equivalence_untested_reason``.
    :return: A :class:`ChangeVerdict`. ``delta``/``relative_delta`` are ``None`` only
        when there are no pairs; ``significant`` is ``None`` below two pairs.
        ``p_value`` is the p the label was thresholded against, and is ``None``
        wherever the t-test was not evaluated — so a reader can tell a label that
        came from a test from one reasoned around it. ``equivalence_p`` is the same
        for the equivalence test.
    :raises ValueError: The samples are not the same length — they must be pre-aligned
        by the caller, and a length mismatch is a pairing bug, not missing data.
    """
    if len(baseline) != len(current):
        raise ValueError(f"paired_change requires samples aligned one-to-one; got {len(baseline)} vs {len(current)}")

    # Read exactly (:func:`exact_decimal`), as :func:`separation_test` and :func:`level_difference` read: a
    # constant per-case shift such as ``i/10`` against ``i/10 + 0.5`` carries a float residue in its
    # differences that a t-test reads as a tiny, perfectly consistent spread (p near 1e-113) — and that
    # residue also decided whether the no-spread branch ran at all.
    a = [exact_decimal(x) for x in baseline]
    b = [exact_decimal(x) for x in current]
    n_pairs = len(a)
    if n_pairs == 0:
        return ChangeVerdict("untested", None, None, None, None, None, 0, None, equivalence_margin)

    mean_a = sum(a, Fraction(0)) / n_pairs
    exact_delta = sum(b, Fraction(0)) / n_pairs - mean_a
    delta = float(exact_delta)
    relative = float(exact_delta / abs(mean_a)) if mean_a != 0 else None

    # Each gate at 0.0 is OFF (not a criterion), never a gate that passes
    # everything — otherwise OR-ing an active gate with an off one at 0.0 would
    # let the off gate nullify the active one. A gate contributes True/False only
    # when active; with no active gate there is no magnitude requirement, so
    # significance alone flags. A relative gate on a zero baseline reads a nonzero
    # move as an unbounded change (it clears) and a zero move as no change.
    absolute_gate = (abs(delta) >= min_absolute_change) if min_absolute_change > 0.0 else None
    if min_relative_change <= 0.0:
        relative_gate: bool | None = None
    elif relative is None:
        relative_gate = exact_delta != 0
    else:
        relative_gate = abs(relative) >= min_relative_change
    active_gates = [gate for gate in (absolute_gate, relative_gate) if gate is not None]
    exceeds = any(active_gates) if active_gates else True

    hedges_g: float | None
    significant: bool | None
    p_value: float | None
    refusal: str | None = None
    exact = no_spread_p(a, b, paired=True) if n_pairs >= 2 else None
    if exact is None:
        hedges_g, significant, p_value = composite_significance(
            [float(x) for x in a], [float(y) for y in b], paired=True
        )
    elif exact == 1.0:
        # Every case moved by exactly nothing: definitively not separated, with the exact p of 1.
        hedges_g, significant, p_value = 0.0, False, 1.0
    else:
        # Every case moved by the same nonzero amount. No t exists (the difference SD is zero), and the exact
        # sign-flip p tests symmetry, not the mean (#597): the bounded test on the declared range decides, and
        # with no range no test can, so the move is not separated and says why. No finite effect size exists.
        tested = separation_test(a, b, paired=True, value_range=value_range)
        hedges_g, p_value, refusal = None, tested.p, tested.refusal
        significant = False if tested.p is None else tested.p < SIGNIFICANCE_ALPHA
    equivalent, equivalence_p = paired_equivalence(
        [y - x for x, y in zip(a, b)], equivalence_margin, value_range=value_range
    )

    def verdict(label: ChangeLabel) -> ChangeVerdict:
        return ChangeVerdict(
            label,
            delta,
            relative,
            significant,
            exceeds,
            hedges_g,
            n_pairs,
            p_value,
            equivalence_margin,
            equivalence_p,
            equivalence_untested_reason(equivalence_margin, value_range),
            refusal,
        )

    if significant is None:
        # Genuinely untestable — fewer than two pairs, or a spread that vanishes in floating point.
        # Report the measured delta if there is one, but never a directional label from a test that
        # did not run, and never equivalence.
        return ChangeVerdict("untested", delta, relative, None, exceeds, hedges_g, n_pairs, None, equivalence_margin)
    if significant and exceeds:
        return verdict("improved" if (delta > 0) == higher_is_better else "regressed")
    if equivalent:
        return verdict("equivalent")
    return verdict("below_threshold" if significant else "not_separated")


class LevelDifference(NamedTuple):
    """How one quantity differs between two levels, read over per-case values, and whether that separates.

    ``separated`` is three-valued, like every verdict here: True when the test rejects at α, False when it
    ran and did not (the data cannot tell the difference from noise, which says nothing about whether there
    is one), None when no test could run (``untested_reason`` says why). It is also False, with no p, where
    every case moved by one amount on a quantity with no declared range: no test of the mean can call that,
    and ``not_separated_reason`` says so and names the remedy. ``equivalent`` is the only field
    that claims the difference is small, and only against a declared margin (:func:`paired_equivalence`).
    """

    #: ``paired`` over the cases both levels carry when they share two or more; ``unpaired`` (Welch's
    #: statistic on Hsu's ``min(n_a, n_b) − 1`` df) over each level's own cases otherwise. None when no test ran.
    test: Literal["paired", "unpaired"] | None
    #: The cases read on each side: the shared cases when paired, each level's own otherwise.
    n_a: int
    n_b: int
    #: Mean of the per-case values read on each side; None when a side read none.
    mean_a: float | None
    mean_b: float | None
    #: ``mean_b - mean_a``; None when either side is empty.
    delta: float | None
    #: The standard error the test read ``delta`` against; None when no test ran.
    se: float | None
    #: The two-sided p, uncorrected. A t-test's, or the bounded test's on the declared range where the values
    #: have no spread (see :func:`level_difference`). None when no test ran.
    p_value: float | None
    separated: bool | None
    untested_reason: str | None
    #: The paired TOST against ``± equivalence_margin``; None when no margin, or the test is unpaired.
    equivalent: bool | None
    equivalence_p: float | None
    #: Why ``separated`` is False with no test run: the values have no spread and the quantity declares no range
    #: (:data:`UNIFORM_MOVE_NEEDS_RANGE`), or a value lies outside it (:data:`UNIFORM_MOVE_OUTSIDE_RANGE`).
    not_separated_reason: str | None = None


def _all_equal(values: Sequence[float | Fraction], *, tolerance: Fraction = Fraction(0)) -> bool:
    """Whether every value is the first, to within ``tolerance``."""
    first = Fraction(values[0])
    return all(abs(Fraction(value) - first) <= tolerance for value in values)


def _rounding_tolerance(*samples: Sequence[float | Fraction]) -> Fraction:
    """How far apart two exact values of these samples, or two differences of them, may be and still be one amount.

    Each operand came out of float arithmetic and carries up to half a unit in its last place, and a difference of two
    carries both, so :data:`_ROUNDING_ULPS` units in the last place of the largest operand bounds what rounding alone
    can put between them, with room for the arithmetic that made the operands.
    """
    if all(_finite_floats(sample) for sample in samples):
        # The same largest magnitude, found at C speed where every value is a finite float already.
        largest = max((max(map(abs, map(float, sample))) for sample in samples if sample), default=0.0)
    else:
        largest = max((abs(float(value)) for sample in samples for value in sample), default=0.0)
    return Fraction(_ROUNDING_ULPS * math.ulp(largest))


def _finite_floats(sample: Sequence[float | Fraction]) -> bool:
    """Whether every value is a finite float (an empty sample is): asked at C speed, the types by a set and the
    finiteness by the sum, which an infinity or a nan makes not finite (as an overflowing sum does, a false no that only
    sends the caller the slow way)."""
    return not sample or (set(map(type, sample)) == {float} and math.isfinite(sum(sample)))


def level_difference[Case: Hashable](
    values_a: Mapping[Case, float | Fraction],
    values_b: Mapping[Case, float | Fraction],
    *,
    equivalence_margin: float | None = None,
    value_range: tuple[float, float] | None = None,
) -> LevelDifference:
    """Test the difference between two levels of a quantity, over one value per case at each level.

    Pass per-case values — each case's mean over its repeats — so the test's unit is the case and repeats
    of one case are not counted as independent draws (with balanced repeats the SEM of case means is the
    cluster-robust SEM, :func:`clustered_standard_error`). The test is the one every between-level verdict
    here uses, and the same computation :func:`composite_significance` runs: a paired t-test over the cases
    both levels carry when they share at least two, which cancels the between-case spread both levels share;
    Welch's unequal-variance statistic over each level's cases otherwise. Each is read against Student's t on
    its own degrees of freedom (``n - 1`` paired; Hsu's conservative ``min(n_a, n_b) − 1`` unpaired, which
    holds α where Welch–Satterthwaite's does not — see :func:`composite_significance`), never a fixed
    multiple of the standard error: at three cases a level a fixed two standard errors calls a difference
    nearly 11% of the time when there is none.

    **A difference with no spread is read by the bounded test, or not called.** Every shared case moving by
    one nonzero amount (or two different constants, unpaired) leaves a t-test undefined. On a declared range
    the bounded test by betting reads it (:func:`separation_test`), valid for the mean at every n. With no range
    no test of the mean can: the exact permutation p this read until #597 tests symmetry, not the mean, and a
    mean that did not move puts every case on one side of zero far more often than it states. So the
    difference reads ``separated=False`` with ``not_separated_reason`` naming the remedy (declare
    ``value_range``). Identical values on both sides (no gap, no spread) have the exact p of 1.

    Every value is read exactly (:func:`exact_decimal`) so a zero spread is decided exactly: two cases whose
    difference is the same decimal must not acquire a float residue a t-test would read as a tiny spread. A
    :class:`~fractions.Fraction` passes through, so a caller that averaged repeats exactly keeps that mean.

    :param values_a: Case -> its value at the first level.
    :param values_b: Case -> its value at the second level.
    :param equivalence_margin: The measure's declared margin, or None. With one, a paired difference is also
        tested for equivalence (:func:`paired_equivalence`); an unpaired one never is.
    :param value_range: The quantity's declared inclusive bounds, or None. The equivalence test reads it
        (:func:`paired_equivalence`): on a declared range its error rate holds at every n; with none
        no equivalence test runs. A difference with no spread is read by the bounded test on it, and with
        none is not separated.
    :return: A :class:`LevelDifference`.
    """
    shared = [case for case in values_a if case in values_b]
    paired = len(shared) >= 2
    a = [exact_decimal(values_a[case]) for case in shared] if paired else [exact_decimal(v) for v in values_a.values()]
    b = [exact_decimal(values_b[case]) for case in shared] if paired else [exact_decimal(v) for v in values_b.values()]
    n_a, n_b = len(a), len(b)
    mean_a = float(sum(a, Fraction(0)) / n_a) if n_a else None
    mean_b = float(sum(b, Fraction(0)) / n_b) if n_b else None
    delta = None if mean_a is None or mean_b is None else mean_b - mean_a
    test: Literal["paired", "unpaired"] = "paired" if paired else "unpaired"

    def untested(reason: str) -> LevelDifference:
        return LevelDifference(None, n_a, n_b, mean_a, mean_b, delta, None, None, None, reason, None, None)

    if n_a < 2 or n_b < 2:
        return untested("fewer than two cases on a side")
    equivalent: bool | None = None
    equivalence_p: float | None = None
    diffs = [y - x for x, y in zip(a, b)] if paired else []
    exact = no_spread_p(a, b, paired=paired)
    if exact is not None:
        if paired:
            # Decided on the exact differences, so the equivalence test reads no residue either.
            equivalent, equivalence_p = paired_equivalence(diffs, equivalence_margin, value_range=value_range)
        else:
            equivalent, equivalence_p = None, None
        if exact == 1.0:
            return LevelDifference(
                test, n_a, n_b, mean_a, mean_b, delta, 0.0, 1.0, False, None, equivalent, equivalence_p
            )
        tested = separation_test(a, b, paired=paired, value_range=value_range)
        if tested.p is None:
            return LevelDifference(
                test,
                n_a,
                n_b,
                mean_a,
                mean_b,
                delta,
                None,
                None,
                False,
                None,
                equivalent,
                equivalence_p,
                tested.refusal,
            )
        separated = tested.p < SIGNIFICANCE_ALPHA
        if separated:
            equivalent, equivalence_p = None, None
        return LevelDifference(
            test, n_a, n_b, mean_a, mean_b, delta, None, tested.p, separated, None, equivalent, equivalence_p
        )
    if paired:
        equivalent, equivalence_p = paired_equivalence(diffs, equivalence_margin, value_range=value_range)
    # The spread is exactly nonzero, so the shared statistic exists; its float residue is all that could
    # still vanish, and then no t is quoted.
    statistic = _t_statistic([float(x) for x in a], [float(y) for y in b], paired=paired)
    if isinstance(statistic, SignificanceResult):
        return untested("the values' spread vanishes in floating point, so no t statistic exists")
    p = _student_t_two_sided_p(statistic.delta / statistic.se, statistic.df)
    return LevelDifference(
        test, n_a, n_b, mean_a, mean_b, delta, statistic.se, p, p < SIGNIFICANCE_ALPHA, None, equivalent, equivalence_p
    )


def _lower_incomplete_gamma(a: float, x: float) -> float:
    """The regularized lower incomplete gamma ``P(a, x)``: series below ``a + 1``, continued fraction above."""
    if x <= 0.0:
        return 0.0
    log_front = -x + a * math.log(x) - math.lgamma(a)
    if x < a + 1.0:
        term = total = 1.0 / a
        shape = a
        for _ in range(1000):
            shape += 1.0
            term *= x / shape
            total += term
            if abs(term) < abs(total) * 1e-15:
                break
        return total * math.exp(log_front)
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b
    h = d
    for i in range(1, 1000):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        d = tiny if abs(d) < tiny else d
        c = b + an / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        step = d * c
        h *= step
        if abs(step - 1.0) < 1e-15:
            break
    return 1.0 - math.exp(log_front) * h


#: How many equal-probability points stand for the chi-square law of a spread estimate when a prediction
#: band integrates over it. 128 places the outermost at the 0.4% quantile; raised to 1,024, the band's ends
#: moved under 1%, and under 2% at three observations and a log-SD of 1.5, where the band spans eight orders.
_SPREAD_NODES = 128


# Bounded: the key is a cell's observation count less one, so it grows with a template's history, and each entry
# is _SPREAD_NODES floats (about 4 KB); 512 keeps it near 2 MB without re-running the bisection within one read.
@functools.lru_cache(maxsize=512)
def _chi_square_nodes(df: int) -> tuple[float, ...]:
    """The chi-square law on ``df`` degrees of freedom as :data:`_SPREAD_NODES` equal-probability points."""
    nodes = []
    for index in range(_SPREAD_NODES):
        target = (index + 0.5) / _SPREAD_NODES
        low, high = 0.0, df + 100.0 * math.sqrt(df) + 100.0
        for _ in range(100):
            middle = 0.5 * (low + high)
            if _lower_incomplete_gamma(0.5 * df, 0.5 * middle) < target:
                low = middle
            else:
                high = middle
        nodes.append(0.5 * (low + high))
    return tuple(nodes)


def _log_sum_variance(spread: float, count: int) -> float:
    """``ln(1 + (e^σ² − 1) / m)``, the log-variance of a sum of ``m`` lognormals matched on two moments."""
    if spread < 30.0:
        return math.log1p(math.expm1(spread) / count)
    return spread - math.log(count) + math.log1p((count - 1) * math.exp(-spread))


def _normal_mixture_quantile(components: Sequence[tuple[float, float]], p: float, *, tolerance: float = 1e-12) -> float:
    """The ``p`` quantile of an equal-weight mixture of normals, each a ``(mean, scale)``.

    Newton's method on the mixture's CDF, kept inside a bracket that every component's own quantile bounds, and
    bisecting whenever a step would leave it. It stops once a step moves the quantile by under ``tolerance`` of
    itself (of 1, below 1).
    """
    root_two = math.sqrt(2.0)
    root_two_pi = math.sqrt(2.0 * math.pi)

    def cdf_and_density(point: float) -> tuple[float, float]:
        mass = density = 0.0
        for mean, scale in components:
            z = (point - mean) / scale
            mass += 0.5 * math.erfc(-z / root_two)
            density += math.exp(-0.5 * z * z) / (scale * root_two_pi)
        return mass / len(components), density / len(components)

    z = NormalDist().inv_cdf(p)
    low = min(mean + scale * z for mean, scale in components)
    high = max(mean + scale * z for mean, scale in components)
    guess = 0.5 * (low + high)
    for _ in range(100):
        mass, density = cdf_and_density(guess)
        if mass < p:
            low = guess
        else:
            high = guess
        step = guess - (mass - p) / density if density > 0.0 else 0.5 * (low + high)
        if not low < step < high:
            step = 0.5 * (low + high)
        if abs(step - guess) < tolerance * max(1.0, abs(guess)):
            return step
        guess = step
    return guess


def lognormal_sum_prediction_band(history: Sequence[float], n_future: int) -> tuple[float, float] | None:
    """A prediction band at :data:`INTERVAL_LEVEL` for the TOTAL of ``n_future`` new draws like ``history``.

    For positive, right-skewed quantities — what a turn costs — read on the log scale, where they are
    near normal. The logs of the history give a mean and a spread; the band is the predictive law of the
    future total under a lognormal with that mean and spread unknown (the reference prior, ``1/σ``): the
    spread's uncertainty is its chi-square law on ``n − 1`` degrees of freedom, the mean's is normal given
    the spread, and a sum of ``m`` lognormals is matched on its first two moments (Fenton–Wilkinson).
    For one future draw this is exactly the log-scale t prediction interval.

    Why not the normal-theory band ``t · s · sqrt(m + m²/n)``: costs are positive and their tail is long.
    With five historical observations of a lognormal at log-SD 1.0, that band covered a 15-observation
    sweep's total 82% of the time; this one 96%. It holds within a point or two of 95% on normal costs
    too (the normal band's own case), and runs wide on lighter tails (gamma, exponential) rather than narrow.

    **It treats every historical observation as an independent draw**, and so does the sweep it predicts.
    Repeats of one case are not: where cases cost differently and each is repeated, the history's spread
    and the sweep's both cluster, and the band is narrower than it should be.

    :param history: Past observations, each positive.
    :param n_future: How many new observations the total sums, at least one.
    :return: ``(low, high)``, or ``None`` with fewer than two observations or any that is not positive — the
        log scale cannot read a zero, and a caller that has some falls back to a band that can. Observations all
        equal give a band of no width at exactly ``n_future`` times their value.
    :raises ValueError: ``n_future`` is below one.
    """
    if n_future < 1:
        raise ValueError(f"a prediction needs at least one future observation, got {n_future}")
    n = len(history)
    if n < 2 or any(value <= 0.0 for value in history):
        return None
    if min(history) == max(history):
        # Equal draws have no spread, and their total is exact; read through their logs, the mean of the logs rounds
        # away from each one, the spread comes out a few ulps above zero, and both ends drift off the total.
        total = n_future * history[0]
        return total, total
    logs = [math.log(value) for value in history]
    centre = math.fsum(logs) / n
    spread = math.fsum((value - centre) ** 2 for value in logs) / (n - 1)
    if spread == 0.0:
        # Unequal draws whose logs are equal: where a log is 2 or more in magnitude (a value under about 0.14 or over
        # about 7.4) its ulp is wider than the gap between two adjacent values, so 0.1 and the float after it share one
        # log. The mixture below would divide by a zero scale.
        total = n_future * math.exp(centre)
        return total, total
    df = n - 1
    components = []
    for node in _chi_square_nodes(df):
        variance = df * spread / node
        sum_variance = _log_sum_variance(variance, n_future)
        components.append(
            (
                math.log(n_future) + centre + 0.5 * variance - 0.5 * sum_variance,
                math.sqrt(sum_variance + variance / n),
            )
        )
    tail = 0.5 * (1.0 - INTERVAL_LEVEL)
    return (
        math.exp(_normal_mixture_quantile(components, tail)),
        math.exp(_normal_mixture_quantile(components, 1.0 - tail)),
    )


#: The power a detectable difference is stated at: the smallest difference the planned comparison finds four
#: times in five. The conventional planning figure (Cohen 1988); the estimate names it beside every number.
DETECTABLE_POWER: Final = 0.8


def paired_t_power(n_pairs: int, effect: float, difference_sd: float, *, alpha: float) -> float:
    """The power of the two-sided paired t-test on ``n_pairs`` differences against a true mean difference ``effect``.

    The noncentral t: ``P(|T'| > c)`` with ``n − 1`` df, noncentrality ``effect · √n / difference_sd`` and ``c``
    the two-sided critical value at ``alpha`` (:func:`t_critical_two_sided`). Integrated over the chi-square
    law of the differences' variance, ``E[Φ(λ − c·√(V/df)) + Φ(−λ − c·√(V/df))]``, on the
    :data:`_SPREAD_NODES` equal-probability points :func:`_chi_square_nodes` places — the law the lognormal
    cost band integrates over. Exact for normal differences up to that quadrature (under 0.2 points of power
    against a 4,000-panel Simpson integral, ``tests/test_power_preflight.py``).

    :param n_pairs: The pairs the test reads, at least two.
    :param effect: The true mean difference.
    :param difference_sd: The true standard deviation of one pair's difference, positive.
    :param alpha: The two-sided level the test rejects at.
    :return: The probability the test rejects.
    :raises ValueError: Fewer than two pairs, or a spread that is not positive.
    """
    if n_pairs < 2:
        raise ValueError(f"a paired t-test needs at least two pairs, got {n_pairs}")
    if difference_sd <= 0.0:
        raise ValueError(f"the differences' standard deviation must be positive, got {difference_sd}")
    df = n_pairs - 1
    critical = t_critical_two_sided(1.0 - alpha, df)
    noncentrality = abs(effect) * math.sqrt(n_pairs) / difference_sd
    normal = NormalDist()
    total = 0.0
    for node in _chi_square_nodes(df):
        scaled = critical * math.sqrt(node / df)
        total += normal.cdf(noncentrality - scaled) + normal.cdf(-noncentrality - scaled)
    return total / _SPREAD_NODES


def paired_detectable_difference(
    n_pairs: int, difference_sd: float, *, alpha: float, power: float = DETECTABLE_POWER
) -> float:
    """The smallest true mean difference the two-sided paired t-test on ``n_pairs`` pairs finds with ``power``.

    The inverse of :func:`paired_t_power` in the effect, by bisection: the power rises monotonically in
    ``|effect|``. It is in the unit of ``difference_sd``.

    :param n_pairs: The pairs the test reads, at least two.
    :param difference_sd: The standard deviation of one pair's difference, positive.
    :param alpha: The two-sided level each comparison is rejected at — ``α/m`` for the first step of Holm's
        correction over ``m`` comparisons.
    :param power: The power the difference is found with.
    :return: The difference.
    :raises ValueError: As :func:`paired_t_power`, or a ``power`` outside ``(alpha, 1)``.
    """
    if not alpha < power < 1.0:
        raise ValueError(f"power must lie between alpha and 1, got {power}")
    low, high = 0.0, difference_sd
    while paired_t_power(n_pairs, high, difference_sd, alpha=alpha) < power:
        low, high = high, 2.0 * high
    for _ in range(60):
        middle = 0.5 * (low + high)
        if paired_t_power(n_pairs, middle, difference_sd, alpha=alpha) < power:
            low = middle
        else:
            high = middle
    return high


#: The most cases a projection names (:func:`cases_to_clear`, :func:`bounded_cases_to_clear`): past it a projection
#: says "more than" this many.
PROJECTION_CASE_CAP: Final = 10_000


def cases_to_clear(half_width: float, n_cases: int, room: float, *, cap: int = PROJECTION_CASE_CAP) -> int | None:
    """The independent cases a t interval needs for its half-width on ``n_cases`` to shrink within ``room``.

    A t interval's half-width falls close to ``1/√n`` over independent cases once its critical value has settled, so
    ``half_width`` read on ``n_cases`` is within ``room`` from ``⌈n_cases · (half_width / room)²⌉`` cases. Repeats of
    a case are not independent of it: the count is of cases.

    **Not for a bounded interval.** A bounded interval by betting (:func:`bounded_difference_interval`) carries a
    finite-sample excess that falls away as cases grow, so it narrows faster than ``1/√n`` at first, and scaled from
    a few cases it overstates the cases it needs, by about twice from a dozen. Project that one with
    :func:`bounded_cases_to_clear`, which computes it again at each count.

    **Past the cap it names no count.** A room that is a sliver of the half-width asks for more cases than any run
    holds, and where the half-width is about ``1e154`` times the room the count is past the largest float (#1671:
    the square raised ``OverflowError``). No count past ``cap`` is a plan, so every one reads ``cap + 1``, as
    :func:`bounded_cases_to_clear` answers where its search passes the cap, and a page says "more than" the cap.

    :param half_width: The interval's half-width on the side that must clear, in the reading's units, at least 0.
    :param n_cases: The independent cases it was read over, at least 1.
    :param room: How far that side may reach from the true difference and still clear: the margin less the true
        difference, in the same units.
    :param cap: The most cases a plan names.
    :return: The cases, at least 1; ``cap + 1`` where more than ``cap`` are needed, so no realistic number of cases
        clears it; None where ``room`` is not above zero, so no number of cases does.
    :raises ValueError: ``n_cases`` below 1, ``half_width`` negative, or either figure not a number.
    """
    if n_cases < 1:
        raise ValueError(f"an interval is read over at least one case, got {n_cases}")
    if math.isnan(half_width) or math.isnan(room):
        raise ValueError(f"a half-width and its room are numbers, got {half_width} and {room}")
    if half_width < 0:
        raise ValueError(f"a half-width is never negative, got {half_width}")
    if room <= 0:
        return None
    # Compared before it is squared: a ratio of two floats is at worst infinite, and its square past a float raises.
    if half_width / room > math.sqrt((cap + 1) / n_cases):
        return cap + 1
    # A hair under a whole count is that count: 12 · (29.8 / 10)² is 106.5648, and 12 · (10 / 10)² must stay 12.
    return min(cap + 1, max(1, math.ceil(n_cases * (half_width / room) ** 2 - 1e-9)))


#: The most cases a projection of an unpaired rate searches, and the share of its count it bisects to. Each arm's
#: interval is a betting bound read over every case, so reads over thousands of unpaired cases took over a second a
#: row, and a page holding a dozen unclear rows half a minute. A projection searches to 500 cases, or to four times
#: the cases the run observed where that is more, so it never stops short of the run itself; past its cap a plan
#: reads "more than" the cap, and below it is counted to within five percent.
UNPAIRED_PROJECTION_CAP: Final = 500
UNPAIRED_PROJECTION_RESOLUTION: Final = 0.05


#: How many orders of a repeated sample :func:`bounded_cases_to_clear` reads the bounded interval in, taking the median
#: reach: a betting interval on one order of a sample lands up to a third either side of another order's.
PROJECTION_ORDERS: Final = 5


@functools.lru_cache(maxsize=4096)
def _repeated_reach(
    control: tuple[float, ...],
    contrast: tuple[float, ...],
    n_cases: int,
    *,
    paired: bool,
    value_range: tuple[float, float],
    confidence: float,
) -> float | None:
    """How far below its own estimate the bounded interval reaches on the observed cases repeated to ``n_cases``: the
    median over :data:`PROJECTION_ORDERS` seeded orders of them, so neither the order the cases were listed in nor one
    lucky order decides it."""
    pairs = sorted(zip(control, contrast)) if paired else None
    reaches = []
    for seed in range(PROJECTION_ORDERS):
        shuffle = SeededDraw(f"projection-order-{seed}-{n_cases}").shuffle
        if pairs is not None:
            repeated = [pairs[index % len(pairs)] for index in range(n_cases)]
            shuffle(repeated)
            a, b = [x for x, _ in repeated], [y for _, y in repeated]
        else:
            a = [sorted(control)[index % len(control)] for index in range(n_cases)]
            b = [sorted(contrast)[index % len(contrast)] for index in range(n_cases)]
            shuffle(a)
            shuffle(b)
        interval = bounded_difference_interval(a, b, paired=paired, value_range=value_range, confidence=confidence)
        if interval is None:
            return None
        reaches.append((sum(b) - sum(a)) / n_cases - interval[0])
    return sorted(reaches)[len(reaches) // 2]


def bounded_cases_to_clear(
    control: Sequence[float],
    contrast: Sequence[float],
    *,
    paired: bool,
    value_range: tuple[float, float],
    confidence: float,
    room: float,
    cap: int = PROJECTION_CASE_CAP,
    resolution: float = 0.0,
) -> int | None:
    """The fewest cases at which the bounded interval, on cases like these, reaches no further than ``room`` below
    its estimate, to within ``resolution`` of it.

    **Cases like these** are the observed per-case values repeated in order to ``N`` cases (case ``i`` is observed
    case ``i mod n``, pairs kept together): the run's own spread, taken as the spread new cases would have. At each
    ``N`` the bounded interval (:func:`bounded_difference_interval`) is computed again, so its small-sample excess
    is in the count, not scaled from it: scaling a dozen cases' bounded interval by ``1/√n`` overstates the cases it
    needs, by up to about twice. The reach is measured from the repeated sample's own estimate, so the count holds
    wherever the true difference sits: ``room`` is the margin less that difference.

    The search starts at the cases observed, doubles until the reach is within ``room`` or passes ``cap``, then
    bisects, so a projection reads about ``2·log2(N/n)`` intervals. It is the size to plan, at the spread these cases
    showed, never a promise that the next run settles: a fresh sample's interval lands either side of it. With a
    ``resolution`` the bisection stops once the count that fails is within that share of the count that clears, and
    answers the one that clears: an interval read over many cases costs in proportion to them, and a plan needs no
    exact count in the hundreds.

    :param control: The control's per-case values, aligned with ``contrast`` when ``paired``.
    :param contrast: The arm's per-case values, oriented so higher is better.
    :param paired: Whether the two are one-to-one on the same cases.
    :param value_range: The reading's declared inclusive bounds.
    :param confidence: The two-sided coverage the interval is read at, the family's level.
    :param room: How far below the estimate the interval may reach, in the reading's units.
    :param cap: The most cases searched.
    :param resolution: The share of the count the bisection may stop within, from 0 (the exact fewest) below 1.
    :return: The cases, the observed count where it already clears; ``cap + 1`` where even ``cap`` does not; None
        where ``room`` is not above zero, or no interval can be computed on these values.
    """
    if room <= 0 or len(control) < 2 or len(contrast) < 2:
        return None
    observed = len(control) if paired else max(len(control), len(contrast))
    a, b = tuple(float(v) for v in control), tuple(float(v) for v in contrast)

    def clears(n_cases: int) -> bool | None:
        reach = _repeated_reach(a, b, n_cases, paired=paired, value_range=value_range, confidence=confidence)
        return None if reach is None else reach <= room

    first = clears(observed)
    if first is None:
        return None
    if first:
        return observed
    low, high = observed, observed
    while True:
        high = min(2 * high, cap)
        if clears(high):
            break
        if high >= cap:
            return cap + 1
        low = high
    # ``low`` fails and ``high`` clears: the fewest that clear lies above ``low``, at most ``high``.
    while high - low > max(1, int(high * resolution)):
        middle = (low + high) // 2
        if clears(middle):
            high = middle
        else:
            low = middle
    return high


#: Bisection steps for :func:`smallest_separable_move`: the move is found to ``width · 2^-40``.
_MOVE_STEPS = 40


def smallest_separable_move(
    cases: int,
    *,
    value_range: tuple[float, float],
    alpha: float = SIGNIFICANCE_ALPHA,
    confidence: float = INTERVAL_LEVEL,
) -> float | None:
    """The smallest move ``mean(b) − mean(a)``, held by every one of ``cases`` pairs, that the paired bounded test
    separates: its resolution at that many cases, the least any reading of them can show.

    Separated is what a contrast reads it as: the p of :func:`bounded_separation_p` under ``alpha`` and the interval
    of :func:`bounded_difference_interval` at ``confidence`` clear of zero. A move that is not the same on every case
    has spread, and the test needs more than this to separate it, so the figure is a floor of what the cases can
    show, never a promise that a move above it separates. It is the gate's own test that is inverted, not a normal
    approximation: the betting test's price for holding α on coarse values at every n is a wider floor than a binomial
    test's. Found by bisection on the move, across which the test's verdict changes once: checked on a grid of
    1/10,000 of the range at every count from 2 to 25, and held by a test on a grid of 1/500.

    :param cases: The pairs read.
    :param value_range: The reading's declared inclusive bounds.
    :param alpha: The two-sided level the p is read against.
    :param confidence: The interval's two-sided coverage.
    :return: The move, in the reading's units, above 0 and at most the range's width; None when even the whole width,
        held on every case, would not separate at this count.
    """
    low, high = float(value_range[0]), float(value_range[1])
    width = high - low

    def separates(move: float) -> bool:
        a, b = [low] * cases, [low + move] * cases
        p = bounded_separation_p(a, b, paired=True, value_range=value_range, alpha=alpha)
        interval = bounded_difference_interval(a, b, paired=True, value_range=value_range, confidence=confidence)
        return p is not None and p < alpha and interval is not None and interval[0] > 0.0

    if not separates(width):
        return None
    kept, separated = 0.0, width
    for _ in range(_MOVE_STEPS):
        middle = (kept + separated) / 2.0
        if separates(middle):
            separated = middle
        else:
            kept = middle
    return separated


class VarianceComponents(NamedTuple):
    """How one reading varies across cases and across repeats of one case, estimated from earlier runs.

    ``within_case`` is the pooled variance of repeats around their case's mean; ``between_case`` the variance
    of case levels around the run's mean, with the repeat noise each case mean carries taken out (the
    one-way random-effects method of moments, floored at zero). Both are variances, in the reading's unit
    squared.
    """

    within_case: float
    #: The degrees of freedom behind ``within_case``: every repeat beyond a case's first, over every run.
    within_df: int
    between_case: float
    #: The cases behind ``between_case``, summed over the runs that had two or more.
    n_cases: int
    #: How many cases (over every run) were repeated, and so carried a within-case spread.
    n_repeated_cases: int


def variance_components(runs: Sequence[Sequence[Sequence[float]]]) -> VarianceComponents | None:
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
    overflowed = False
    for run in runs:
        for case in run:
            if len(case) >= 2:
                mean = math.fsum(case) / len(case)
                try:
                    within_ss += math.fsum((value - mean) ** 2 for value in case)
                except OverflowError:
                    overflowed = True
                within_df += len(case) - 1
                repeated += 1
    if repeated < 2:
        return None
    within = within_ss / within_df
    if overflowed or within == math.inf:
        within = _scaled_within_variance(runs, within_df, plain=None if overflowed else within)
    between_weighted = 0.0
    between_df = 0
    n_cases = 0
    shares: list[float] = []
    counts: list[int] = []
    for run in runs:
        cases = [case for case in run if case]
        if len(cases) < 2:
            continue
        means = [math.fsum(case) / len(case) for case in cases]
        spread = _square(_sample_std(means), what="between-case variance", values=means)
        noise = within * math.fsum(1.0 / len(case) for case in cases) / len(cases)
        shares.append(max(0.0, spread - noise))
        counts.append(len(cases) - 1)
        between_weighted += counts[-1] * shares[-1]
        between_df += len(cases) - 1
        n_cases += len(cases)
    if between_df == 0:
        return None
    between = between_weighted / between_df
    if between == math.inf and all(map(math.isfinite, shares)):
        between = _scaled_weighted_mean(shares, counts)
    return VarianceComponents(within, within_df, between, n_cases, repeated)


def _scaled_within_variance(runs: Sequence[Sequence[Sequence[float]]], within_df: int, *, plain: float | None) -> float:
    """The pooled within-case variance where its plain sum of squares passed the float range: each repeat's
    deviation from its case's mean, through :func:`_root_sum_of_squares`, and squared back.

    :param plain: The plain form's variance where it read one (infinite), or None where it raised.
    :raises ValueError: The variance is past the float range, or the plain form raised on values not all finite.
    """
    repeats = [value for run in runs for case in run if len(case) >= 2 for value in case]
    if not all(map(math.isfinite, repeats)):
        if plain is None:
            raise _past_float_range("within-case variance", [value for value in repeats if math.isfinite(value)])
        return plain
    deviations: list[float] = []
    for run in runs:
        for case in run:
            if len(case) >= 2:
                mean = math.fsum(case) / len(case)
                deviations.extend(value - mean for value in case)
    what = "within-case variance"
    root = _root_sum_of_squares(deviations, within_df, what=what, values=repeats)
    return _square(root, what=what, values=repeats)


def _scaled_weighted_mean(values: Sequence[float], weights: Sequence[int]) -> float:
    """``Σ w·v / Σ w`` for finite values whose weighted sum passes the float range: summed divided by the largest
    value, and multiplied back."""
    scale = max(map(abs, values))
    return scale * (math.fsum(w * (v / scale) for v, w in zip(values, weights, strict=True)) / math.fsum(weights))


def paired_case_variance(
    pairs: Sequence[tuple[Sequence[Sequence[float]], Sequence[Sequence[float]]]], within_case: float
) -> tuple[float, int] | None:
    """The between-case variance of a paired difference: how much two arms disagree about the same case.

    Each pair is two earlier runs' repeats over the cases both ran, aligned by case. A case's difference of
    means varies by how differently the two arms find that case (what pairing does not cancel) and by both
    sides' repeat noise; the noise's share, ``within_case · (1/k_a + 1/k_b)`` averaged over the cases, is taken
    out of the differences' sample variance, floored at zero, and the pairs pooled by ``cases − 1``.

    :param pairs: Per pair of runs, ``(one run's cases, the other's)``, case-aligned, each case its repeats' values.
    :param within_case: The pooled within-case variance (:func:`variance_components`).
    :return: ``(variance, cases behind it)``, or ``None`` when no pair shares two cases.
    """
    weighted = 0.0
    df = 0
    n_cases = 0
    shares: list[float] = []
    counts: list[int] = []
    for left, right in pairs:
        aligned = [(a, b) for a, b in zip(left, right, strict=True) if a and b]
        if len(aligned) < 2:
            continue
        diffs = [math.fsum(b) / len(b) - math.fsum(a) / len(a) for a, b in aligned]
        noise = within_case * math.fsum(1.0 / len(a) + 1.0 / len(b) for a, b in aligned) / len(aligned)
        shares.append(max(0.0, _square(_sample_std(diffs), what="paired case variance", values=diffs) - noise))
        counts.append(len(aligned) - 1)
        weighted += counts[-1] * shares[-1]
        df += len(aligned) - 1
        n_cases += len(aligned)
    if df == 0:
        return None
    variance = weighted / df
    if variance == math.inf and all(map(math.isfinite, shares)):
        variance = _scaled_weighted_mean(shares, counts)
    return variance, n_cases


__all__ = [
    "BAR_SEED_HALF_WIDTH_FRACTION",
    "CasesRead",
    "DECLARED_DIRECTION_SHARE",
    "DETECTABLE_POWER",
    "ADVICE_BARS",
    "EVIDENCE_STEPS",
    "EQUIVALENCE_NEEDS_RANGE",
    "EQUIVALENCE_TEST_NAME",
    "GUARDRAIL_HELD_NEEDS_RANGE",
    "GUARDRAIL_OUTSIDE_RANGE",
    "GuardrailVerdict",
    "INTERVAL_LEVEL",
    "MIN_PAIRS_FOR_CORRELATION",
    "PROJECTION_CASE_CAP",
    "UNPAIRED_PROJECTION_CAP",
    "UNPAIRED_PROJECTION_RESOLUTION",
    "PROJECTION_ORDERS",
    "MULTIPLE_COMPARISON_CORRECTION",
    "PAIRED_TEST_NAME",
    "PPI_MIN_LABELLED_RESULTS",
    "SIGNIFICANCE_ALPHA",
    "SKEWED_INTERVAL_WITHHELD",
    "interval_withheld",
    "SMALL_N_BAND_FLOOR",
    "UNPAIRED_TEST_NAME",
    "ChangeLabel",
    "ChangeVerdict",
    "DirectionBet",
    "KappaMoments",
    "LevelDifference",
    "SignificanceResult",
    "VarianceComponents",
    "bar_seed",
    "advice_path",
    "bet_decided_at",
    "bet_evidence",
    "bet_reached",
    "bounded_mean_p",
    "case_means",
    "case_rate_interval",
    "cases_short",
    "cases_to_clear",
    "cases_worse",
    "ci_half_width",
    "clustered_standard_error",
    "cohen_kappa",
    "composite_significance",
    "contrast_cases",
    "contrast_samples",
    "direction_bet",
    "ReadingCounts",
    "unread_samples",
    "difference_interval",
    "equivalence_untested_reason",
    "exact_decimal",
    "bet_order",
    "bounded_cases_to_clear",
    "bounded_difference_interval",
    "bounded_mean_interval",
    "covering_interval",
    "INTERVAL_ROUNDING",
    "interval_holds",
    "interval_permits_separation",
    "bounded_mean_lower_bound",
    "guardrail_decision",
    "guardrail_whichever_way",
    "hedges_j",
    "holm_adjust",
    "interval_clears",
    "kappa_moments",
    "level_difference",
    "lost_trials_could_flip",
    "lognormal_sum_prediction_band",
    "mean_interval",
    "no_spread_p",
    "observed_mean_interval",
    "paired_case_variance",
    "paired_change",
    "paired_detectable_difference",
    "paired_equivalence",
    "paired_t_power",
    "pairing_correlation",
    "PredictionPoweredMean",
    "prediction_powered_mean",
    "pooled_rate_interval",
    "reading_mean_interval",
    "proportion_interval",
    "separation_p",
    "separation_test",
    "smallest_separable_move",
    "SeparationTest",
    "bounded_separation_p",
    "UNIFORM_MOVE_NEEDS_RANGE",
    "UNIFORM_MOVE_OUTSIDE_RANGE",
    "unseen_share",
    "small_sample_case_means",
    "standard_error_of_mean",
    "t_critical_two_sided",
    "variance_components",
    "wilson_interval",
]
