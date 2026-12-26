"""Seeded simulation support: data with a known truth, the Monte-Carlo arithmetic, and reference answers.

The statistics tests that pin an output on a fixed input say the arithmetic is what it was. They cannot
say the number is RIGHT: that an interval labelled 95% covers the truth 95% of the time, that a test at
α=0.05 calls a difference that is not there 5% of the time, or that a family correction holds the
family's error at α. Those are properties of a procedure over many draws, so they are checked by
drawing, from a generator whose truth is known, at the sample sizes the engine sees: 2–15 cases and
1–5 repeats (the engine's default ``k`` is 3; a classifier bank runs 8–20 cases).

Four parts, each usable on its own:

- **A seeded stream read in bulk** (:class:`SeededDraws`): a :class:`random.Random`'s own draws, the same floats in the
  same order, fetched from the generator thousands at a time.
- **Generators** (:func:`draw_clustered`, :func:`draw_paired_arms`, :func:`draw_binary_paired_arms`,
  :func:`draw_confusion`, :func:`draw_rater_pairs`). Every one takes a :class:`random.Random`, so a
  test owns its seed, and every one documents the truth it was drawn around.
- **Monte-Carlo bounds** (:func:`at_most`, :func:`at_least`, :func:`within`). A simulated rate is an
  estimate; its tolerance band is derived from its own standard error, never chosen.
- **Reference answers** (:func:`student_t_two_sided_mass`, :func:`student_t_critical`,
  :func:`paired_t_power`, :func:`hedges_correction`). Computed here from closed forms that share no code
  with the engine's own (its Student-t runs through the incomplete beta function; these through the
  integer-df trigonometric series and a direct integral), so a reference cannot agree with the engine by
  inheriting its mistake.
"""

from __future__ import annotations

import math
import random
import struct
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from fractions import Fraction
from statistics import NormalDist
from typing import Protocol

from threetears.evals.analysis.stats import (
    SIGNIFICANCE_ALPHA,
    SeparationTest,
    bounded_difference_interval,
    bounded_mean_p,
    bounded_separation_p,
    difference_interval,
    exact_decimal,
    holm_adjust,
    interval_permits_separation,
    paired_equivalence,
    separation_test,
)
from threetears.evals.kernel.metrics import confusion_cell

__all__ = [
    "TOLERANCE_Z",
    "ClusteredDesign",
    "Draws",
    "FamilyVerdict",
    "SeededDraws",
    "at_least",
    "at_most",
    "campaign_verdicts",
    "case_means",
    "family_verdicts",
    "draw_binary_paired_arms",
    "draw_clustered",
    "draw_confusion",
    "draw_paired_arms",
    "draw_rater_pairs",
    "engine_separation",
    "hedges_correction",
    "monte_carlo_se",
    "paired_t_power",
    "student_t_critical",
    "student_t_two_sided_mass",
    "within",
]

# ---------------------------------------------------------------------------------------------------
# A seeded stream read in bulk
# ---------------------------------------------------------------------------------------------------


class Draws(Protocol):
    """What a simulation draws from: :class:`random.Random` or :class:`SeededDraws`, the same stream for one seed."""

    def random(self) -> float: ...

    def gauss(self, mu: float = 0.0, sigma: float = 1.0) -> float: ...


class SeededDraws:
    """``random.Random(seed)``'s own stream, read in bulk: :meth:`random` and :meth:`gauss` return exactly the floats
    that generator's would, in the same order, however the two are interleaved.

    **Why.** On the testament pool every call into the generator is recorded (a read of entropy, which decides whether
    a result can be cached), and the recording costs about a microsecond a call: a simulation of millions of draws
    spent more on it than on its own arithmetic. Here the generator is called once per :data:`_BULK` draws.

    **How it stays the same stream.** CPython's ``random()`` is ``(a >> 5) * 2**26 + (b >> 6)`` over ``2**53`` for the
    generator's next two 32-bit words ``a`` and ``b``, and ``getrandbits(k)`` returns the next ``k / 32`` words with the
    first least significant; every step of the rebuild is exact in floating point (the sum is below ``2**53``). And
    ``gauss`` is ``random.gauss``'s Box-Muller, the second value of each pair kept for the next call. Each stream checks
    both against a fresh ``random.Random(seed)`` when it is made, so an interpreter that draws otherwise fails loudly
    rather than measuring another stream. Only :meth:`random` and :meth:`gauss` are served: a simulation that asks the
    generator anything else (``choice``, ``shuffle``) draws from :class:`random.Random` itself.
    """

    #: Draws fetched from the generator at a time.
    _BULK = 4096

    def __init__(self, seed: int | str) -> None:
        self._generator = random.Random(seed)
        self._values: Iterator[float] = iter(())
        self._next_normal: float | None = None
        probe = random.Random(seed)
        expected = [probe.random() for _ in range(4)]
        first = self._fetch()
        if first[:4] != expected:
            raise RuntimeError(f"this interpreter's generator does not draw as SeededDraws rebuilds it: seed {seed!r}")
        probe = random.Random(seed)
        if self._box_muller(first[0], first[1]) != (probe.gauss(), probe.gauss()):
            raise RuntimeError(f"this interpreter's gauss is not the Box-Muller SeededDraws reads: seed {seed!r}")
        self._values = iter(first)

    def _fetch(self) -> list[float]:
        words = struct.unpack(
            f"<{2 * self._BULK}I", self._generator.getrandbits(64 * self._BULK).to_bytes(8 * self._BULK, "little")
        )
        return [
            ((a >> 5) * 67108864.0 + (b >> 6)) * (1.0 / 9007199254740992.0) for a, b in zip(words[0::2], words[1::2])
        ]

    @staticmethod
    def _box_muller(first: float, second: float) -> tuple[float, float]:
        """``random.gauss``'s pair from two uniforms, in the order it returns them."""
        x2pi = first * _TWO_PI
        g2rad = math.sqrt(-2.0 * math.log(1.0 - second))
        return math.cos(x2pi) * g2rad, math.sin(x2pi) * g2rad

    def random(self) -> float:
        """The stream's next draw on ``[0, 1)``, as ``random.Random.random``."""
        value = next(self._values, None)
        if value is None:
            self._values = iter(self._fetch())
            value = next(self._values)
        return value

    def gauss(self, mu: float = 0.0, sigma: float = 1.0) -> float:
        """The stream's next normal draw, as ``random.Random.gauss``."""
        z = self._next_normal
        self._next_normal = None
        if z is None:
            z, self._next_normal = self._box_muller(self.random(), self.random())
        return mu + z * sigma


#: ``random``'s own constant for the Box-Muller angle.
_TWO_PI = 2.0 * math.pi


# ---------------------------------------------------------------------------------------------------
# Monte-Carlo bounds
# ---------------------------------------------------------------------------------------------------

#: How many Monte-Carlo standard errors a simulated rate may sit from the value it is checked against.
#: Four: a one-sided normal tail of about 3e-5 per check, so a suite of ~60 checks raises a false alarm
#: under a changed seed well under 1% of the time, while a rate one percentage point off at a few
#: thousand replicates still lands outside the band.
TOLERANCE_Z = 4.0


def monte_carlo_se(rate: float, replicates: int) -> float:
    """The standard error of a simulated rate whose true value is ``rate``: ``sqrt(rate (1 - rate) / replicates)``.

    :param rate: The rate the simulation would converge to — the nominal, when checking against it.
    :ptype rate: float
    :param replicates: Independent replicates behind the estimate.
    :ptype replicates: int
    """
    return math.sqrt(rate * (1.0 - rate) / replicates)


def at_most(nominal: float, replicates: int) -> float:
    """The largest simulated rate still consistent with a true rate of ``nominal``: ``nominal + 4 SE``."""
    return nominal + TOLERANCE_Z * monte_carlo_se(nominal, replicates)


def at_least(nominal: float, replicates: int) -> float:
    """The smallest simulated rate still consistent with a true rate of ``nominal``: ``nominal - 4 SE``."""
    return nominal - TOLERANCE_Z * monte_carlo_se(nominal, replicates)


def within(observed: float, nominal: float, replicates: int) -> bool:
    """Whether ``observed`` is within :data:`TOLERANCE_Z` standard errors of ``nominal`` on either side."""
    return at_least(nominal, replicates) <= observed <= at_most(nominal, replicates)


# ---------------------------------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ClusteredDesign:
    """Cases × repeats, the shape every arm's observations take.

    A case is the independent draw; its repeats share the case's own level and differ by repeat noise.
    ``between_case_sd`` is the spread of case levels around the arm's mean, ``repeat_sd`` the spread of
    one observation around its case's level, so the intra-case correlation of two repeats is
    ``between² / (between² + repeat²)``.

    :ivar n_cases: Cases, at least one.
    :ivar repeats: Repeats per case (the engine's ``k``), at least one.
    :ivar between_case_sd: Standard deviation of case levels.
    :ivar repeat_sd: Standard deviation of one observation around its case's level.
    """

    n_cases: int
    repeats: int
    between_case_sd: float = 1.0
    repeat_sd: float = 0.5


def draw_clustered(rng: random.Random, design: ClusteredDesign, *, mean: float = 0.0) -> list[list[float]]:
    """One arm's normal observations, grouped by case. Truth: every observation's expectation is ``mean``.

    :return: ``n_cases`` lists of ``repeats`` observations each.
    :rtype: list[list[float]]
    """
    observations = []
    for _ in range(design.n_cases):
        level = mean + rng.gauss(0.0, design.between_case_sd)
        observations.append([level + rng.gauss(0.0, design.repeat_sd) for _ in range(design.repeats)])
    return observations


def draw_paired_arms(
    rng: random.Random, design: ClusteredDesign, *, effect: float = 0.0, correlation: float = 0.5
) -> tuple[list[list[float]], list[list[float]]]:
    """A control and a contrast over the SAME cases, normal, grouped by case.

    Each case has a level on each arm; the two levels have standard deviation ``between_case_sd`` and
    correlation ``correlation`` (how alike the arms find the same case, which is what pairing buys).
    The contrast's expectation is the control's plus ``effect``, at every case. Truth: the per-case
    difference of case means is normal with mean ``effect`` and variance
    ``2 between² (1 - correlation) + 2 repeat² / repeats``.

    :return: ``(control, contrast)``, each ``n_cases`` lists of ``repeats`` observations, case-aligned.
    :rtype: tuple[list[list[float]], list[list[float]]]
    """
    shared_weight = math.sqrt(correlation)
    own_weight = math.sqrt(1.0 - correlation)
    control, contrast = [], []
    for _ in range(design.n_cases):
        shared = rng.gauss(0.0, 1.0)
        levels = (
            design.between_case_sd * (shared_weight * shared + own_weight * rng.gauss(0.0, 1.0)),
            effect + design.between_case_sd * (shared_weight * shared + own_weight * rng.gauss(0.0, 1.0)),
        )
        control.append([levels[0] + rng.gauss(0.0, design.repeat_sd) for _ in range(design.repeats)])
        contrast.append([levels[1] + rng.gauss(0.0, design.repeat_sd) for _ in range(design.repeats)])
    return control, contrast


def _logistic(value: float) -> float:
    return 1.0 / (1.0 + math.exp(-value))


def draw_binary_paired_arms(
    rng: random.Random,
    n_cases: int,
    repeats: int,
    *,
    base_rate: float,
    between_case_sd: float = 1.0,
    effect: float = 0.0,
) -> tuple[list[list[float]], list[list[float]]]:
    """A control and a contrast over the SAME cases, each observation a pass (1.0) or a fail (0.0).

    A case's pass probability is ``logistic(logit(base_rate) + between_case_sd * z_case)`` on the control
    and the same plus ``effect`` on the logit scale on the contrast, ``z_case`` shared by both arms: some
    cases are hard for every arm. Repeats are independent given the case. Truth: with ``effect=0`` every
    case has the same pass probability on both arms, so no difference exists to find.

    :return: ``(control, contrast)``, each ``n_cases`` lists of ``repeats`` 0.0/1.0 observations.
    :rtype: tuple[list[list[float]], list[list[float]]]
    """
    logit = math.log(base_rate / (1.0 - base_rate))
    control, contrast = [], []
    for _ in range(n_cases):
        level = logit + between_case_sd * rng.gauss(0.0, 1.0)
        p_control, p_contrast = _logistic(level), _logistic(level + effect)
        control.append([1.0 if rng.random() < p_control else 0.0 for _ in range(repeats)])
        contrast.append([1.0 if rng.random() < p_contrast else 0.0 for _ in range(repeats)])
    return control, contrast


def case_means(observations: Sequence[Sequence[float]]) -> list[float]:
    """Each case's mean over its repeats — the unit every engine comparison tests."""
    return [sum(case) / len(case) for case in observations]


def draw_confusion(
    rng: random.Random,
    labels: Sequence[str],
    *,
    cases_per_label: int,
    repeats: int,
    accuracy: float,
    intra_case_correlation: float,
) -> list[tuple[str, str]]:
    """A classifier's observations over a balanced bank, every repeat of every case, each tagged with its case.

    Each case expects one label (``cases_per_label`` cases per label). A case has its own probability of
    being classified correctly, drawn from a Beta with mean ``accuracy`` and intra-case correlation
    ``intra_case_correlation`` (0 = every repeat independent; near 1 = a case is right on every repeat
    or wrong on every repeat, the near-deterministic classifier). A wrong answer is one of the other labels,
    uniformly. Truth: every label's recall AND precision is ``accuracy`` (balanced bank, symmetric errors:
    each label receives ``(1 - accuracy) / (L - 1)`` of each other label's cases, which sums to its own
    missed share).

    :return: One ``(confusion_cell value, test case id)`` per observation, the shape
        :func:`~threetears.evals.analysis.confusion.label_statistics` reads: the case is what lets its
        intervals count cases rather than repeats.
    :rtype: list[tuple[str, str]]
    """
    if intra_case_correlation > 0.0:
        concentration = 1.0 / intra_case_correlation - 1.0
        alpha, beta = accuracy * concentration, (1.0 - accuracy) * concentration
    observations: list[tuple[str, str]] = []
    for expected in labels:
        others = [label for label in labels if label != expected]
        for index in range(cases_per_label):
            case = f"{expected}-{index}"
            right = rng.betavariate(alpha, beta) if intra_case_correlation > 0.0 else accuracy
            for _ in range(repeats):
                predicted = expected if rng.random() < right else rng.choice(others)
                observations.append((confusion_cell(expected, predicted), case))
    return observations


def draw_rater_pairs(
    rng: random.Random,
    n: int,
    categories: Sequence[int],
    *,
    marginal: Sequence[float],
    agreement: float,
) -> list[tuple[int, int]]:
    """Two raters' answers over ``n`` items, at a known population kappa.

    The first rater draws from ``marginal``; the second copies the first with probability ``agreement``
    and otherwise draws independently from the same ``marginal``. Truth: the population kappa is
    ``agreement`` under ANY disagreement cost with zero on the diagonal — unweighted, quadratic, or with a
    category off the scale — because the observed disagreement is exactly ``1 - agreement`` times the
    disagreement independent raters with these marginals would show, and kappa is one minus that ratio.

    :return: ``n`` ``(first, second)`` pairs.
    :rtype: list[tuple[int, int]]
    """
    pairs = []
    for _ in range(n):
        first = rng.choices(categories, weights=marginal)[0]
        second = first if rng.random() < agreement else rng.choices(categories, weights=marginal)[0]
        pairs.append((first, second))
    return pairs


# ---------------------------------------------------------------------------------------------------
# Reference answers, independent of the engine's arithmetic
# ---------------------------------------------------------------------------------------------------


def student_t_two_sided_mass(t: float, df: int) -> float:
    """``P(|T| <= t)`` for Student's t on an integer ``df``, by the closed-form trigonometric series.

    Abramowitz & Stegun 26.7.3 (odd df) and 26.7.4 (even df), with ``θ = atan(t / sqrt(df))``. Exact for
    integer df and sharing nothing with the engine's incomplete-beta route.

    :param t: A non-negative statistic.
    :ptype t: float
    :param df: Degrees of freedom, at least 1.
    :ptype df: int
    """
    theta = math.atan(abs(t) / math.sqrt(df))
    cosine, sine = math.cos(theta), math.sin(theta)
    if df % 2 == 1:
        series, term = 0.0, cosine
        for j in range(1, (df - 1) // 2 + 1):
            if j > 1:
                term *= cosine * cosine * (2 * j - 2) / (2 * j - 1)
            series += term
        return 2.0 / math.pi * (theta + sine * series) if df > 1 else 2.0 / math.pi * theta
    series, term = 1.0, 1.0
    for j in range(1, df // 2):
        term *= cosine * cosine * (2 * j - 1) / (2 * j)
        series += term
    return sine * series


def student_t_critical(confidence: float, df: int) -> float:
    """The ``t`` with ``P(|T| <= t) = confidence`` on an integer ``df``, by bisection on the closed form."""
    low, high = 0.0, 1.0e4
    for _ in range(200):
        middle = 0.5 * (low + high)
        if student_t_two_sided_mass(middle, df) < confidence:
            low = middle
        else:
            high = middle
    return 0.5 * (low + high)


def paired_t_power(n: int, effect_size: float, alpha: float) -> float:
    """The power of a two-sided one-sample (paired) t-test on ``n`` differences at standardized effect ``effect_size``.

    ``P(|T'| > c)`` for the noncentral t with ``n - 1`` df and noncentrality ``effect_size * sqrt(n)``,
    ``c`` the two-sided critical value at ``alpha``. Computed as an integral over ``S = sqrt(V)``,
    ``V ~ χ²(df)``: ``power = E[Φ(δ - c S/√df) + Φ(-δ - c S/√df)]``, by Simpson's rule on 4,000 panels
    of ``[0, √df + 12]`` — far past where the χ density has any mass.
    """
    df = n - 1
    critical = student_t_critical(1.0 - alpha, df)
    noncentrality = effect_size * math.sqrt(n)
    normal = NormalDist()
    log_norm = (df / 2.0 - 1.0) * math.log(2.0) + math.lgamma(df / 2.0)

    def integrand(s: float) -> float:
        if s == 0.0:
            density = 0.0 if df > 1 else math.exp(-log_norm)
        else:
            density = math.exp((df - 1) * math.log(s) - s * s / 2.0 - log_norm)
        scaled = critical * s / math.sqrt(df)
        return density * (normal.cdf(noncentrality - scaled) + normal.cdf(-noncentrality - scaled))

    panels, upper = 4000, math.sqrt(df) + 12.0
    width = upper / panels
    total = integrand(0.0) + integrand(upper)
    for index in range(1, panels):
        total += (4.0 if index % 2 else 2.0) * integrand(index * width)
    return total * width / 3.0


def hedges_correction(df: int) -> float:
    """``E[d̂] / δ`` for a standardized mean difference whose SD has ``df`` degrees of freedom.

    ``J(df)^-1`` with ``J(df) = Γ(df/2) / (sqrt(df/2) Γ((df-1)/2))`` (Hedges 1981): the factor by which
    the sample effect size overstates the population one on average.
    """
    return math.exp(math.lgamma((df - 1) / 2.0) - math.lgamma(df / 2.0)) * math.sqrt(df / 2.0)


# ---------------------------------------------------------------------------------------------------
# The engine's family rules, composed from its public statistics
# ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FamilyVerdict:
    """One contrast-against-control comparison as the family rule decides it.

    :ivar p_raw: The separation test's two-sided p, or None when it ran no test.
    :ivar p_adjusted: The Holm-adjusted p over the family, or None when there was no raw p.
    :ivar verdict: ``untested``, ``not_separated``, ``equivalent``, ``improved`` or ``regressed``.
    :ivar interval: The interval on the difference at the family's level, or None when no test ran.
    :ivar equivalence_p_adjusted: The adjusted TOST p, or None when no equivalence test ran.
    """

    p_raw: float | None
    p_adjusted: float | None
    verdict: str
    interval: tuple[float, float] | None = None
    equivalence_p_adjusted: float | None = None


def engine_separation(
    a: Sequence[float],
    b: Sequence[float],
    *,
    paired: bool,
    value_range: tuple[float, float] | None,
    alpha: float = SIGNIFICANCE_ALPHA,
) -> SeparationTest:
    """The test an engine family reads one comparison by, restated: on the range 0 to 1 with every value inside it, the
    bounded test whatever the spread (paired, :func:`bounded_separation_p` with no mixture, its stakes tuned to
    ``alpha``, the bet the engine's bounded interval is drawn by; unpaired, :func:`_unpaired_p`), identical values
    reading p 1; otherwise
    :func:`~threetears.evals.analysis.stats.separation_test`, the t-test where the values have spread."""
    tested = separation_test(a, b, paired=paired, value_range=value_range)
    return _engine_separation_of(tested, a, b, paired=paired, value_range=value_range, alpha=alpha)


def _engine_separation_of(
    tested: SeparationTest,
    a: Sequence[float],
    b: Sequence[float],
    *,
    paired: bool,
    value_range: tuple[float, float] | None,
    alpha: float,
) -> SeparationTest:
    """:func:`engine_separation` given the comparison's :func:`separation_test`, which does not depend on ``alpha``:
    read once, it serves every level a family reads the comparison at."""
    if (
        value_range is None
        or tuple(value_range) != (0.0, 1.0)
        or any(not 0.0 <= v <= 1.0 for v in (*a, *b))
        or tested.basis == "identical"
    ):
        return tested
    p = (
        bounded_separation_p(a, b, paired=True, value_range=value_range, alpha=alpha)
        if paired
        else _unpaired_p(a, b, alpha)
    )
    return tested if p is None else SeparationTest(p, "bounded")


def _unpaired_p(a: Sequence[float], b: Sequence[float], alpha: float) -> float | None:
    """The engine's unpaired bounded p on 0 to 1, restated: each direction twice the least, over the cut between the two
    means (bisected 40 times), of the larger of the bet against ``mean(lower) >= cut`` and the bet against
    ``mean(upper) <= cut``, each staked at ``alpha``/4 as the unpaired bounded interval's ends are; twice the smaller
    direction."""
    if len(a) < 2 or len(b) < 2:
        return None

    def direction(lower: Sequence[float], upper: Sequence[float]) -> float:
        def below(cut: float) -> float:
            return bounded_mean_p([-exact_decimal(v) for v in lower], -cut, (-1.0, 0.0), alpha=alpha / 4.0)

        def above(cut: float) -> float:
            return bounded_mean_p(upper, cut, (0.0, 1.0), alpha=alpha / 4.0)

        low, high = 0.0, 1.0
        least = min(max(below(cut), above(cut)) for cut in (low, high))
        for _ in range(40):
            middle = (low + high) / 2.0
            left, right = below(middle), above(middle)
            least = min(least, max(left, right))
            if left > right:
                low = middle
            else:
                high = middle
        return min(1.0, 2.0 * least)

    return min(1.0, 2.0 * min(direction(a, b), direction(b, a)))


def family_verdicts(
    comparisons: Sequence[tuple[dict[str, float], dict[str, float], bool]],
    *,
    margins: Sequence[float | None] | None = None,
    value_ranges: Sequence[tuple[float, float] | None] | None = None,
    alpha: float = SIGNIFICANCE_ALPHA,
) -> list[FamilyVerdict]:
    """Decide one family of comparisons by its own tests, corrected together by Holm's method: the rule the
    equivalences of a campaign, and of the control against itself, are corrected by. What a campaign calls better or
    worse, and whether the control separates from itself, is :func:`campaign_verdicts`.

    Each comparison is ``(control per-case values, contrast per-case values, higher_is_better)``. It is
    tested paired over the cases both sides ran when they share at least two, else unpaired over each
    side's values, its p :func:`engine_separation`'s — on the range 0 to 1 the bounded test's whatever the spread, its
    stakes tuned to the level each interval is read at (``alpha`` over the family's size);
    on any other reading the t-test's where the values have spread, the bounded test's on the reading's declared range
    (``value_ranges``) where they have none, None where no test can decide or the reading declares no range — as the
    bundle's is. A paired comparison with
    a declared margin (``margins``, aligned with ``comparisons``) also runs the paired TOST against it, on the reading's
    declared range where ``value_ranges`` gives one (:func:`~threetears.evals.analysis.stats.paired_equivalence`). Every
    separation p and TOST p is Holm-adjusted together, the multiplier capped at the separation count
    (:func:`~threetears.evals.analysis.stats.holm_adjust`); a comparison separates when its adjusted p is
    below α, its delta is nonzero and its interval, where one exists, excludes zero
    (:func:`~threetears.evals.analysis.stats.interval_permits_separation`), in the direction its sign and
    ``higher_is_better`` give, and is
    otherwise equivalent when its adjusted TOST p is below α. Its interval is at ``1 − α/m`` over the ``m``
    separations (:func:`~threetears.evals.analysis.stats.difference_interval`). ``alpha`` is the level the family is
    read at: α, or α/L where the aspect's design plans ``L`` looks.

    This is composed here so a simulation can run it thousands of times without assembling a bundle each
    time.

    :return: One verdict per comparison, in order.
    :rtype: list[FamilyVerdict]
    """
    tested: list[
        tuple[float | None, float | None, float | None, list[float], list[float], bool, tuple[float, float] | None]
    ] = []
    # Each comparison's separation test, run once (it does not depend on the level), and what engine_separation makes
    # of it at α; the family's level reads it again only where the bet's stakes depend on the level.
    separation_tests: list[SeparationTest] = []
    separations: list[SeparationTest] = []
    for index, (control, contrast, _) in enumerate(comparisons):
        shared = sorted(set(control) & set(contrast))
        paired = len(shared) >= 2
        a = [control[case] for case in shared] if paired else list(control.values())
        b = [contrast[case] for case in shared] if paired else list(contrast.values())
        delta = sum(b) / len(b) - sum(a) / len(a) if a and b else None
        value_range = value_ranges[index] if value_ranges is not None else None
        separation_tests.append(separation_test(a, b, paired=paired, value_range=value_range))
        separations.append(
            _engine_separation_of(
                separation_tests[-1], a, b, paired=paired, value_range=value_range, alpha=SIGNIFICANCE_ALPHA
            )
        )
        p_raw = separations[-1].p
        margin = margins[index] if margins is not None else None
        equivalence_p = None
        if paired and margin and p_raw is not None:
            diffs = [exact_decimal(y) - exact_decimal(x) for x, y in zip(a, b)]
            equivalence_p = paired_equivalence(diffs, margin, value_range=value_range)[1]
        tested.append((p_raw, equivalence_p, delta, a, b, paired, value_range))
    m = sum(1 for p_raw, *_ in tested if p_raw is not None)
    # A reading on 0 to 1 is read again with its bet's stakes tuned to the level each interval is read at, α/m.
    tested = [
        (
            _engine_separation_of(tested_once, a, b, paired=paired, value_range=value_range, alpha=alpha / m).p
            if p_raw is not None
            else None,
            equivalence_p,
            delta,
            a,
            b,
            paired,
            value_range,
        )
        for (p_raw, equivalence_p, delta, a, b, paired, value_range), tested_once in zip(
            tested, separation_tests, strict=True
        )
    ]
    raw = [p for p_raw, equivalence_p, *_ in tested for p in (p_raw, equivalence_p) if p is not None]
    adjusted = iter(holm_adjust(raw, max_true=m) if raw else [])
    verdicts = []
    for (p_raw, equivalence_p, delta, a, b, paired, value_range), (_, _, higher_is_better), separation in zip(
        tested, comparisons, separations, strict=True
    ):
        if p_raw is None:
            # No spread on a reading with no range is not separated (no test of the mean ran); else untested.
            verdicts.append(FamilyVerdict(None, None, "not_separated" if separation.refusal else "untested"))
            continue
        p_adjusted = next(adjusted)
        equivalence_adjusted = next(adjusted) if equivalence_p is not None else None
        level = 1.0 - alpha / m
        if separation.basis in ("bounded", "identical") and value_range is not None:
            # No spread, decided exactly: the bounded test's own interval stands beside its p.
            interval = bounded_difference_interval(a, b, paired=paired, value_range=value_range, confidence=level)
        else:
            interval = difference_interval(a, b, paired=paired, confidence=level)
        verdict = "not_separated"
        if p_adjusted < alpha and delta and interval_permits_separation(interval):
            verdict = "improved" if (delta > 0) == higher_is_better else "regressed"
        elif equivalence_adjusted is not None and equivalence_adjusted < alpha:
            verdict = "equivalent"
        verdicts.append(FamilyVerdict(p_raw, p_adjusted, verdict, interval, equivalence_adjusted))
    return verdicts


def sign_flip_p(a: Sequence[float], b: Sequence[float]) -> float:
    """How often swapping two sides' values case by case, each way by a fair coin, moves their total at least as far as it
    moved: the paired sign-flip's two-sided p, restated by adding the cases up one at a time in exact arithmetic."""
    gaps = [exact_decimal(y) - exact_decimal(x) for x, y in zip(a, b, strict=True)]
    totals: dict[Fraction, int] = {Fraction(0): 1}
    for gap in gaps:
        reached: dict[Fraction, int] = {}
        for total, ways in totals.items():
            for moved in (total + gap, total - gap):
                reached[moved] = reached.get(moved, 0) + ways
        totals = reached
    observed = abs(sum(gaps, Fraction(0)))
    as_far = sum(ways for total, ways in totals.items() if abs(total) >= observed)
    return float(Fraction(as_far, 2 ** len(gaps)))


def campaign_verdicts(
    comparisons: Sequence[tuple[dict[str, float], dict[str, float], bool]],
    *,
    margins: Sequence[float | None] | None = None,
    value_ranges: Sequence[tuple[float, float] | None] | None = None,
    yes_no: Sequence[bool] | None = None,
    share: float = 1.0,
) -> list[FamilyVerdict]:
    """Decide every row of one read of a campaign by the rule the bundle's families state, restated.

    Each row's luck is the paired sign-flip's (:func:`sign_flip_p`) where ``yes_no`` says its values are shares of trials
    passed and both sides ran its cases, and :func:`engine_separation`'s elsewhere, its bounded stakes tuned to the row's
    even part of what the read may spend. The luck over ``share`` is corrected by Holm over the rows, a bounded row's by
    no less than its even part; a row at 5% or less
    is called, its interval (the t test's at the level of the rows still standing, the bounded one's at its even part)
    clear of zero. An equivalence keeps :func:`family_verdicts`'s test and correction, and is read where no call is made.

    :param comparisons: As :func:`family_verdicts` takes them.
    :param margins: As :func:`family_verdicts` takes them.
    :param value_ranges: As :func:`family_verdicts` takes them.
    :param yes_no: Whether each row is a yes/no reading, aligned; None where none is.
    :param share: The part of the 5% this read may spend: 1/L under a plan of L looks and 0 past them, 1/2 on a first
        look with none planned.
    :return: One verdict per row, in order; a row the sign-flip read states no interval here. ``test_aa_check.py`` pins
        a bundle's checks of the control against itself to it.
    """
    ranges = list(value_ranges) if value_ranges is not None else [None] * len(comparisons)
    rates = list(yes_no) if yes_no is not None else [False] * len(comparisons)
    sides: list[tuple[list[float], list[float], bool]] = []
    for control, contrast, _ in comparisons:
        shared = sorted(set(control) & set(contrast))
        paired = len(shared) >= 2
        sides.append(
            ([control[case] for case in shared], [contrast[case] for case in shared], True)
            if paired
            else (list(control.values()), list(contrast.values()), False)
        )

    def tested(index: int, alpha: float) -> SeparationTest:
        a, b, paired = sides[index]
        return engine_separation(a, b, paired=paired, value_range=ranges[index], alpha=alpha)

    first = [tested(index, SIGNIFICANCE_ALPHA) for index in range(len(comparisons))]
    size = sum(1 for one in first if one.p is not None)
    even = SIGNIFICANCE_ALPHA * (share or 1.0) / max(1, size)
    lucks: list[float | None] = []
    for index, one in enumerate(first):
        a, b, paired = sides[index]
        lucks.append(None if one.p is None else sign_flip_p(a, b) if rates[index] and paired else tested(index, even).p)
    figures = iter(holm_adjust([min(1.0, luck / share) if share else 1.0 for luck in lucks if luck is not None]))
    adjusted = [None if luck is None else next(figures) for luck in lucks]
    standing = sum(1 for figure in adjusted if figure is not None and figure > SIGNIFICANCE_ALPHA)
    step = SIGNIFICANCE_ALPHA * share / max(1, standing)
    for index, (luck, figure) in enumerate(zip(lucks, adjusted, strict=True)):
        if share and luck is not None and figure is not None and first[index].basis == "bounded":
            if not (rates[index] and sides[index][2]):
                adjusted[index] = max(figure, min(1.0, luck / share * size))
    beside = family_verdicts(comparisons, margins=margins, value_ranges=value_ranges) if margins is not None else None

    verdicts = []
    for index, (luck, figure) in enumerate(zip(lucks, adjusted, strict=True)):
        (a, b, paired), value_range, basis = sides[index], ranges[index], first[index].basis
        equivalence = None if beside is None else beside[index].equivalence_p_adjusted
        if luck is None or figure is None:
            verdicts.append(FamilyVerdict(None, None, "not_separated" if first[index].refusal else "untested"))
            continue
        interval = None
        if share and not (rates[index] and paired):
            level = 1.0 - (even if basis == "bounded" else step)
            interval = (
                bounded_difference_interval(a, b, paired=paired, value_range=value_range, confidence=level)
                if basis in ("bounded", "identical") and value_range is not None
                else difference_interval(a, b, paired=paired, confidence=level)
            )
        delta = sum(b) / len(b) - sum(a) / len(a)
        verdict = "not_separated"
        if figure <= SIGNIFICANCE_ALPHA and delta and interval_permits_separation(interval):
            verdict = "improved" if (delta > 0) == comparisons[index][2] else "regressed"
        elif equivalence is not None and equivalence < SIGNIFICANCE_ALPHA:
            verdict = "equivalent"
        verdicts.append(FamilyVerdict(luck, figure, verdict, interval, equivalence))
    return verdicts
