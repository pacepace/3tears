"""Unit tests for :mod:`threetears.evals.analysis.stats`.

The two-sided Student-t p-value is a dependency-free reimplementation (the
project carries no scipy), so the accuracy tests pin it against known reference
values computed with scipy: ``2 * scipy.stats.t.sf(abs(t), df)``.
"""

from __future__ import annotations

import math
import random
from fractions import Fraction
from typing import Any

import pytest
from threetears.evals.analysis.stats import (
    ChangeVerdict,
    EQUIVALENCE_NEEDS_RANGE,
    INTERVAL_LEVEL,
    PAIRED_TEST_NAME,
    SIGNIFICANCE_ALPHA,
    UNIFORM_MOVE_NEEDS_RANGE,
    UNPAIRED_TEST_NAME,
    bounded_mean_interval,
    bounded_separation_p,
    clustered_standard_error,
    composite_significance,
    difference_interval,
    exact_decimal,
    hedges_j,
    level_difference,
    paired_case_variance,
    paired_change,
    no_spread_p,
    pairing_correlation,
    prediction_powered_mean,
    separation_p,
    SeparationTest,
    separation_test,
    standard_error_of_mean,
    t_critical_two_sided,
    variance_components,
)

from packages.evals.tests.frozen_stats_reference import (
    FrozenTStatistic,
    frozen_clustered_standard_error,
    frozen_no_spread_p,
    frozen_paired_case_variance,
    frozen_pairing_correlation,
    frozen_prediction_powered_mean,
    frozen_standard_error_of_mean,
    frozen_t_statistic,
    frozen_variance_components,
)


class TestStandardErrorOfMean:
    """The dispersion every pivot cell reports, including its None-vs-0.0 contract."""

    @pytest.mark.parametrize("values", [[], [0.7]])
    def test_fewer_than_two_observations_is_none_not_zero(self, values: list[float]) -> None:
        """Unknown precision must not render as zero spread.

        Zero would rank the least certain cell in a pivot as the most certain
        one, which is the absence/zero conflation the reporting tier exists to
        prevent.
        """
        assert standard_error_of_mean(values) is None

    def test_constant_sample_of_two_or_more_is_zero_not_none(self) -> None:
        """A genuinely constant sample measured zero spread — that is a result, not an absence."""
        result = standard_error_of_mean([0.5, 0.5, 0.5])
        assert result == 0.0
        assert result is not None

    def test_matches_hand_computed_sd_over_sqrt_n(self) -> None:
        """sd(ddof=1)/sqrt(n) for [1, 2, 3, 4]: sd = sqrt(5/3), n = 4."""
        expected = math.sqrt(5.0 / 3.0) / math.sqrt(4)
        assert standard_error_of_mean([1.0, 2.0, 3.0, 4.0]) == pytest.approx(expected)

    def test_uses_ddof_one_not_population_sd(self) -> None:
        """The population form would divide by n; ddof=1 divides by n-1 and is larger."""
        values = [1.0, 2.0, 3.0, 4.0]
        population_sem = math.sqrt(sum((v - 2.5) ** 2 for v in values) / len(values)) / math.sqrt(len(values))
        sem = standard_error_of_mean(values)
        assert sem is not None and sem > population_sem


class TestStudentTPValue:
    """The incomplete-beta t-distribution p-value matches scipy reference values.

    Read through the module's public surface: :func:`t_critical_two_sided` is the p-value's
    inverse, found by bisection over the same function, so it lands on the reference ``t`` exactly
    when the p-value at that ``t`` is the reference p. The p-value's sign and zero behaviour are read
    off :func:`composite_significance`, the one public caller that reports it.
    """

    @pytest.mark.parametrize(
        ("t", "df", "expected"),
        [
            (2.5, 4.0, 0.0667665448),
            (1.1, 3.0, 0.3516831949),
            (5.0, 8.0, 0.0010528258),
            (0.3, 10.0, 0.7703206076),
            (3.2, 6.7, 0.0159869094),
        ],
    )
    def test_matches_scipy_reference(self, t: float, df: float, expected: float) -> None:
        assert t_critical_two_sided(1 - expected, df) == pytest.approx(t, rel=1e-6)

    def test_zero_t_gives_p_one(self) -> None:
        """No difference (t=0) → p=1: never significant."""
        _d, sig, p = composite_significance([0.0] * 4, [1.0, -1.0, 0.5, -0.5], paired=True)
        assert p == pytest.approx(1.0)
        assert sig is False

    def test_symmetric_in_sign_of_t(self) -> None:
        a, b = [0.2, 0.4, 0.6, 0.5, 0.3], [0.5, 0.45, 0.95, 0.52, 0.58]
        _d, _sig, forward = composite_significance(a, b, paired=True)
        _d, _sig, backward = composite_significance(b, a, paired=True)
        assert forward is not None
        assert forward == pytest.approx(backward)

    def test_nonpositive_df_is_refused(self) -> None:
        """No t-distribution exists on zero degrees of freedom, so no tail is quoted on one."""
        with pytest.raises(ValueError, match="df must be positive"):
            t_critical_two_sided(0.95, 0.0)


class TestCompositeSignificance:
    """Effect size + significance flag over two composite-score samples."""

    def test_paired_clear_improvement_is_significant(self) -> None:
        d, sig, _p = composite_significance([0.2, 0.4, 0.6, 0.5, 0.3], [0.5, 0.75, 0.95, 0.82, 0.58], paired=True)
        assert sig is True
        assert d is not None and d > 0  # B beats A → positive effect

    def test_paired_noise_is_not_significant(self) -> None:
        d, sig, _p = composite_significance([0.50, 0.60, 0.40, 0.55], [0.52, 0.58, 0.45, 0.50], paired=True)
        assert sig is False
        assert d is not None

    def test_unpaired_welch_clear_separation_is_significant(self) -> None:
        d, sig, _p = composite_significance(
            [0.20, 0.30, 0.25, 0.35, 0.28], [0.70, 0.80, 0.75, 0.72, 0.90], paired=False
        )
        assert sig is True
        assert d is not None and d > 0

    def test_unpaired_overlap_is_not_significant(self) -> None:
        _d, sig, _p = composite_significance([0.40, 0.60, 0.50, 0.55], [0.45, 0.65, 0.52, 0.60], paired=False)
        assert sig is False

    def test_identical_samples_are_zero_effect_not_significant(self) -> None:
        """Deterministically identical runs → d=0, definitively not significant, and no t to quote."""
        assert composite_significance([0.5, 0.5, 0.5], [0.5, 0.5, 0.5], paired=True) == (0.0, False, None)

    def test_constant_nonzero_gap_is_undefined(self) -> None:
        """A perfectly constant gap has no finite effect size (sd=0) → nothing measured."""
        assert composite_significance([0.5, 0.5], [0.7, 0.7], paired=True) == (None, None, None)

    def test_too_few_observations_returns_none(self) -> None:
        assert composite_significance([0.5], [0.6], paired=True) == (None, None, None)
        assert composite_significance([0.5], [0.6, 0.7], paired=False) == (None, None, None)

    def test_paired_length_mismatch_returns_none(self) -> None:
        assert composite_significance([0.5, 0.6], [0.6], paired=True) == (None, None, None)

    def test_empty_samples_return_none(self) -> None:
        assert composite_significance([], [], paired=True) == (None, None, None)
        assert composite_significance([], [], paired=False) == (None, None, None)

    def test_reports_the_p_value_it_tested_against(self) -> None:
        """The p travels with the verdict, and it is the number the verdict came from.

        Recomputed here from the samples rather than pinned as a literal: the
        contract is that the flag and the p are the SAME test, so the assertion
        that matters is ``sig is (p < alpha)`` beside a p that matches the
        t-statistic those samples produce.
        """
        a = [0.2, 0.4, 0.6, 0.5, 0.3]
        b = [0.5, 0.75, 0.95, 0.82, 0.58]
        d, sig, p = composite_significance(a, b, paired=True)

        diffs = [y - x for x, y in zip(a, b)]
        n = len(diffs)
        mean_diff = sum(diffs) / n
        sd = math.sqrt(sum((v - mean_diff) ** 2 for v in diffs) / (n - 1))
        t_stat = mean_diff / (sd / math.sqrt(n))

        # The p is the two-sided tail of the paired t-statistic on n - 1 degrees of freedom: the
        # critical value at that p's confidence is the statistic itself.
        assert p is not None
        assert t_critical_two_sided(1 - p, n - 1) == pytest.approx(t_stat, rel=1e-6)
        assert sig is (p < SIGNIFICANCE_ALPHA)
        # Hedges' g_z: d_z times J(n - 1), the exact small-sample factor.
        j = math.exp(math.lgamma((n - 1) / 2) - math.lgamma((n - 2) / 2)) / math.sqrt((n - 1) / 2)
        assert d == pytest.approx(j * mean_diff / sd)

    def test_the_unpaired_path_reports_its_p_too(self) -> None:
        """Welch's arm must not be the one that quietly drops the statistic."""
        _d, sig, p = composite_significance(
            [0.20, 0.30, 0.25, 0.35, 0.28], [0.70, 0.80, 0.75, 0.72, 0.90], paired=False
        )
        assert p is not None
        assert sig is (p < SIGNIFICANCE_ALPHA)

    def test_a_negative_verdict_carries_the_p_that_produced_it(self) -> None:
        """A negative verdict is only checkable when the p behind it is shown."""
        _d, sig, p = composite_significance([0.50, 0.60, 0.40, 0.55], [0.52, 0.58, 0.45, 0.50], paired=True)
        assert sig is False
        assert p is not None and p >= SIGNIFICANCE_ALPHA

    @pytest.mark.parametrize(
        ("sample_a", "sample_b", "paired"),
        [
            ([0.5], [0.6], True),  # fewer than two pairs
            ([0.5], [0.6, 0.7], False),  # fewer than two on one side
            ([0.5, 0.6], [0.6], True),  # length mismatch
            ([], [], True),
            ([], [], False),
            ([0.5, 0.5], [0.7, 0.7], True),  # deterministic gap: zero difference variance
            ([0.5, 0.5, 0.5], [0.5, 0.5, 0.5], True),  # identical: no t-statistic exists
            ([0.4, 0.4], [0.4, 0.4], False),  # unpaired, zero pooled variance
        ],
    )
    def test_returns_no_p_when_the_test_is_undefined(
        self, sample_a: list[float], sample_b: list[float], paired: bool
    ) -> None:
        """Absence is None, never 1.0.

        1.0 is a real result — it is what t=0 produces when two samples coincide
        — so using it for "no test ran" would make an untested comparison read
        as one that was tested and found identical.
        """
        assert composite_significance(sample_a, sample_b, paired=paired).p_value is None

    def test_effect_sign_follows_direction(self) -> None:
        """B worse than A → negative Hedges' g."""
        d, _sig, _p = composite_significance([0.70, 0.80, 0.75, 0.90], [0.20, 0.30, 0.25, 0.28], paired=False)
        assert d is not None and d < 0


#: Hedges' J(df), exact to 25 figures, at small, switch-point, medium and large df. Computed once, without mpmath (the
#: project carries none), from the exact recurrence in decimal at 60 digits: J(df) = R(df)/sqrt(df/2), where
#: R(df + 2) = R(df) * df/(df - 1), R(2) = 1/sqrt(pi) and R(3) = sqrt(pi)/2, so each step multiplies by an exact
#: rational and the carried error stays near 1e-55. J(2) = 1/sqrt(pi) and J(4) = sqrt(2/pi) check it by hand.
_HEDGES_J_EXACT = (
    (2, "0.5641895835477562869480795"),
    (3, "0.7236012545582676593630146"),
    (4, "0.7978845608028653558798921"),
    (9, "0.9138748917925522665057478"),
    (24, "0.9683652334477146102385769"),
    (55, "0.9862909029635033379828064"),
    (99, "0.9924018511144228601736083"),
    (100, "0.9924780549814448666007874"),
    (101, "0.9925527454874618793529854"),
    (128, "0.9941272401409856139277397"),
    (1000, "0.9992497811797163675181016"),
    (10000, "0.9999249978124296903814489"),
    (1000000, "0.9999992499997812499296875"),
)


class TestHedgesJ:
    """The small-sample factor is accurate to a few ULP at every df, either side of where its two forms meet."""

    @pytest.mark.parametrize(("df", "exact"), _HEDGES_J_EXACT)
    def test_it_is_within_a_few_ulp_of_the_exact_value(self, df: int, exact: str) -> None:
        j = hedges_j(df)
        assert j is not None
        assert abs(Fraction(j) - Fraction(exact)) <= 3 * Fraction(math.ulp(float(exact))), (j, exact)

    def test_below_two_degrees_of_freedom_there_is_no_factor(self) -> None:
        assert hedges_j(1) is None
        assert hedges_j(0) is None


class TestPairedChange:
    """The regression classifier: significance AND magnitude, with direction and disclosure."""

    def test_significant_decline_over_threshold_is_a_regression(self) -> None:
        verdict = paired_change(
            [0.80, 0.82, 0.78, 0.81, 0.79],
            [0.60, 0.61, 0.59, 0.62, 0.58],
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=True,
        )
        assert verdict.label == "regressed"
        assert verdict.significant is True
        assert verdict.exceeds_threshold is True
        assert verdict.delta is not None and verdict.delta < 0

    def test_significant_gain_over_threshold_is_an_improvement(self) -> None:
        verdict = paired_change(
            [0.40, 0.42, 0.38, 0.41, 0.39],
            [0.80, 0.81, 0.79, 0.82, 0.78],
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=True,
        )
        assert verdict.label == "improved"

    def test_lower_is_better_makes_an_increase_the_regression(self) -> None:
        """Cost/latency invert: a significant rise is the decline, not the drop.

        The rise is not one constant amount: a constant +0.2 over five pairs has the exact sign-flip p of
        1/16 and is untested, which the float residue in ``0.30 - 0.10`` once hid behind a t-test.
        """
        verdict = paired_change(
            [0.10, 0.11, 0.09, 0.10, 0.10],
            [0.30, 0.32, 0.29, 0.31, 0.30],
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=False,
        )
        assert verdict.label == "regressed"

    def test_a_significant_but_tiny_change_is_below_threshold_not_flagged(self) -> None:
        """The joint gate: significance alone must not flag when the move is below threshold.

        Nor is it "no change": the move is separated from zero, so it reads ``below_threshold`` (#592).
        """
        verdict = paired_change(
            [0.800] * 6,
            [0.809, 0.811, 0.809, 0.811, 0.809, 0.811],
            min_absolute_change=0.05,
            min_relative_change=0.10,
            higher_is_better=True,
        )
        assert verdict.significant is True
        assert verdict.exceeds_threshold is False
        assert verdict.label == "below_threshold"

    def test_relative_threshold_can_flag_when_absolute_would_not(self) -> None:
        """A small absolute move on a small baseline is a large relative one."""
        verdict = paired_change(
            [0.020] * 6,
            [0.039, 0.041, 0.039, 0.041, 0.039, 0.041],
            min_absolute_change=1.0,  # absolute gate never clears
            min_relative_change=0.50,  # but +100% relative does
            higher_is_better=True,
        )
        assert verdict.exceeds_threshold is True
        assert verdict.label == "improved"

    def test_both_thresholds_off_lets_significance_alone_flag(self) -> None:
        """0.0/0.0 imposes no magnitude floor — a significant move is flagged on its own."""
        verdict = paired_change(
            [0.80] * 6,
            [0.789, 0.791, 0.789, 0.791, 0.789, 0.791],
            min_absolute_change=0.0,
            min_relative_change=0.0,
            higher_is_better=True,
        )
        assert verdict.exceeds_threshold is True
        assert verdict.label == "regressed"

    def test_an_off_relative_gate_does_not_nullify_an_active_absolute_one(self) -> None:
        """A 0.0 relative gate is OFF, not a gate that passes everything.

        The tell of the bug this pins: with OR-combined gates, ``|relative| >= 0``
        is always true, so an unset relative threshold would silently pass every
        change and defeat the absolute floor the caller did set.
        """
        verdict = paired_change(
            [0.800] * 6,
            [0.8009, 0.8011, 0.8009, 0.8011, 0.8009, 0.8011],
            min_absolute_change=0.05,  # the real floor: +0.001 does not clear it
            min_relative_change=0.0,  # OFF, must not rescue the change
            higher_is_better=True,
        )
        assert verdict.significant is True
        assert verdict.exceeds_threshold is False
        assert verdict.label == "below_threshold"

    def test_a_uniform_decline_on_a_declared_range_is_read_by_the_bounded_test(self) -> None:
        """Every case dropping by the same amount leaves no t, and the bounded test on the range decides (#597).

        The exact sign-flip p (``2 ** (1 - n)``) this once carried tests symmetry, not the mean. The bounded test
        holds α for every distribution on the range, and its p is the one carried, so the label can be checked.
        """
        verdict = paired_change(
            [1.0] * 6,
            [0.0] * 6,
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=True,
            value_range=(0.0, 1.0),
        )
        expected = bounded_separation_p([1.0] * 6, [0.0] * 6, paired=True, value_range=(0.0, 1.0))
        assert expected is not None and expected < SIGNIFICANCE_ALPHA
        assert verdict.p_value == expected
        assert verdict.significant is True
        assert verdict.label == "regressed"
        assert verdict.hedges_g is None, "no spread, so no finite effect size"
        assert verdict.not_separated_reason is None

    @pytest.mark.parametrize("n_pairs", [2, 3, 6, 40])
    def test_a_uniform_move_on_a_measure_with_no_range_is_not_separated_and_says_why(self, n_pairs: int) -> None:
        """With no range no test of the mean can call a uniform move, at any n: not separated, naming the remedy.

        Never ``regressed`` (the sign-flip reading called six pairs that), and never ``untested`` either: the rule
        refused the claim, and the reason says what to declare for a test to run.
        """
        verdict = paired_change(
            [1.0] * n_pairs,
            [0.0] * n_pairs,
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=True,
        )
        assert verdict.n_pairs == n_pairs
        assert (verdict.label, verdict.significant, verdict.p_value) == ("not_separated", False, None)
        assert verdict.not_separated_reason == UNIFORM_MOVE_NEEDS_RANGE
        assert verdict.hedges_g is None

    def test_a_uniform_move_over_two_pairs_on_a_range_states_its_p_and_is_not_separated(self) -> None:
        """The bounded test runs at every n; over two pairs its p cannot reach α, and it is stated."""
        verdict = paired_change(
            [1.0, 1.0],
            [0.0, 0.0],
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=True,
            value_range=(0.0, 1.0),
        )
        assert verdict.label == "not_separated"
        assert verdict.p_value is not None and verdict.p_value > SIGNIFICANCE_ALPHA

    def test_the_counterexample_null_cannot_read_twenty_uniform_cases_below_their_chance(self) -> None:
        """A judge whose mean did not move (+1 four times in five, −4 the fifth) gives twenty cases at +1 one time
        in 87. A valid p for that outcome is at least that; the sign-flip p said one in 524,288 (#597)."""
        baseline = [float(1 + i % 4) for i in range(20)]
        current = [x + 1.0 for x in baseline]
        verdict = paired_change(
            baseline,
            current,
            min_absolute_change=0.0,
            min_relative_change=0.0,
            higher_is_better=True,
            value_range=(1.0, 5.0),
        )
        assert verdict.p_value is not None and verdict.p_value >= 0.8**20 > 2.0**-19

    def test_a_deterministic_no_change_is_not_separated_not_untested(self) -> None:
        """Two identical paired samples (>= 2 pairs) are measured, and read 'not_separated' without a margin.

        Zero difference-variance makes the paired t-test undefined, but a perfect
        no-change is a definite result, not too-few-data: ``composite_significance``
        reports it as ``(0.0, not-significant)``. 'untested' is reserved for
        what no test can decide. Three identical pairs with no declared margin still
        claim no stability: only an equivalence test against a margin may (#592).
        """
        verdict = paired_change(
            [0.5, 0.5, 0.5],
            [0.5, 0.5, 0.5],
            min_absolute_change=0.05,
            min_relative_change=0.10,
            higher_is_better=True,
        )
        assert verdict.label == "not_separated"
        assert verdict.significant is False
        assert verdict.delta == 0.0
        assert verdict.n_pairs == 3

    def test_fewer_than_two_pairs_is_untested_never_a_measured_reading(self) -> None:
        """One pair cannot be tested; it must not masquerade as a measured 'no change'."""
        verdict = paired_change([0.8], [0.4], min_absolute_change=0.0, min_relative_change=0.0, higher_is_better=True)
        assert verdict.label == "untested"
        assert verdict.significant is None
        assert verdict.n_pairs == 1

    def test_no_pairs_is_untested_with_null_delta(self) -> None:
        verdict = paired_change([], [], min_absolute_change=0.0, min_relative_change=0.0, higher_is_better=True)
        assert verdict.label == "untested"
        assert verdict.delta is None
        assert verdict.n_pairs == 0

    def test_a_verdict_carries_the_p_it_was_thresholded_against(self) -> None:
        """A label a reader cannot check against its own number is an assertion, not a report."""
        verdict = paired_change(
            [0.80, 0.82, 0.78, 0.81, 0.79],
            [0.60, 0.61, 0.59, 0.62, 0.58],
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=True,
        )
        assert verdict.p_value is not None
        assert verdict.significant is (verdict.p_value < SIGNIFICANCE_ALPHA)

    @pytest.mark.parametrize(
        ("baseline", "current", "expected_label"),
        [
            ([0.8], [0.4], "untested"),  # one pair: the test is undefined
            ([], [], "untested"),  # no pairs at all
            # Every case moved by the same amount on a measure with no range: no test of the mean
            # ran, so the move is not separated and no p is stated (#597).
            ([1.0] * 4, [0.0] * 4, "not_separated"),
        ],
    )
    def test_a_label_no_t_test_produced_reports_no_p(
        self, baseline: list[float], current: list[float], expected_label: str
    ) -> None:
        """The absence is the disclosure: it says the label did not come from a test."""
        verdict = paired_change(
            baseline, current, min_absolute_change=0.05, min_relative_change=0.0, higher_is_better=True
        )
        assert verdict.label == expected_label
        assert verdict.p_value is None

    def test_a_constant_shift_written_in_decimals_is_read_exactly_not_as_a_float_residue(self) -> None:
        """``i/10`` against ``i/10 + 0.5``: every case moved by exactly 0.5, though the floats differ by a hair.

        Over floats the differences carry a residue a t-test reads as a tiny, perfectly consistent spread,
        with a p near 1e-113; read exactly, there is no spread, and on the declared range the bounded test
        reads it — the same p :func:`separation_p` states for the same values.
        """
        baseline = [i / 10 for i in range(8)]
        current = [i / 10 + 0.5 for i in range(8)]
        verdict = paired_change(
            baseline,
            current,
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=True,
            value_range=(0.0, 1.5),
        )

        assert verdict.p_value == separation_p(baseline, current, paired=True, value_range=(0.0, 1.5))
        assert verdict.p_value is not None and verdict.p_value > 1e-6, "never the residue's p"
        assert verdict.hedges_g is None, "no spread, so no finite effect size"
        assert verdict.delta == 0.5

    def test_the_same_shift_with_no_range_is_not_separated_not_a_residue_p(self) -> None:
        baseline = [i / 10 for i in range(4)]
        current = [i / 10 + 0.5 for i in range(4)]
        verdict = paired_change(
            baseline, current, min_absolute_change=0.05, min_relative_change=0.0, higher_is_better=True
        )

        assert (verdict.label, verdict.p_value, verdict.significant) == ("not_separated", None, False)
        assert verdict.not_separated_reason == UNIFORM_MOVE_NEEDS_RANGE

    def test_a_shift_whose_floats_round_differently_is_still_one_amount(self) -> None:
        """Twelve cases at ``0.01 + 0.0001i`` moved to ``0.05 + 0.0001i``: every case moved by 0.04.

        The sums round, so the shortest decimals of the floats differ (``0.050100000000000006``), and their exact
        differences come out 6e-18 apart. That is rounding of the operands, not a spread: read as one, the t-test
        called it separated at p = 8e-177.
        """
        baseline = [0.01 + 0.0001 * i for i in range(12)]
        current = [0.05 + 0.0001 * i for i in range(12)]
        verdict = paired_change(
            baseline, current, min_absolute_change=0.0, min_relative_change=0.0, higher_is_better=False
        )

        assert (verdict.label, verdict.p_value, verdict.significant) == ("not_separated", None, False)
        assert verdict.not_separated_reason == UNIFORM_MOVE_NEEDS_RANGE

    def test_a_small_spread_well_past_rounding_is_tested_as_a_spread(self) -> None:
        """The same shift with one case moved a millionth more: a real spread, however small, reads by the t-test."""
        baseline = [0.01 + 0.0001 * i for i in range(12)]
        current = [0.05 + 0.0001 * i for i in range(12)]
        current[5] += 1e-6
        verdict = paired_change(
            baseline, current, min_absolute_change=0.0, min_relative_change=0.0, higher_is_better=False
        )

        assert verdict.not_separated_reason is None
        assert verdict.p_value is not None

    def test_a_spread_of_sixteen_units_in_the_last_place_is_a_spread(self) -> None:
        """The tolerance is a few units of rounding, never more: one case moved sixteen units past the rest reads as a
        spread, so a looser tolerance would fail here."""
        baseline = [0.01 + 0.0001 * i for i in range(12)]
        current = [x + 0.04 for x in baseline]
        current[5] += 16 * math.ulp(max(current))

        assert separation_test(baseline, current, paired=True).refusal is None

    def test_a_uniform_move_of_per_case_means_over_repeats_is_one_amount(self) -> None:
        """Per-case means over several repeats, each repeat moved by one amount and each mean taken with a correctly
        rounded sum, as the history takes them: seeded draws of 12 cases at 3 to 12 repeats all read the move as one
        amount, so a tolerance tighter than their rounding would fail here."""
        rng = random.Random(7)
        for _ in range(200):
            repeats = rng.choice((3, 5, 8, 12))
            shift = rng.choice((0.04, 0.1, 0.003, 1.7))
            before = [[rng.uniform(0.001, 2.0) for _ in range(repeats)] for _ in range(12)]
            after = [[value + shift for value in case] for case in before]
            test = separation_test(
                [math.fsum(case) / repeats for case in before],
                [math.fsum(case) / repeats for case in after],
                paired=True,
            )
            assert test.refusal == UNIFORM_MOVE_NEEDS_RANGE, (repeats, shift)

    def test_values_equal_but_for_rounding_read_identical(self) -> None:
        """``0.1 + 0.2`` against ``0.3`` on every case: no move at all, so p is 1, not a uniform move."""
        assert separation_test([0.1 + 0.2] * 4, [0.3] * 4, paired=True) == SeparationTest(1.0, "identical")

    def test_misaligned_samples_are_a_pairing_bug_not_missing_data(self) -> None:
        with pytest.raises(ValueError, match="aligned"):
            paired_change([0.8, 0.7], [0.6], min_absolute_change=0.0, min_relative_change=0.0, higher_is_better=True)

    def test_carries_the_numbers_a_surface_discloses(self) -> None:
        verdict = paired_change(
            [0.80, 0.80, 0.80, 0.80],
            [0.40, 0.40, 0.40, 0.40],
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=True,
        )
        assert verdict.delta == pytest.approx(-0.40)
        assert verdict.relative_delta == pytest.approx(-0.50)
        assert verdict.n_pairs == 4


#: Magnitudes the screen's agreement is drawn at: subnormal, tiny, everyday, huge, and one past the screen's limit.
_SCREEN_MAGNITUDES = (3e-323, 1e-310, 1e-300, 1e-6, 0.01, 1.0, 3.7, 1e9, 1e300, 2.0**1019)


def _float_samples(rng: random.Random) -> tuple[list[float], list[float], bool]:
    """Two float samples of a seeded shape: wide spread, a constant shift, a shift nudged a few units in the last place
    per case, per-case means of shifted repeats, or zeros of both signs; paired or not, at a seeded magnitude."""
    paired = rng.random() < 0.5
    n_a = rng.choice((2, 3, 5, 12, 40))
    n_b = n_a if paired else rng.choice((2, 4, 12))
    scale = rng.choice(_SCREEN_MAGNITUDES)
    shift = rng.choice((0.0, rng.uniform(-1.0, 1.0) * scale))
    kind = rng.choice(("spread", "shift", "nudged", "means", "zeros"))
    if kind == "spread":
        return (
            [rng.gauss(0.0, 1.0) * scale for _ in range(n_a)],
            [rng.gauss(0.0, 1.0) * scale for _ in range(n_b)],
            paired,
        )
    if kind == "zeros":
        return (
            [rng.choice((0.0, -0.0)) for _ in range(n_a)],
            [rng.choice((0.0, -0.0, shift)) for _ in range(n_b)],
            paired,
        )
    if kind == "means":
        repeats = rng.choice((3, 5, 8))
        before = [[rng.uniform(0.001, 2.0) * scale for _ in range(repeats)] for _ in range(n_a)]
        a = [math.fsum(case) / repeats for case in before]
        b = [math.fsum(value + shift for value in case) / repeats for case in before]
        return (a, b, True) if paired else (a[:1] * n_a, b[:1] * n_b, False)
    reach = 0 if kind == "shift" else 12
    if paired:
        a = [rng.uniform(-1.0, 1.0) * scale for _ in range(n_a)]
        b = [math.nextafter(x + shift, math.inf, steps=rng.randint(0, reach)) for x in a]
        return a, b, True
    level = rng.uniform(-1.0, 1.0) * scale
    a = [math.nextafter(level, math.inf, steps=rng.randint(0, reach)) for _ in range(n_a)]
    b = [math.nextafter(level + shift, -math.inf, steps=rng.randint(0, reach)) for _ in range(n_b)]
    return a, b, False


def _exact_samples(rng: random.Random) -> tuple[list[Fraction], list[Fraction], bool]:
    """Two exact samples: a float shape's shortest decimals, or its binary values each moved by a seeded number of
    quarter units in the last place, up to twelve units either way, so the exact spread straddles both the rounding
    tolerance and the screen's margin."""
    a, b, paired = _float_samples(rng)
    if rng.random() < 0.5:
        return [exact_decimal(x) for x in a], [exact_decimal(y) for y in b], paired
    unit = Fraction(math.ulp(max(map(abs, (*a, *b)))))

    def moved(values: list[float]) -> list[Fraction]:
        return [Fraction(value) + Fraction(rng.randint(-48, 48), 4) * unit for value in values]

    return moved(a), moved(b), paired


def _exact_spread_in_ulps(a: list[Fraction], b: list[Fraction], *, paired: bool) -> Fraction:
    """How wide the generated exact spread is, in units in the last place of the largest value: paired, the range of
    the differences; unpaired, the wider side's range."""
    unit = Fraction(math.ulp(max(abs(float(value)) for value in (*a, *b))))
    if paired:
        differences = [y - x for x, y in zip(a, b)]
        return (max(differences) - min(differences)) / unit
    return max(max(a) - min(a), max(b) - min(b)) / unit


#: A spread at least this many units in the last place wide is one the float screen must decide.
_WIDE_ULPS = 10**6
#: A spread at most this many units wide lies inside the rounding tolerance (four units): only the exact read decides it,
#: and it reads no spread.
_NEAR_ULPS = 3
#: The fewest seeded samples on each side of the screen each test must draw (the seeds give 939 and 1,165 of 4,000 exact
#: samples, 721 and 1,628 of 3,000 float ones): enough that both the screen and the exact read are read.
_WIDE_NO_SPREAD, _NEAR_NO_SPREAD = 800, 1000
_WIDE_SEPARATION, _NEAR_SEPARATION = 600, 1300


def _as_fractions(sample: list[Any]) -> list[Fraction]:
    """A sample as exact values, so :func:`separation_test` takes its exact route: a Fraction passes through, a float
    becomes its shortest decimal."""
    return [value if isinstance(value, Fraction) else Fraction(repr(float(value))) for value in sample]


class TestSpreadScreenAgreesWithTheExactRead:
    """The float screen in front of the exact spread read (#1668) changes no result: :func:`no_spread_p` reads what
    the read frozen before the screen reads, and :func:`separation_test` on floats reads what it reads on the same
    values given exactly, over seeded samples that straddle the rounding tolerance as well as samples with spread."""

    def test_no_spread_p_reads_what_the_frozen_exact_read_reads(self) -> None:
        rng = random.Random(1668)
        wide = near = 0
        for _ in range(4000):
            a, b, paired = _exact_samples(rng)
            read = no_spread_p(a, b, paired=paired)
            assert read == frozen_no_spread_p(a, b, paired=paired), (a, b, paired)
            width = _exact_spread_in_ulps(a, b, paired=paired)
            if width >= _WIDE_ULPS:
                wide += 1
                assert read is None, (a, b, paired)
            elif width <= _NEAR_ULPS:
                near += 1
                assert read is not None, (a, b, paired)
        assert wide >= _WIDE_NO_SPREAD, f"{wide} wide spreads: too few for the screen to be read"
        assert near >= _NEAR_NO_SPREAD, f"{near} spreads within rounding: too few for the exact read to be read"

    def test_separation_test_on_floats_reads_what_it_reads_on_the_same_values_exactly(self) -> None:
        """Every sample reads, none raises, values near 1e300 included: their squared deviations pass the float range,
        and the t-test reads them scaled."""
        rng = random.Random(16680)
        wide = near = 0
        for _ in range(3000):
            a, b, paired = _float_samples(rng)
            value_range = rng.choice((None, (min(*a, *b) - 1.0, max(*a, *b) + 1.0)))
            read = separation_test(a, b, paired=paired, value_range=value_range)
            exact_a, exact_b = _as_fractions(a), _as_fractions(b)
            assert read == separation_test(exact_a, exact_b, paired=paired, value_range=value_range), (a, b, paired)
            frozen = frozen_no_spread_p(exact_a, exact_b, paired=paired)
            assert (read.basis == "identical") is (frozen == 1.0), (a, b, paired)
            assert (read.basis in ("t", None) and read.refusal is None) is (frozen is None), (a, b, paired)
            width = _exact_spread_in_ulps(exact_a, exact_b, paired=paired)
            if width >= _WIDE_ULPS:
                wide += 1
                # The t route decides; its p is None only where the t statistic vanishes in floating point.
                assert read.basis in ("t", None) and read.refusal is None, (a, b, paired)
            elif width <= _NEAR_ULPS:
                near += 1
                assert read.basis != "t", (a, b, paired)
        assert wide >= _WIDE_SEPARATION, f"{wide} wide spreads: too few for the fast path to be read"
        assert near >= _NEAR_SEPARATION, f"{near} spreads within rounding: too few for the exact route to be read"

    @pytest.mark.parametrize(
        ("a", "b"),
        [
            ([-0.0, 0.5, 0.3], [0.0, 0.25, 0.9]),
            ([-0.0, -0.0, 0.0], [0.0, -0.0, -0.0]),
            ([1, 5, 3], [2, 4, 9]),
            ([Fraction(1, 3), 0.5, 0.3], [0.2, 0.4, 0.9]),
            ([0.1], [0.2]),
        ],
    )
    def test_values_the_screen_does_not_read_read_as_given_exactly(self, a: list[Any], b: list[Any]) -> None:
        """Signed zeros, ints, Fractions and too few values read as the same values given exactly read."""
        for paired in (True, False):
            assert separation_test(a, b, paired=paired) == separation_test(
                _as_fractions(a), _as_fractions(b), paired=paired
            ), paired

    @pytest.mark.parametrize(
        ("a", "b"),
        [([0.1, math.nan, 0.3], [0.2, 0.4, 0.9]), ([0.1, 0.5, 0.3], [0.2, math.inf, 0.9])],
    )
    def test_a_value_not_finite_raises_as_it_always_did(self, a: list[float], b: list[float]) -> None:
        for paired in (True, False):
            with pytest.raises(ValueError):
                separation_test(a, b, paired=paired)


#: A power of two, so scaling by it is exact and every quantity read on the scaled values is that power times (or
#: squared) the same quantity read on the plain ones: 2**1000 is about 1e301, where a squared deviation passes 1e308.
_HUGE = 2.0**1000
#: The scale at which a variance (about 2**1020) is representable while the sum of a few dozen squares is not.
_SQUARE_EDGE = 2.0**510
#: Scales at which every read below gives a finite answer before the overflow fallback, so it must give the same one.
_ORDINARY_SCALES = (1e-50, 1e-6, 1.0, 37.0, 1e9, 1e50)


def _fraction_std(values: list[float]) -> float:
    """The sample standard deviation in exact arithmetic, rounded once: the reference the scaled read is held to."""
    exact = [Fraction(value) for value in values]
    mean = sum(exact, Fraction(0)) / len(exact)
    variance = sum(((value - mean) ** 2 for value in exact), Fraction(0)) / (len(exact) - 1)
    scale = Fraction(2) ** 2000
    return math.sqrt(float(variance / scale)) * 2.0**1000


def _scaled_run(run: list[list[float]], scale: float) -> list[list[float]]:
    """One run's repeats, each multiplied by ``scale``."""
    return [[value * scale for value in case] for case in run]


def _frozen_t_reads(a: list[float], b: list[float], *, paired: bool) -> tuple[Any, Any]:
    """What :func:`composite_significance` and :func:`difference_interval` gave before the overflow fallback, from the
    frozen t statistic: its effect size or no-test result, and its interval at :data:`INTERVAL_LEVEL`."""
    statistic = frozen_t_statistic(a, b, paired=paired)
    if not isinstance(statistic, FrozenTStatistic):
        return statistic, None
    half = t_critical_two_sided(INTERVAL_LEVEL, statistic.df) * statistic.se
    return statistic.hedges_g, (statistic.delta - half, statistic.delta + half)


class TestSpreadPastTheSquareRange:
    """Values whose squared deviations pass the float range read as the same quantities do on values in it; a quantity
    that is itself past the range raises an error naming the values' range; every result in range is unchanged."""

    def test_a_standard_error_near_1e300_matches_the_exact_one(self) -> None:
        rng = random.Random(300)
        for _ in range(300):
            n = rng.choice((2, 3, 7, 40))
            values = [rng.uniform(-1.0, 1.0) * rng.choice((1e300, 1e306, 3e307)) for _ in range(n)]
            expected = _fraction_std(values) / math.sqrt(n)
            assert standard_error_of_mean(values) == pytest.approx(expected, rel=1e-12), values

    def test_ordinary_values_read_as_the_frozen_reads_bit_for_bit(self) -> None:
        rng = random.Random(301)
        for _ in range(1500):
            scale = rng.choice(_ORDINARY_SCALES)
            n = rng.choice((3, 5, 12, 40))
            a = [rng.gauss(rng.uniform(-3.0, 3.0), rng.choice((1e-9, 1.0))) * scale for _ in range(n)]
            b = [x + rng.gauss(0.2, 1.0) * scale for x in a]
            c = [rng.gauss(0.5, 2.0) * scale for _ in range(rng.choice((2, 4, 9)))]
            cases = [index // 2 for index in range(n)]
            human = [value + 0.1 * scale if index % 2 else None for index, value in enumerate(a)]
            runs = [
                [[rng.gauss(0, 1) * scale for _ in range(rng.choice((1, 2, 4)))] for _ in range(6)] for _ in range(2)
            ]

            assert standard_error_of_mean(a) == frozen_standard_error_of_mean(a)
            for left, right, paired in ((a, b, True), (a, c, False)):
                effect, interval = _frozen_t_reads(left, right, paired=paired)
                result = composite_significance(left, right, paired=paired)
                assert (result if isinstance(effect, tuple) else result.hedges_g) == effect
                assert difference_interval(left, right, paired=paired) == interval
            assert clustered_standard_error(a, cases) == frozen_clustered_standard_error(a, cases)
            assert pairing_correlation(a, b) == frozen_pairing_correlation(a, b)
            assert prediction_powered_mean(a, cases, human) == frozen_prediction_powered_mean(a, cases, human)
            assert variance_components(runs) == frozen_variance_components(runs)
            within = 0.5 * scale * scale
            pairs = [(runs[0], runs[1])]
            assert paired_case_variance(pairs, within) == frozen_paired_case_variance(pairs, within)

    def test_a_standard_error_near_1e150_is_the_frozen_one_bit_for_bit(self) -> None:
        """Squares near 1e300 stay in range, so the plain form reads them and nothing moves."""
        rng = random.Random(305)
        for _ in range(500):
            values = [rng.gauss(0.0, 1.0) * 1e150 for _ in range(rng.choice((2, 5, 40)))]
            assert standard_error_of_mean(values) == frozen_standard_error_of_mean(values)

    def test_the_t_test_reads_huge_values_as_it_reads_them_scaled_down(self) -> None:
        rng = random.Random(302)
        for _ in range(200):
            paired = rng.random() < 0.5
            a = [rng.gauss(0.0, 1.0) for _ in range(rng.choice((3, 8, 20)))]
            b = [x + rng.gauss(0.3, 1.0) for x in a] if paired else [rng.gauss(0.3, 2.0) for _ in range(9)]
            plain = composite_significance(a, b, paired=paired)
            huge = composite_significance([x * _HUGE for x in a], [y * _HUGE for y in b], paired=paired)
            assert huge.p_value == pytest.approx(plain.p_value, rel=1e-9)
            assert huge.hedges_g == pytest.approx(plain.hedges_g, rel=1e-9)
            assert huge.significant is plain.significant

    def test_every_spread_read_on_huge_values_is_the_plain_one_scaled(self) -> None:
        rng = random.Random(303)
        for _ in range(100):
            values = [rng.gauss(0.0, 1.0) for _ in range(12)]
            cases = [index // 3 for index in range(12)]
            other = [value + rng.gauss(0.0, 0.5) for value in values]
            human = [value + 0.1 if index % 2 else None for index, value in enumerate(values)]
            huge, huge_other = [v * _HUGE for v in values], [v * _HUGE for v in other]
            huge_human = [None if v is None else v * _HUGE for v in human]

            sem = standard_error_of_mean(values)
            assert sem is not None
            assert standard_error_of_mean(huge) == pytest.approx(sem * _HUGE, rel=1e-12)
            clustered = clustered_standard_error(values, cases)
            assert clustered is not None
            assert clustered_standard_error(huge, cases) == pytest.approx(clustered * _HUGE, rel=1e-12)
            assert pairing_correlation(huge, huge_other) == pytest.approx(pairing_correlation(values, other), rel=1e-12)
            powered = prediction_powered_mean(values, cases, human)
            huge_powered = prediction_powered_mean(huge, cases, huge_human)
            assert powered is not None and powered.sem is not None
            assert huge_powered is not None
            assert huge_powered.sem == pytest.approx(powered.sem * _HUGE, rel=1e-12)

    def test_variance_components_whose_sums_of_squares_overflow_are_the_plain_ones_scaled(self) -> None:
        rng = random.Random(304)
        for _ in range(50):
            runs = [
                [[level + rng.gauss(0.0, 1.0) for _ in range(5)] for level in [rng.gauss(0.0, 1.0) for _ in range(10)]]
                for _ in range(2)
            ]
            plain = variance_components(runs)
            huge_runs = [_scaled_run(run, _SQUARE_EDGE) for run in runs]
            deviations = [v - math.fsum(case) / len(case) for run in huge_runs for case in run for v in case]
            assert sum(d**2 for d in deviations) == math.inf, "the plain sum of squares must overflow here"
            huge = variance_components(huge_runs)
            assert plain is not None and huge is not None
            squared = _SQUARE_EDGE**2
            assert huge.within_case == pytest.approx(plain.within_case * squared, rel=1e-12)
            assert huge.between_case == pytest.approx(plain.between_case * squared, rel=1e-9)
            assert huge[1:2] + huge[3:] == plain[1:2] + plain[3:]
            plain_paired = paired_case_variance([(runs[0], runs[1])], plain.within_case)
            huge_paired = paired_case_variance([(huge_runs[0], huge_runs[1])], huge.within_case)
            assert plain_paired is not None and huge_paired is not None
            assert huge_paired[0] == pytest.approx(plain_paired[0] * squared, rel=1e-9)
            assert huge_paired[1] == plain_paired[1]

    def test_a_quantity_past_the_float_range_names_the_values_range(self) -> None:
        with pytest.raises(ValueError, match=r"standard deviation of values from -1\.7e\+308 to 1\.7e\+308 is past"):
            standard_error_of_mean([-1.7e308, 1.7e308])
        runs = [_scaled_run([[1.0, -1.0, 2.0], [3.0, 0.0, 1.0]], 2.0**600)]
        with pytest.raises(ValueError, match="within-case variance of values from .* is past the float range"):
            variance_components(runs)

    def test_values_not_finite_read_as_before(self) -> None:
        """Untested, as a non-finite value always was: the fallback reads only finite values."""
        sem = standard_error_of_mean([math.nan, 1.0, 2.0])
        assert sem is not None and math.isnan(sem)
        assert composite_significance([math.inf, 1.0, 2.0], [1.0, 2.0, 3.0], paired=False) == (None, None, None)


class TestEquivalence:
    """The TOST against the measure's declared margin — the only route to a claim of no meaningful change (#592)."""

    @staticmethod
    def _change(
        baseline: list[float], current: list[float], *, margin: float | None, gate: float = 0.0
    ) -> ChangeVerdict:
        return paired_change(
            baseline,
            current,
            min_absolute_change=gate,
            min_relative_change=0.0,
            higher_is_better=True,
            equivalence_margin=margin,
        )

    @pytest.mark.parametrize(
        "diffs",
        [
            [0.01, -0.02, 0.0, 0.015, -0.005],
            [0.05, 0.09, 0.02, 0.07, 0.04, 0.06],
            [0.2, -0.3, 0.1, 0.4, -0.2],
            [0.08, 0.11, 0.09],
            [0.0001, -0.0001] * 20,
        ],
        ids=["centred", "near the edge", "noisy", "three pairs", "forty tight pairs"],
    )
    def test_a_margin_with_no_declared_range_is_never_equivalent_and_names_the_remedy(self, diffs: list[float]) -> None:
        """No test of a mean holds α without a range, so the margin is not tested at all (#695) — even forty pairs
        a hair apart, which the paired t TOST this replaced called equivalent, read no closer than not separated."""
        n = len(diffs)

        verdict = self._change([0.5] * n, [0.5 + d for d in diffs], margin=0.1)

        assert verdict.label != "equivalent" and verdict.equivalence_p is None
        assert verdict.equivalence_untested_reason == EQUIVALENCE_NEEDS_RANGE
        assert verdict.equivalence_untested_reason.startswith("declare value_range")

    def test_a_significant_move_under_the_gate_and_inside_the_margin_reads_equivalent(self) -> None:
        """A real but immaterial move, precisely measured on a declared range: the one shape that earns 'no
        meaningful change'."""
        verdict = paired_change(
            [0.80] * 12,
            [0.81, 0.812, 0.808, 0.811, 0.809, 0.81] * 2,
            min_absolute_change=0.05,
            min_relative_change=0.0,
            higher_is_better=True,
            equivalence_margin=0.05,
            value_range=(0.75, 0.85),
        )

        assert verdict.significant is True and verdict.exceeds_threshold is False
        assert verdict.label == "equivalent" and verdict.equivalence_untested_reason is None

    def test_without_a_margin_no_test_runs_and_no_label_claims_equivalence(self) -> None:
        verdict = self._change([0.80] * 6, [0.81, 0.812, 0.808, 0.811, 0.809, 0.81], margin=None, gate=0.05)

        assert verdict.label == "below_threshold"
        assert verdict.equivalence_p is None and verdict.equivalence_margin is None

    def test_a_directional_label_the_gate_earns_is_kept_and_its_equivalence_p_still_carried(self) -> None:
        """With the gate off, a significant move is flagged even inside the margin — the caller asked for it — and the TOST p rides along."""
        verdict = paired_change(
            [0.80] * 12,
            [0.81, 0.812, 0.808, 0.811, 0.809, 0.81] * 2,
            min_absolute_change=0.0,
            min_relative_change=0.0,
            higher_is_better=True,
            equivalence_margin=0.05,
            value_range=(0.75, 0.85),
        )

        assert verdict.label == "improved"
        assert verdict.equivalence_p is not None and verdict.equivalence_p < SIGNIFICANCE_ALPHA

    def test_identical_samples_with_no_declared_range_are_not_tested_for_equivalence(self) -> None:
        """Zero spread has no t, and with no range nothing bounds a case that could have moved unseen (#693)."""
        verdict = self._change([0.5] * 30, [0.5] * 30, margin=0.05)

        assert verdict.label == "not_separated"
        assert verdict.equivalence_p is None

    @pytest.mark.parametrize(("n_pairs", "label"), [(11, "not_separated"), (12, "equivalent")])
    def test_identical_samples_on_a_declared_range_are_equivalent_once_the_bounded_test_rejects(
        self, n_pairs: int, label: str
    ) -> None:
        """On a 0-1 range at margin 0.25, a hidden full drop in one case of four survives n agreeing cases 0.75^n of
        the time; the bounded test needs twelve (any valid test, eleven)."""
        verdict = paired_change(
            [0.5] * n_pairs,
            [0.5] * n_pairs,
            min_absolute_change=0.0,
            min_relative_change=0.0,
            higher_is_better=True,
            equivalence_margin=0.25,
            value_range=(0.0, 1.0),
        )

        assert verdict.label == label
        assert verdict.equivalence_p is not None and verdict.equivalence_p >= 0.75**n_pairs

    def test_fewer_than_two_pairs_runs_no_equivalence_test(self) -> None:
        verdict = self._change([0.5], [0.5], margin=0.05)

        assert verdict.label == "untested"
        assert verdict.equivalence_p is None


class TestTCriticalTwoSided:
    """The interval multiplier — the reason a small-n interval is not 1.96 wide."""

    @pytest.mark.parametrize(
        ("df", "expected"),
        [(1, 12.706), (2, 4.303), (5, 2.571), (10, 2.228), (30, 2.042), (1000, 1.962)],
        ids=["df1", "df2", "df5", "df10", "df30", "df1000"],
    )
    def test_matches_the_published_95_percent_table(self, df: int, expected: float) -> None:
        assert t_critical_two_sided(0.95, df) == pytest.approx(expected, abs=0.005)

    def test_approaches_the_normal_multiplier_only_at_large_df(self) -> None:
        """The whole point: 1.96 is the limit, not the value at the n an eval arm produces."""
        assert t_critical_two_sided(0.95, 2) > 4.0
        assert t_critical_two_sided(0.95, 100000) == pytest.approx(1.96, abs=0.01)

    def test_a_wider_interval_needs_a_larger_multiplier(self) -> None:
        assert t_critical_two_sided(0.99, 10) > t_critical_two_sided(0.95, 10)

    @pytest.mark.parametrize(("confidence", "df"), [(0.95, 0), (0.95, -1), (0.0, 5), (1.0, 5)])
    def test_rejects_inputs_with_no_answer(self, confidence: float, df: int) -> None:
        with pytest.raises(ValueError):
            t_critical_two_sided(confidence, df)


class TestDisclosedTestNames:
    """Every verdict rides beside the name of the test that produced it."""

    @pytest.mark.parametrize("name", [PAIRED_TEST_NAME, UNPAIRED_TEST_NAME])
    def test_each_name_states_the_threshold_it_applied(self, name: str) -> None:
        """A test name without its α leaves the reader unable to place the verdict."""
        assert f"α={SIGNIFICANCE_ALPHA}" in name

    def test_the_paired_and_unpaired_names_are_distinguishable(self) -> None:
        """A paired test over shared cases and an unpaired one answer different questions."""
        assert PAIRED_TEST_NAME != UNPAIRED_TEST_NAME
        assert "paired" in PAIRED_TEST_NAME
        assert "Welch" in UNPAIRED_TEST_NAME


class TestLevelDifference:
    """The between-level test the divergence lens and the mechanism check read: t where it exists, exact where not."""

    def test_shared_cases_are_paired_and_match_the_paired_t_test(self) -> None:
        a = {"c1": 1.0, "c2": 2.0, "c3": 4.0, "c4": 3.5}
        b = {"c1": 1.6, "c2": 2.1, "c3": 5.0, "c4": 3.9}
        tested = level_difference(a, b)
        reference = composite_significance(list(a.values()), list(b.values()), paired=True)
        assert (tested.test, tested.n_a, tested.n_b) == ("paired", 4, 4)
        assert tested.p_value == pytest.approx(reference.p_value)
        assert tested.separated == reference.significant
        diffs = [b[case] - a[case] for case in a]
        mean = sum(diffs) / 4
        assert tested.se == pytest.approx(math.sqrt(sum((d - mean) ** 2 for d in diffs) / 3) / 2)

    def test_disjoint_cases_are_welch_s(self) -> None:
        a = {"c1": 1.0, "c2": 2.0, "c3": 4.0}
        b = {"d1": 3.0, "d2": 5.5, "d3": 4.0, "d4": 6.0}
        tested = level_difference(a, b)
        reference = composite_significance(list(a.values()), list(b.values()), paired=False)
        assert tested.test == "unpaired"
        assert tested.p_value == pytest.approx(reference.p_value)
        assert tested.delta == pytest.approx(sum(b.values()) / 4 - sum(a.values()) / 3)

    def test_one_case_a_side_is_untested(self) -> None:
        tested = level_difference({"c1": 1.0}, {"c1": 2.0, "c2": 3.0})
        assert (tested.separated, tested.p_value, tested.test) == (None, None, None)
        assert tested.untested_reason == "fewer than two cases on a side"

    @pytest.mark.parametrize("n", [519, 520, 5_000])
    def test_two_flat_sides_are_read_however_many_cases_there_are(self, n: int) -> None:
        """Past about 520 cases a side the ways to split them are past what a float holds, and the reading crashed."""
        assert no_spread_p([Fraction(1)] * n, [Fraction(2)] * n, paired=False) == pytest.approx(0.0, abs=1e-300)
        sides = ({f"{side}{case}": level for case in range(n)} for side, level in (("a", 1.0), ("b", 2.0)))
        assert level_difference(*sides).delta == 1.0

    @pytest.mark.parametrize("n", [2, 6, 40])
    def test_an_alike_shift_with_no_range_is_not_separated_and_says_why(self, n: int) -> None:
        """Every case moving by one amount leaves no t, and with no range no test of the mean can call it (#597).

        The sign-flip p ``2^(1-n)`` this once read called six cases separated; it tests symmetry, not the mean.
        """
        a = {f"c{i}": Fraction(i, 10) for i in range(n)}
        b = {case: value + Fraction(1, 10) for case, value in a.items()}
        tested = level_difference(a, b)
        assert (tested.separated, tested.p_value, tested.untested_reason) == (False, None, None)
        assert tested.not_separated_reason == UNIFORM_MOVE_NEEDS_RANGE

    @pytest.mark.parametrize("n", [2, 6, 12])
    def test_an_alike_shift_on_a_declared_range_is_read_by_the_bounded_test(self, n: int) -> None:
        a = {f"c{i}": Fraction(i, 10) for i in range(n)}
        b = {case: value + Fraction(1) for case, value in a.items()}
        tested = level_difference(a, b, value_range=(0.0, 3.0))
        expected = bounded_separation_p(list(a.values()), list(b.values()), paired=True, value_range=(0.0, 3.0))
        assert expected is not None
        assert tested.p_value == expected
        assert tested.separated is (expected < SIGNIFICANCE_ALPHA)
        assert tested.not_separated_reason is None

    def test_the_counterexample_null_cannot_read_twenty_alike_cases_below_their_chance(self) -> None:
        """Twenty cases each up one point on 1-5 arise one time in 87 from a mean that did not move (+1 four times
        in five, −4 the fifth); a valid p is at least that, where the sign flip said one in 524,288 (#597)."""
        a = {f"c{i}": float(1 + i % 4) for i in range(20)}
        b = {case: value + 1.0 for case, value in a.items()}
        tested = level_difference(a, b, value_range=(1.0, 5.0))
        assert tested.p_value is not None and tested.p_value >= 0.8**20 > 2.0**-19

    def test_an_alike_shift_of_decimals_is_decided_exactly(self) -> None:
        """0.1→0.3 and 0.2→0.4 are one shift; in floats they differ in the last place, which a t would read."""
        a = {"c1": Fraction("0.1"), "c2": Fraction("0.2")}
        b = {"c1": Fraction("0.3"), "c2": Fraction("0.4")}
        assert level_difference(a, b).not_separated_reason == UNIFORM_MOVE_NEEDS_RANGE

    @pytest.mark.parametrize(("n_a", "n_b"), [(2, 2), (4, 4), (3, 5), (12, 12)])
    def test_two_constants_are_read_by_the_bounded_test_or_not_called(self, n_a: int, n_b: int) -> None:
        """Two unpaired constants: the bounded test on a declared range, and with none not separated."""
        a = {f"a{i}": 0.0 for i in range(n_a)}
        b = {f"b{i}": 1.0 for i in range(n_b)}
        unranged = level_difference(a, b)
        assert (unranged.separated, unranged.p_value) == (False, None)
        assert unranged.not_separated_reason == UNIFORM_MOVE_NEEDS_RANGE
        ranged = level_difference(a, b, value_range=(0.0, 1.0))
        expected = bounded_separation_p(list(a.values()), list(b.values()), paired=False, value_range=(0.0, 1.0))
        assert expected is not None and ranged.p_value == expected
        assert ranged.separated is (expected < SIGNIFICANCE_ALPHA)

    def test_identical_values_are_tested_and_not_separated(self) -> None:
        tested = level_difference({"c1": 3.0, "c2": 3.0}, {"c1": 3.0, "c2": 3.0})
        assert (tested.separated, tested.p_value, tested.delta) == (False, 1.0, 0.0)

    def test_equivalence_needs_a_margin_a_declared_range_and_shared_cases(self) -> None:
        a = {f"c{i}": 0.05 + 0.09 * i for i in range(10)}
        b = {case: value + (0.01 if int(case[1:]) % 2 else -0.01) for case, value in a.items()}
        on_range: dict[str, Any] = {"equivalence_margin": 0.5, "value_range": (0.0, 1.0)}
        assert level_difference(a, b).equivalent is None
        assert level_difference(a, b, **on_range).equivalent is True
        assert level_difference(a, b, equivalence_margin=0.5).equivalent is None, "no range, no test (#695)"
        disjoint = {f"d{i}": value for i, value in enumerate(b.values())}
        assert level_difference(a, disjoint, **on_range).equivalent is None


class TestSeparationPAgreesWithLevelDifference:
    """One concept, one answer: the frontier's separation p and the between-level test's p for one pattern."""

    @pytest.mark.parametrize(("n_a", "n_b"), [(2, 2), (3, 3), (4, 4), (3, 5), (2, 9)])
    def test_two_unpaired_constants_read_one_answer(self, n_a: int, n_b: int) -> None:
        """Each side constant, the two different: the bounded p on a range, and no p and the same refusal without."""
        a, b = [1.0] * n_a, [2.0] * n_b
        tested = level_difference({f"a{i}": 1.0 for i in range(n_a)}, {f"b{i}": 2.0 for i in range(n_b)})
        assert separation_p(a, b, paired=False) is None and tested.p_value is None
        assert separation_test(a, b, paired=False).refusal == tested.not_separated_reason == UNIFORM_MOVE_NEEDS_RANGE
        ranged = level_difference(
            {f"a{i}": 1.0 for i in range(n_a)}, {f"b{i}": 2.0 for i in range(n_b)}, value_range=(0.0, 3.0)
        )
        assert separation_p(a, b, paired=False, value_range=(0.0, 3.0)) == ranged.p_value is not None

    @pytest.mark.parametrize("n", [2, 5, 6, 8])
    def test_an_alike_paired_shift_reads_one_answer(self, n: int) -> None:
        # Exactly representable, so the differences carry no float residue for a t statistic to read.
        a = [float(i) for i in range(n)]
        b = [value + 0.5 for value in a]
        tested = level_difference(dict(enumerate(a)), dict(enumerate(b)))
        assert separation_p(a, b, paired=True) is None and tested.p_value is None and tested.separated is False
        ranged = level_difference(dict(enumerate(a)), dict(enumerate(b)), value_range=(0.0, 10.0))
        assert separation_p(a, b, paired=True, value_range=(0.0, 10.0)) == ranged.p_value is not None

    @pytest.mark.parametrize("n", [3, 6, 8, 12])
    def test_a_constant_shift_with_float_residue_is_read_exactly(self, n: int) -> None:
        """``i/10`` against ``i/10 + 0.5``: the float differences are not all 0.5, the decimal ones are.

        Over floats the t-test read the residue as a tiny, perfectly consistent spread and returned a p near
        1e-113. Read exactly there is no spread: the bounded test on a range, and no test without one, on both paths.
        """
        a = [i / 10 for i in range(n)]
        b = [i / 10 + 0.5 for i in range(n)]
        assert len({y - x for x, y in zip(a, b)}) > 1, "the fixture must carry float residue to test anything"
        tested = level_difference(dict(enumerate(a)), dict(enumerate(b)), value_range=(0.0, 2.0))
        p = separation_p(a, b, paired=True, value_range=(0.0, 2.0))
        assert p is not None and p == tested.p_value and p > 1e-6
        assert separation_p(a, b, paired=True) is None

    @pytest.mark.parametrize("paired", [True, False])
    def test_identical_values_read_one(self, paired: bool) -> None:
        """No gap and no spread: the exact p is 1, as level_difference states it."""
        assert separation_p([3.0, 3.0, 3.0], [3.0, 3.0, 3.0], paired=paired) == 1.0
        assert level_difference({"c1": 3.0, "c2": 3.0}, {"c1": 3.0, "c2": 3.0}).p_value == 1.0

    def test_a_t_test_p_is_the_level_difference_p(self) -> None:
        a = {"c1": 1.0, "c2": 2.0, "c3": 4.0}
        b = {"d1": 3.0, "d2": 5.5, "d3": 4.0, "d4": 6.0}
        assert separation_p(list(a.values()), list(b.values()), paired=False) == pytest.approx(
            level_difference(a, b).p_value
        )

    def test_one_value_a_side_has_no_p(self) -> None:
        assert separation_p([1.0], [2.0, 2.0], paired=False) is None
        assert separation_p([1.0], [2.0], paired=True) is None


def test_a_difference_interval_stays_inside_the_differences_a_declared_range_allows() -> None:
    """Three of six pass/fail cases flip: the t interval runs to 1.075, past the largest difference two rates can have.

    Clipped to ± the range's width, it still covers whatever the unclipped one covered (the true difference is
    inside the clip), and zero is excluded exactly when it was.
    """
    control, contrast = [0.0] * 6, [1.0, 1.0, 1.0, 0.0, 0.0, 0.0]
    low, high = difference_interval(control, contrast, paired=True) or (0.0, 0.0)
    assert high > 1.0, "the unclipped t interval runs past the range"
    assert difference_interval(control, contrast, paired=True, value_range=(0.0, 1.0)) == (low, 1.0)
    assert difference_interval([1.0] * 6, [0.0, 0.0, 0.0, 1.0, 1.0, 1.0], paired=True, value_range=(0.0, 1.0)) == (
        -1.0,
        -low,
    )
    on_a_wider_scale = difference_interval(control, contrast, paired=True, value_range=(1.0, 5.0))
    assert on_a_wider_scale == (low, high), "a 1-5 difference can reach 4"


def test_a_bounded_mean_interval_is_none_for_too_few_values_and_refuses_one_outside_its_range() -> None:
    assert bounded_mean_interval([0.5], (0.0, 1.0)) is None
    assert bounded_mean_interval([], (0.0, 1.0)) is None
    interval = bounded_mean_interval([0.0, 0.5, 1.0, 1.0], (0.0, 1.0))
    assert interval is not None and 0.0 <= interval[0] < interval[1] <= 1.0
    # A value outside the declared range is the caller's defect, not "no interval", even beside too few values.
    with pytest.raises(ValueError, match="outside the declared range"):
        bounded_mean_interval([0.5, 1.5], (0.0, 1.0))
    with pytest.raises(ValueError, match="outside the declared range"):
        bounded_mean_interval([-0.1], (0.0, 1.0))
