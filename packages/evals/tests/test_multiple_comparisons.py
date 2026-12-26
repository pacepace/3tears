"""Multiple comparisons: the readings an aspect is decided on are corrected as one, and verdicts read the adjusted p.

Ten comparisons at α=0.05 find a chance "difference" more often than not, so the bundle tests each
contrast against the control on every reading the aspect is decided on, Holm-corrects inside that
family, and reads each verdict off the adjusted p. The fixture declares every reading it carries as
primary, so each is in the family (owner ruling, 2026-12-24: with none declared the pass rate decides
alone); which readings decide is held by ``test_primary_readings.py``.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``holm_adjust``: dropping the running maximum (adjusted p no longer monotone); multiplying by ``m``
  for every rank (plain Bonferroni); removing the out-of-range refusal.
- ``multiple_comparisons``: reading the verdict off ``p_raw`` instead of ``p_adjusted``; correcting
  over each comparison alone (``holm_adjust([p])``); dropping the control-variant filter on pairs.
- ``_compare`` (through the bundle): disabling the paired no-spread branch, so a deterministic gap is named as a
  shortage of cases; reading the gap by the t-test's refusal instead of ``separation_p``, so a constant
  shift over twelve cases reads untested.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import random
from collections.abc import Sequence
from typing import Any
from dataclasses import replace

import pytest

from threetears.evals.analysis import (
    AnalysisContextBundle,
    ComparisonFamily,
    FamilyComparison,
    assemble_context_bundle,
)
from threetears.evals.analysis.stats import (
    UNIFORM_MOVE_NEEDS_RANGE,
    bounded_separation_p,
    composite_significance,
    holm_adjust,
    paired_equivalence,
    pairing_correlation,
    separation_p,
)
from threetears.evals.analysis.report.blocks import CellValue, TableBlock
from threetears.evals.analysis.report.model import Report
from threetears.evals.analysis.style import AFTER_THE_RESULTS
from threetears.evals.kernel import CampaignArm
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.schema import EvalResult, RubricScore
from threetears.evals.schema.models import LatencyMetrics
from threetears.evals.kernel.host import HostProfile, MeasureRegistry
from threetears.evals.kernel.metrics import MeritAxis
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.simulation_support import ClusteredDesign, draw_paired_arms


def _table(report: Report, name: str) -> TableBlock:
    """The report's one table named ``name``."""
    (table,) = [block for block in report.blocks if isinstance(block, TableBlock) and block.name == name]
    return table


def _text(value: CellValue) -> str:
    """A text cell's value: a cell holding anything else fails here, naming it."""
    assert isinstance(value, str), f"{value!r} is not a text cell"
    return value


#: Per-case score differences, contrast minus control, over twelve cases. Raw paired p ≈ 0.026: a
#: separation at α=0.05 when tested alone, and not once nine other comparisons share its family.
BORDERLINE = (1, 1, 1, 1, 1, 1, 0, 0, -1, 1, 0, 0)

#: A difference of zero mean with spread: raw p = 1.
NOISE = (1, -1) * 6

#: A clear improvement with spread: survives any correction a family of ten applies.
CLEAR = (1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 1)

CONTROL = "control-model"
CONTRAST = "contrast-model"


def _dims(n: int) -> list[str]:
    return [f"extraction.d{index}" for index in range(n)]


def _bundle(
    differences: Sequence[Sequence[int]],
    *,
    merit_axes: list[MeritAxis] | None = None,
    control: str | None = CONTROL,
    questions: bool = True,
    cases: int = 12,
    matched: tuple[Sequence[bool], Sequence[bool]] | None = None,
    accuracy: tuple[Sequence[float], Sequence[float]] | None = None,
    profile: HostProfile | None = None,
    rigs: Sequence[str] = ("",),
    contrast_cases: Sequence[int] | None = None,
    unpaired: int | None = None,
    apparatus: bool = False,
    asked_after_runs: bool = False,
    primary: Sequence[str] | None = None,
    planned: int | None = 1,
) -> AnalysisContextBundle:
    """A control and one contrast, scored on one judged dimension per entry of ``differences``, on each of ``rigs``.

    The control scores 3 on every dimension of every case; the contrast scores ``3 + difference``.
    Results carry no goal check and no cost, so the judged dimensions and the pass rate are the whole family — unless
    ``matched`` gives each side's per-case classifier verdicts, landed as ``match``, or ``accuracy`` each side's
    per-case ``field_accuracy``. ``contrast_cases`` names the cases the contrast ran (default: all of them);
    ``unpaired`` instead gives the contrast that many cases of its own, none shared with the control, so the
    comparison is unpaired.
    ``apparatus`` gives every result a judge phase and a blended spend that differ sharply between the arms —
    the rig's own readings, which no family may test.
    ``primary`` is what the design declares decides the question; by default, every reading the results carry. The design
    plans ``planned`` looks, by default one, so a figure is raised for its family alone.
    """
    dims = _dims(len(differences))
    if primary is None:
        carried = ["accuracy"] if matched is not None else ["field_accuracy"] if accuracy is not None else []
        primary = [*dims, *carried, *(["passed"] if dims else [])] if questions else []
    runs = []
    results: dict[str, list[EvalResult]] = {}
    for model, rig in ((model, rig) for model in (CONTROL, CONTRAST) for rig in rigs):
        # A rig is the reviewer pool the toy host records as apparatus; "" leaves the run on the default one.
        payload = {"toyhost": {"reviewer_pool": rig}} if rig else {}
        run = make_eval_run(status="completed", candidate_model=model, host_payload=payload)
        runs.append(run)
        results[run.id] = [
            make_eval_result(
                id=f"{model}-{rig}-{case}",
                eval_run_id=run.id,
                scope_id=run.scope_id,
                model=model,
                test_case_id=f"tc-u{case:02d}" if unpaired is not None and model == CONTRAST else f"tc-{case:02d}",
                goal_state_outcomes=[],
                cost_usd=(0.5 if model == CONTRAST else 0.1) + 0.01 * case if apparatus else None,
                latency=(
                    LatencyMetrics(judge_ms=(9000.0 if model == CONTRAST else 1000.0) + 10.0 * case)
                    if apparatus
                    else None
                ),
                host_measures=(
                    {"match": matched[model == CONTRAST][case]}
                    if matched is not None
                    else {"field_accuracy": accuracy[model == CONTRAST][case]}
                    if accuracy is not None
                    else {}
                ),
                rubric_scores=[
                    RubricScore(
                        dim=dim,
                        score=3 + (diffs[case] if model == CONTRAST else 0),
                        scale="ordinal",
                        axis="capability",
                        judge_temperature=0.0,
                    )
                    for dim, diffs in zip(dims, differences, strict=True)
                ],
            )
            for case in range(cases if unpaired is None or model == CONTROL else unpaired)
            if model == CONTROL or contrast_cases is None or case in contrast_cases
        ]
    # Asked before the runs, so the bundle names no criterion as set after its readings (``late_criteria``);
    # ``asked_after_runs`` asks it a day after the last of them, after their results, instead.
    asked = max(run.created_at for run in runs) if asked_after_runs else min(run.created_at for run in runs)
    if asked_after_runs:
        asked = (datetime.fromisoformat(asked) + timedelta(days=1)).isoformat()
    campaign = make_aspect_campaign(
        label="b",
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(
            merit_axes=(merit_axes or ["quality"]) if questions else None,
            primary_readings=list(primary),
            planned_looks=planned,
        ),
        question="is the contrast better?" if questions else "",
        asked_at=asked if questions else None,
        control=CampaignArm(
            label="control",
            role="control",
            variant_key=fixture_variant_key(control),
            identity_version=IDENTITY_VERSION,
            named_at=asked if questions else None,
        )
        if control
        else None,
        scope_id=runs[0].scope_id,
        name="family of comparisons",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
    )
    return assemble_context_bundle(
        campaign, storage=ToyhostStorage(runs, results), profile=profile if profile is not None else toyhost_profile()
    )


def _family(bundle: AnalysisContextBundle) -> ComparisonFamily:
    (family,) = bundle.multiple_comparisons.families
    return family


def _judged(family: ComparisonFamily) -> list[FamilyComparison]:
    """The family's judged comparisons: the fixture declares the aspect's pass rate primary too, so a judged reading is
    picked out by kind."""
    return [comparison for comparison in family.comparisons if comparison.reading == "judged"]


def _pass_rate(family: ComparisonFamily) -> FamilyComparison:
    """The question's pass rate in its family: one contrast on the trial reading."""
    (comparison,) = [comparison for comparison in family.comparisons if comparison.reading == "trial"]
    return comparison


# --- the arithmetic ----------------------------------------------------------------------------------


class TestHolm:
    def test_the_worked_family(self) -> None:
        # Sorted: 0.005×4=0.02, 0.01×3=0.03, 0.03×2=0.06, 0.04×1=0.04 → raised to 0.06 by monotonicity.
        assert holm_adjust([0.01, 0.04, 0.03, 0.005]) == pytest.approx([0.03, 0.06, 0.06, 0.02])

    def test_an_adjusted_p_is_never_below_one_ranked_beneath_it(self) -> None:
        adjusted = holm_adjust([0.04, 0.045])
        assert adjusted == pytest.approx([0.08, 0.08]), "the larger p's own product (0.045) is raised to 0.08"

    def test_it_is_capped_at_one_and_a_family_of_one_is_uncorrected(self) -> None:
        assert holm_adjust([0.6, 0.7]) == pytest.approx([1.0, 1.0])
        assert holm_adjust([0.026]) == pytest.approx([0.026])
        assert holm_adjust([]) == []

    @pytest.mark.parametrize("stray", [-0.1, 1.5, float("nan")])
    def test_a_value_that_is_not_a_probability_is_refused(self, stray: float) -> None:
        with pytest.raises(ValueError, match="must lie in"):
            holm_adjust([0.01, stray])

    def test_a_cap_on_the_true_hypotheses_caps_the_multiplier(self) -> None:
        """Shaffer's refinement: with at most two of four hypotheses true, no p is multiplied by more than two."""
        # Sorted: 0.01×min(4,2)=0.02, 0.02×min(3,2)=0.04, 0.5×2=1.0, 0.6×1=0.6 → raised to 1.0 by monotonicity.
        assert holm_adjust([0.5, 0.01, 0.6, 0.02], max_true=2) == pytest.approx([1.0, 0.02, 1.0, 0.04])
        assert holm_adjust([0.01, 0.04, 0.03, 0.005], max_true=4) == holm_adjust([0.01, 0.04, 0.03, 0.005])
        with pytest.raises(ValueError, match="max_true"):
            holm_adjust([0.01], max_true=0)


# --- the bundle --------------------------------------------------------------------------------------


class TestAFamilyOfTenCorrectsAVerdictAwayAndTheWriterSeesOnlyTheAdjustedP:
    """Done when: a family of 10 has a verdict that survives raw p and fails adjusted p, and the memo prompt sees only the adjusted figure."""

    def test_the_borderline_reading_separates_on_raw_p_and_not_on_adjusted(self) -> None:
        family = _family(_bundle([BORDERLINE, *[NOISE] * 9]))

        # Ten judged readings and the question's pass rate (the contrast fails seven cases' trials the control passes: a
        # yes/no reading over the same cases, so read by the paired sign-flip, 2 ways in 2^7), which ranks first, so the
        # borderline reading's step is the tenth of eleven.
        assert family.family_size == 11
        assert len(family.comparisons) == 11 and family.n_untested == 0
        borderline = next(c for c in family.comparisons if c.name == "extraction.d0")
        assert borderline.test == "paired" and borderline.p_raw is not None and borderline.p_adjusted is not None
        assert borderline.p_raw < 0.05, "the raw p alone would have called this a separation"
        assert borderline.p_adjusted >= 0.05
        assert borderline.p_adjusted == pytest.approx(min(1.0, 10 * borderline.p_raw))
        assert borderline.verdict == "not_separated"
        passed = _pass_rate(family)
        assert passed.basis == "sign_flip" and passed.p_raw is not None and passed.p_raw < borderline.p_raw
        assert passed.p_adjusted == pytest.approx(min(1.0, 11 * passed.p_raw))
        assert "11 comparisons" in family.disclosure and "Holm" in family.disclosure

    def test_the_same_reading_alone_is_a_separation_so_the_family_made_the_difference(self) -> None:
        # Alone means a family of one: the one reading the question is decided on.
        family = _family(_bundle([BORDERLINE], primary=["extraction.d0"]))

        (alone,) = family.comparisons
        assert family.family_size == 1
        assert alone.p_adjusted == pytest.approx(alone.p_raw)
        assert alone.verdict == "improved"
        # The pass rate declared beside it is the family's second member, and that alone takes the separation away.
        asked = _family(_bundle([BORDERLINE]))
        (judged,) = _judged(asked)
        assert asked.family_size == 2 and judged.p_raw == pytest.approx(alone.p_raw)
        assert judged.p_raw is not None
        assert judged.p_adjusted == pytest.approx(2 * judged.p_raw) and judged.verdict == "not_separated"


class TestVerdicts:
    def test_a_clear_improvement_survives_a_family_of_ten(self) -> None:
        family = _family(_bundle([CLEAR, *[NOISE] * 9]))
        clear = next(c for c in family.comparisons if c.name == "extraction.d0")
        assert clear.p_adjusted is not None and clear.p_adjusted < 0.05
        assert clear.verdict == "improved"
        assert all(c.verdict == "not_separated" for c in family.comparisons if c is not clear)

    def test_a_clear_decline_is_a_regression(self) -> None:
        family = _family(_bundle([tuple(-d for d in CLEAR)]))
        (decline,) = _judged(family)
        assert decline.delta is not None and decline.delta < 0
        assert decline.verdict == "regressed"
        # Every declined case drops below the bar, so the question's pass rate, its family's other member, regresses
        # with it.
        passed = _pass_rate(family)
        assert family.family_size == 2 and passed.verdict == "regressed"
        assert passed.delta == pytest.approx(-11 / 12)

    def test_a_uniform_shift_over_few_cases_is_tested_on_the_scale_and_not_separated(self) -> None:
        """Five cases each up one point on the 1-5 scale: the bounded test on the scale reads it, and cannot show it.

        The exact sign-flip test once called this untested below six cases and separated from six on: it tests
        symmetry, not the mean (#597).
        """
        gap = _family(_bundle([(1,) * 5], cases=5))
        (moved,) = _judged(gap)
        assert (moved.verdict, moved.test, moved.basis, moved.hedges_g) == ("not_separated", "paired", "bounded", None)
        assert moved.p_raw == bounded_separation_p([3.0] * 5, [4.0] * 5, paired=True, value_range=(1.0, 5.0))
        assert moved.interval is not None and moved.interval[0] <= 0.0 <= moved.interval[1]
        # The question's pass rate is the family's other member: every trial passes on both arms, so it moved nothing.
        assert gap.family_size == 2 and gap.n_untested == 0
        assert (_pass_rate(gap).verdict, _pass_rate(gap).p_raw) == ("not_separated", 1.0)

    def test_an_untested_comparison_says_which_refusal_it_hit(self) -> None:
        # One case: too few on a side for any test.
        thin = _family(_bundle([(1,)], cases=1))
        (single,) = _judged(thin)
        assert single.verdict == "untested"
        assert single.untested_reason is not None and "fewer than two" in single.untested_reason
        assert _pass_rate(thin).verdict == "untested"
        assert thin.family_size == 2, "each was declared, so each still counts, at a luck of 1"

    @pytest.mark.parametrize("cases", [30, 40])
    def test_a_constant_shift_is_separated_by_the_bounded_test_with_its_interval(self, cases: int) -> None:
        """Every shared case moved by +1 on the 1-5 scale: the bounded test separates it once the cases can show
        it, and states its interval, so a separation is never shown with none beside it (#597)."""
        family = _family(_bundle([(1,) * cases], cases=cases))
        (moved,) = _judged(family)
        expected = bounded_separation_p([3.0] * cases, [4.0] * cases, paired=True, value_range=(1.0, 5.0))
        assert (moved.test, moved.basis, moved.p_raw) == ("paired", "bounded", expected)
        assert moved.p_raw == separation_p([3.0] * cases, [4.0] * cases, paired=True, value_range=(1.0, 5.0))
        # The question's pass rate is the second member (every trial passes on both arms): the step is 1 − α/2.
        assert moved.verdict == "improved" and family.family_size == 2
        assert expected is not None
        assert moved.p_adjusted == pytest.approx(2 * expected)
        assert moved.hedges_g is None, "no spread, so no finite effect size"
        assert moved.interval is not None and moved.interval[0] > 0.0, "the bounded test's own interval"

    def test_the_counterexample_null_cannot_read_twenty_uniform_cases_below_their_chance(self) -> None:
        """Twenty cases each up one point arise one time in 87 from a mean that did not move (+1 four times in five,
        −4 the fifth). The contrast's p is at least that, where the sign flip stated 2^-19 and separated it."""
        (moved,) = _judged(_family(_bundle([(1,) * 20], cases=20)))
        assert moved.p_raw is not None and moved.p_raw >= 0.8**20 > 2.0**-19

    def test_identical_values_are_tested_and_not_separated(self) -> None:
        (same,) = _judged(_family(_bundle([(0,) * 12])))
        assert (same.verdict, same.test, same.p_raw, same.hedges_g) == ("not_separated", "paired", 1.0, None)

    @pytest.mark.parametrize(("n_control", "n_contrast"), [(4, 4), (3, 5), (3, 4)])
    def test_two_constant_sides_unpaired_are_read_by_the_bounded_test(self, n_control: int, n_contrast: int) -> None:
        (comparison,) = _judged(
            _family(_bundle([(1,) * max(n_control, n_contrast)], cases=n_control, unpaired=n_contrast))
        )
        assert (comparison.test, comparison.basis) == ("unpaired", "bounded")
        assert comparison.p_raw == bounded_separation_p(
            [3.0] * n_control, [4.0] * n_contrast, paired=False, value_range=(1.0, 5.0)
        )
        assert comparison.hedges_g is None and comparison.untested_reason is None
        assert comparison.verdict == "not_separated", "a handful of cases a side cannot show a mean moved"

    def test_comparisons_are_against_the_control_only(self) -> None:
        family = _family(_bundle([CLEAR]))
        # The judged reading and the question's pass rate, each against the control.
        assert [c.reading for c in family.comparisons] == ["judged", "trial"]
        for comparison in family.comparisons:
            assert comparison.control.variant_key == fixture_variant_key(CONTROL)
            assert comparison.contrast.variant_key == fixture_variant_key(CONTRAST)
            assert comparison.control.n_cases == comparison.contrast.n_cases == 12


class TestWhatAFamilyCovers:
    def test_a_question_about_cost_draws_no_verdict_from_a_judged_dimension(self) -> None:
        quality = _family(_bundle([CLEAR], merit_axes=["quality"]))
        assert [c.name for c in quality.comparisons if c.reading == "judged"] == ["extraction.d0"], (
            "the positive control: a quality question does compare the judged dimension"
        )

        family = _family(_bundle([CLEAR], merit_axes=["cost"]))
        assert family.merit_axes == ["cost"]
        assert not [c for c in family.comparisons if c.reading == "judged"]

    def test_no_question_means_the_pass_rate_alone_is_tested_and_every_other_reading_is_a_lead(self) -> None:
        """A campaign that asked nothing is not licensed to report chance differences: it calls its pass rate and
        nothing else (owner ruling, 2026-12-24: what decides a campaign when nobody says)."""
        bundle = _bundle([CLEAR, *[NOISE] * 9], questions=False)

        family = _family(bundle)
        assert bundle.multiple_comparisons.withheld is None
        assert (family.aspect, family.merit_axes, family.family_size) == (None, [], 1)
        assert family.disclosure.startswith(
            "This campaign asks no question of this aspect, so its pass rate decides it. Every other reading is a lead. "
        )
        leads = bundle.multiple_comparisons.exploratory
        assert leads is not None and {c.verdict for c in leads.comparisons} == {"not_separated"}

    def test_a_question_asked_after_the_runs_builds_the_family_one_asked_before_them_builds(self) -> None:
        """Disclosed, never enforced (owner, 2026-10-21): the same question over the same runs reads the same family,
        corrected the same way, whenever it was asked; only the late criteria say the aspect came after them, and the
        family's sentence that its 5% does not cover that choice. Neither plans its looks: a plan declared after the
        results is not in force."""
        timely = _bundle([CLEAR, *[NOISE] * 9], primary=(), planned=None)
        late = _bundle([CLEAR, *[NOISE] * 9], primary=(), planned=None, asked_after_runs=True)

        family = _family(late)
        assert (family.aspect, family.family_size) == ("b", 1), "the question's pass rate (owner ruling, 2026-12-24)"
        said = f" {AFTER_THE_RESULTS}"
        assert said in family.disclosure
        unsaid = family.model_copy(update={"disclosure": family.disclosure.replace(said, "")})
        assert unsaid == _family(timely)
        assert late.multiple_comparisons.exploratory == timely.multiple_comparisons.exploratory
        assert late.question_declared and timely.question_declared
        (aspect,) = [said for said in late.reading_scope.late_criteria if said.criterion == "aspect"]
        assert late.first_result_at is not None
        assert aspect.set_at is not None and aspect.set_at > late.first_result_at
        assert timely.reading_scope.late_criteria == []

    def test_a_chance_difference_in_a_campaign_with_no_question_does_not_separate(self) -> None:
        """The Done-when case, with no question declared: raw p ≈ 0.026 separates alone, and among ten readings nobody
        asked about it is a lead called nothing (owner ruling, 2026-12-24)."""
        leads = _bundle([BORDERLINE, *[NOISE] * 9], questions=False).multiple_comparisons.exploratory
        assert leads is not None
        borderline = next(c for c in leads.comparisons if c.name.endswith("d0"))
        assert borderline.p_raw is not None and borderline.p_raw < 0.05
        assert borderline.verdict == "not_separated"
        assert borderline.p_adjusted is None

    @pytest.mark.parametrize(
        ("control", "graded", "said"),
        [
            (
                None,
                {"differences": [CLEAR]},
                "No version is named the control, so nothing is compared with one here. The versions are compared with each "
                "other in the scorecard, under By aspect, pair by pair.",
            ),
            # Versions are compared two by two on the pass rate alone, and a score fails no trial.
            (
                None,
                {"differences": [], "accuracy": ([0.5] * 12, [0.6] * 12)},
                "No version is named the control, so nothing is compared with one here.",
            ),
            (
                "gone",
                {"differences": [CLEAR]},
                "The version named the control has no results here, so nothing is compared with it.",
            ),
        ],
        ids=["none named", "none named and no pass rate", "no results"],
    )
    def test_no_control_means_no_family_and_says_where_the_versions_are_compared(
        self, control: str | None, graded: dict[str, Any], said: str
    ) -> None:
        bundle = _bundle(control=control, **graded)
        assert bundle.multiple_comparisons.families == []
        assert bundle.multiple_comparisons.withheld == said

    def test_a_contrast_is_paired_with_the_control_on_its_own_rig_only(self) -> None:
        """Two rigs: each contrast cell meets the control cell of its rig, never the other's."""
        family = _family(_bundle([CLEAR], rigs=("pool-a", "pool-b")))

        rigs = {c.control.apparatus_class_id for c in family.comparisons}
        assert len(rigs) == 2, "the fixture puts the cells on two rigs"
        assert all(c.control.apparatus_class_id == c.contrast.apparatus_class_id for c in family.comparisons)
        assert family.family_size == 1 * 2 * 2, "one contrast arm x two readings (judged, the pass rate) x two rigs"

    def test_the_bundle_test_and_the_stats_test_are_one_computation(self) -> None:
        family = _family(_bundle([BORDERLINE]))
        (comparison,) = _judged(family)
        expected = composite_significance([3.0] * 12, [3.0 + d for d in BORDERLINE], paired=True)
        assert comparison.p_raw == pytest.approx(expected.p_value)

    def test_a_classifier_s_verdict_is_one_comparison_on_the_quality_axis(self) -> None:
        """``match`` lands once and ``accuracy`` is derived from it: the family tests the verdict once, under ``accuracy``."""
        control = [True] * 6 + [False] * 6
        contrast = [True] * 11 + [False]
        family = _family(_bundle([], matched=(control, contrast), merit_axes=["quality"]))

        measured = [c for c in family.comparisons if c.reading == "measure"]
        assert [c.name for c in measured] == ["accuracy"]
        (accuracy,) = measured
        assert accuracy.control.mean == 0.5
        assert accuracy.contrast.mean == pytest.approx(11 / 12)
        # The classifier's verdict is the trial's pass/fail here, so the question's pass rate is the accuracy case for
        # case: one hypothesis, read once, as the accuracy.
        assert family.family_size == 1
        assert not [c for c in family.comparisons if c.reading == "trial"]

        cost = _family(_bundle([], matched=(control, contrast), merit_axes=["cost"]))
        assert not [c for c in cost.comparisons if c.name == "accuracy"], "it sits on quality, not on every axis"


# --- materiality: a separated difference too small to act on is labelled so -----------------------------


def _accuracy_threshold(threshold: float | None, *, ranged: bool = True) -> HostProfile:
    """The toy host with ``field_accuracy``'s margin at ``threshold``, and with no declared range unless ``ranged``."""
    profile = toyhost_profile()
    unranged = {} if ranged else {"value_range": None}
    measures = tuple(
        descriptor.model_copy(update={"materiality_threshold": threshold, **unranged})
        if descriptor.name == "field_accuracy"
        else descriptor
        for descriptor in TOYHOST_MEASURES
    )
    return replace(profile, measures=MeasureRegistry(measures, families=profile.measures.families))


#: The contrast extracts about two points better on every case, with spread: separated after any correction by the t
#: test, which reads ``field_accuracy`` where it declares no range (on its range of 0 to 1 the bounded test reads it, and
#: twelve cases cannot show two points there).
_ACCURACY = ([0.80, 0.81, 0.79, 0.80] * 3, [0.82, 0.83, 0.82, 0.82] * 3)


def _accuracy_unranged() -> HostProfile:
    """The toy host with ``field_accuracy`` declaring no range."""
    profile = toyhost_profile()
    measures = tuple(
        descriptor.model_copy(update={"value_range": None}) if descriptor.name == "field_accuracy" else descriptor
        for descriptor in TOYHOST_MEASURES
    )
    return replace(profile, measures=MeasureRegistry(measures, families=profile.measures.families))


def test_a_uniform_shift_on_a_measure_with_no_range_is_not_separated_and_says_why() -> None:
    """Every case 0.1 better on a measure that declares no range: no test of the mean can call that (#597).

    The sign-flip reading called twelve such cases improved. Now the row is not separated, counts in the family at a
    luck of 1 (it was declared, and no test ran), and its reason names the remedy, on the bundle and in the report. The
    question is decided on it, so its row is no lead's: it is not judged, and says why.
    """
    from threetears.evals.analysis.report.build import build_code_only_report

    profile = _accuracy_unranged()
    bundle = _bundle([], accuracy=([0.8] * 12, [0.9] * 12), profile=profile)
    family = _family(bundle)
    (comparison,) = [c for c in family.comparisons if c.name == "field_accuracy"]
    assert (comparison.verdict, comparison.p_raw, comparison.interval) == ("not_separated", None, None)
    assert comparison.not_separated_reason == UNIFORM_MOVE_NEEDS_RANGE and comparison.untested_reason is None
    assert family.family_size == 1 and family.n_untested == 0

    ranged = _family(_bundle([], accuracy=([0.8] * 12, [0.9] * 12)))
    (on_range,) = [c for c in ranged.comparisons if c.name == "field_accuracy"]
    assert on_range.basis == "bounded" and on_range.not_separated_reason is None

    report = build_code_only_report(bundle, assembled_at="2026-10-06T00:00:00Z")
    table = _table(report, "comparisons")
    (row,) = [row for row in table.values() if row["reading"] == "Field accuracy"]
    assert _text(row["verdict"]) == "not judged (every case changed by the same amount)"
    (strict,) = [
        row["called"] for row in _table(report, "comparison_statistics").values() if row["reading"] == "Field accuracy"
    ]
    assert _text(strict).startswith("No call: ") and "declaring value_range" in _text(strict)


@pytest.mark.parametrize(("threshold", "expected"), [(0.05, "immaterial"), (0.01, "material"), (None, "material")])
def test_a_separated_comparison_carries_the_materiality_of_its_delta(threshold: float | None, expected: str) -> None:
    """The verdict says the arms separated; materiality says whether the separation is worth acting on — the
    host's threshold read by the one predicate every surface uses, so a memo cannot crown a winner on a
    difference the host declared too small to matter."""
    family = _family(_bundle([], accuracy=_ACCURACY, profile=_accuracy_threshold(threshold, ranged=False)))
    (comparison,) = [c for c in family.comparisons if c.name == "field_accuracy"]

    assert comparison.verdict == "improved"
    assert comparison.delta == pytest.approx(0.02, abs=0.005)
    assert comparison.materiality == expected


def test_the_report_and_the_bundle_hold_an_immaterial_verdict_labelled() -> None:
    """Both places that hold a comparison's verdict: the report's contrast table and the bundle's comparison."""
    from threetears.evals.analysis.report.build import build_code_only_report

    # On field_accuracy's range of 0 to 1, read by the bounded test: a quarter better on forty cases, inside a margin of
    # thirty points.
    profile = _accuracy_threshold(0.3)
    wide = ([0.50, 0.52, 0.48, 0.50] * 10, [0.75, 0.77, 0.76, 0.74] * 10)
    bundle = _bundle([], accuracy=wide, cases=40, profile=profile)
    report = build_code_only_report(bundle, assembled_at="2026-10-06T00:00:00Z")
    table = _table(report, "comparisons")
    (row,) = [row for row in table.values() if row["reading"] == "Field accuracy"]

    # A margin on a share is stated in points, as the change it bounds is.
    assert (
        _text(row["verdict"]).startswith("shown better")
        and "immaterial: the observed delta is inside the margin of ±30 pts on Field accuracy, which does not show"
        in _text(row["verdict"])
    )
    assert "materiality threshold" not in _text(row["verdict"]), "the reader's words: the margin they declared"
    (comparison,) = [c for c in _family(bundle).comparisons if c.name == "field_accuracy"]
    assert comparison.materiality == "immaterial"


def test_an_equivalent_row_does_not_carry_the_caveat_that_contradicts_it() -> None:
    """An `equivalent` row's delta is inside the margin too, so it is immaterial; the caveat that an observed delta
    "does not show the true difference is that small" belongs on every other verdict, never on the one that shows it.
    """
    from threetears.evals.analysis.report.build import build_code_only_report

    profile = _accuracy_threshold(0.25)
    bundle = _bundle([], accuracy=_ALIKE, cases=24, profile=profile)
    (comparison,) = [c for c in _family(bundle).comparisons if c.name == "field_accuracy"]
    assert (comparison.verdict, comparison.materiality) == ("equivalent", "immaterial")

    report = build_code_only_report(bundle, assembled_at="2026-10-06T00:00:00Z")
    table = _table(report, "comparisons")
    (row,) = [row for row in table.values() if row["reading"] == "Field accuracy"]

    assert _text(row["verdict"]).endswith("no worse than the margin (margin ±25 pts)")
    assert "does not show" not in _text(row["verdict"])


# --- what a contrast states beside its verdict: interval, effect size, equivalence, the cases it read ---------


def test_a_contrast_carries_its_interval_and_effect_size_at_the_family_level() -> None:
    """Two judged readings and the question's pass rate, one of them called, so every interval is at the level the two
    still standing are read at, 1 − α/2 = 97.5%, from the same paired test as the p (owner ruling, 2026-12-24)."""
    from threetears.evals.analysis.stats import difference_interval

    family = _family(_bundle([CLEAR, NOISE]))
    assert family.interval_level == pytest.approx(1 - 0.05 / 2)
    clear = next(c for c in family.comparisons if c.name == "extraction.d0")
    assert clear.interval == pytest.approx(
        difference_interval([3.0] * 12, [3.0 + d for d in CLEAR], paired=True, confidence=1 - 0.05 / 2)
    )
    assert clear.interval is not None and clear.interval[0] > 0, "a separation this clear excludes zero"
    assert clear.hedges_g == composite_significance([3.0] * 12, [3.0 + d for d in CLEAR], paired=True).hedges_g
    assert "97.5%" in family.disclosure


#: Two arms within a point of each other on each of 24 cases: shown inside a 25-point margin. The test reads
#: ``field_accuracy``'s declared 0-1 range, so no fewer cases could show it: one case in four might have dropped
#: the full range unseen at the margin, and a dozen agreeing cases are needed just to make that unlikely.
_ALIKE = ([0.80, 0.81, 0.79, 0.80] * 6, [0.80, 0.80, 0.80, 0.81] * 6)


@pytest.mark.parametrize(("threshold", "expected"), [(0.25, "equivalent"), (None, "not_separated")])
def test_equivalent_is_claimed_only_by_the_equivalence_test_against_a_declared_margin(
    threshold: float | None, expected: str
) -> None:
    """With no margin a move that does not separate says nothing either way; with one, TOST can show it inside."""
    family = _family(_bundle([], accuracy=_ALIKE, cases=24, profile=_accuracy_threshold(threshold)))
    (comparison,) = [c for c in family.comparisons if c.name == "field_accuracy"]

    assert comparison.verdict == expected
    assert comparison.equivalence_margin == threshold
    assert family.n_equivalence_tests == (1 if threshold else 0)
    if threshold:
        assert comparison.equivalence_p_raw is not None and comparison.equivalence_p_adjusted is not None
        assert comparison.equivalence_p_adjusted < 0.05
        assert (
            comparison.interval is not None and -threshold < comparison.interval[0] < comparison.interval[1] < threshold
        )
    else:
        assert comparison.equivalence_p_raw is None and comparison.equivalence_p_adjusted is None


@pytest.mark.parametrize(("cases", "expected"), [(11, "not_separated"), (12, "equivalent")])
def test_two_arms_alike_on_every_case_are_tested_on_the_measures_range(cases: int, expected: str) -> None:
    """No spread, so no t: the bounded test on the declared 0-1 range decides, and its p joins the Holm family.

    Agreeing cases show equivalence only once they rule out a regression that dropped one case in four by the
    whole range — which leaves ``n`` agreeing cases ``0.75 ** n`` of the time, so no valid test's p is smaller.
    The exact sign-flip reading this replaced said ``2 ** -n`` and claimed equivalence from five cases, which on
    pass/fail data at the margin was false up to three times in four (#693).
    """
    alike = ([0.8] * cases, [0.8] * cases)
    family = _family(_bundle([], accuracy=alike, cases=cases, profile=_accuracy_threshold(0.25)))
    (comparison,) = [c for c in family.comparisons if c.name == "field_accuracy"]

    assert (comparison.test, comparison.p_raw) == ("paired", 1.0)
    assert comparison.equivalence_p_raw == paired_equivalence([0.0] * cases, 0.25, value_range=(0.0, 1.0))[1]
    assert comparison.equivalence_p_raw is not None and comparison.equivalence_p_raw >= 0.75**cases
    assert family.n_equivalence_tests == 1
    assert comparison.verdict == expected


def test_the_means_and_counts_are_over_the_cases_the_test_read_and_the_dropped_ones_are_counted() -> None:
    """The contrast ran nine of the control's twelve cases: the test pairs over nine, and so do its means."""
    accuracy = ([0.5] * 9 + [0.9] * 3, [0.6, 0.62, 0.61, 0.6, 0.63, 0.6, 0.61, 0.62, 0.6] + [0.0] * 3)
    family = _family(_bundle([], accuracy=accuracy, contrast_cases=range(9)))
    (comparison,) = [c for c in family.comparisons if c.name == "field_accuracy"]

    assert comparison.test == "paired"
    assert (comparison.control.n_cases, comparison.contrast.n_cases) == (9, 9)
    assert (comparison.control.n_left_out, comparison.contrast.n_left_out) == (3, 0)
    assert comparison.control.mean == pytest.approx(0.5), "the control's own mean over twelve cases is 0.6"
    assert comparison.delta == pytest.approx(sum(accuracy[1][:9]) / 9 - 0.5)


def test_a_campaign_that_asks_nothing_leaves_out_the_rig_s_own_readings() -> None:
    """With no question, every reading on a merit axis is tested — and judge_ms and cost_usd sit on none.

    A judged A/B once reported "judge_ms … improved on the control": the judge phase's time and the blended
    spend that includes the judge's are what it cost to MEASURE an arm, not anything the arm did.
    """
    comparisons = _bundle([CLEAR], questions=False, apparatus=True).multiple_comparisons
    names = {c.name for family in comparisons.stated_families() for c in family.comparisons}
    assert "extraction.d0" in names
    assert not names & {"judge_ms", "cost_usd", "program_cost", "async_wait_ms"}


def test_the_report_states_each_contrast_s_means_cases_interval_and_effect_size() -> None:
    from threetears.evals.analysis.report.build import build_code_only_report

    profile = _accuracy_threshold(None)
    accuracy = ([0.5] * 9 + [0.9] * 3, [0.6, 0.62, 0.61, 0.6, 0.63, 0.6, 0.61, 0.62, 0.6] + [0.0] * 3)
    bundle = _bundle([], accuracy=accuracy, contrast_cases=range(9), profile=profile)
    report = build_code_only_report(bundle, assembled_at="2026-10-06T00:00:00Z")
    table = _table(report, "comparisons")
    (row,) = [row for row in table.values() if row["reading"] == "Field accuracy"]
    folded = _table(report, "comparison_statistics")
    (stats,) = [row for row in folded.values() if row["reading"] == "Field accuracy"]

    assert row["cases"] == "9 paired; 3 of the control's left out, not run by the other side"
    # A share's mean is on the percent ruler, its interval in points; the level sits once in the column's header.
    assert stats["control_mean"] == pytest.approx(50.0)
    assert isinstance(stats["interval"], str) and stats["interval"].endswith(" pts")
    assert next(column.header for column in folded.columns if column.key == "interval") == "Likely range"
    hedges_g = stats["hedges_g"]
    assert isinstance(hedges_g, float) and hedges_g > 0


# --- what pairing bought (#595) ----------------------------------------------------------------------


def _correlated_accuracy(correlation: float, *, n_cases: int, seed: int) -> tuple[list[float], list[float]]:
    """Per-case field accuracies for a control and a contrast whose case levels correlate at ``correlation``.

    One observation per case with no repeat noise, so the per-case means the comparison pairs ARE the case levels,
    and their true correlation is ``correlation``. Centred at 0.5 with a 0.05 spread, so every value lies well
    inside the measure's declared 0-1 range.
    """
    design = ClusteredDesign(n_cases=n_cases, repeats=1, between_case_sd=0.05, repeat_sd=0.0)
    control, contrast = draw_paired_arms(random.Random(seed), design, effect=0.01, correlation=correlation)
    return [0.5 + case[0] for case in control], [0.5 + case[0] for case in contrast]


class TestWhatPairingBought:
    """A paired comparison reports the arms' per-case correlation over the cases its test read; an unpaired one none."""

    @pytest.mark.parametrize(("correlation", "seed"), [(0.0, 595), (0.5, 596), (0.9, 597)])
    def test_a_known_between_arm_correlation_is_recovered(self, correlation: float, seed: int) -> None:
        """Truth: the case levels correlate at ``correlation``. Over 300 cases r's standard error is at most
        (1 − ρ²)/√300 ≈ 0.058, so the recovered r sits within 0.15 of the truth (about 2.6 SE at ρ = 0)."""
        accuracy = _correlated_accuracy(correlation, n_cases=300, seed=seed)
        family = _family(_bundle([], accuracy=accuracy, cases=300, profile=_accuracy_threshold(None)))
        (comparison,) = [c for c in family.comparisons if c.name == "field_accuracy"]

        assert comparison.test == "paired"
        assert comparison.pairing_correlation is not None
        assert comparison.pairing_correlation.n_cases == comparison.control.n_cases == 300
        assert comparison.pairing_correlation.r == pytest.approx(correlation, abs=0.15)
        assert comparison.pairing_correlation.r == pytest.approx(pairing_correlation(*accuracy))

    def test_it_is_read_over_the_cases_the_test_read_only(self) -> None:
        """The contrast ran nine of twelve cases, each a line of the control's: r is 1 over those nine, and the
        control's other three, which would pull it down, are not read."""
        accuracy = ([0.5, 0.6, 0.7, 0.55, 0.65, 0.52, 0.61, 0.58, 0.66, 0.9, 0.1, 0.9], [0.0] * 12)
        contrast = [0.5 * value + 0.3 for value in accuracy[0][:9]] + [0.0] * 3
        family = _family(_bundle([], accuracy=(accuracy[0], contrast), contrast_cases=range(9)))
        (comparison,) = [c for c in family.comparisons if c.name == "field_accuracy"]

        assert comparison.pairing_correlation is not None
        assert comparison.pairing_correlation.n_cases == 9
        assert comparison.pairing_correlation.r == pytest.approx(1.0)

    def test_an_unpaired_comparison_carries_none(self) -> None:
        (comparison,) = _judged(_family(_bundle([CLEAR], cases=6, unpaired=6)))
        assert comparison.test == "unpaired"
        assert comparison.pairing_correlation is None

    def test_two_paired_cases_carry_none(self) -> None:
        """Two points always lie on a line, so a correlation over two says nothing."""
        accuracy = ([0.5, 0.7, 0.6], [0.55, 0.72, 0.0])
        family = _family(_bundle([], accuracy=accuracy, cases=3, contrast_cases=range(2)))
        (comparison,) = [c for c in family.comparisons if c.name == "field_accuracy"]
        assert comparison.test == "paired"
        assert comparison.pairing_correlation is None

    def test_a_side_with_no_spread_carries_none(self) -> None:
        """Every control case scores 3, so the control does not vary and correlates with nothing."""
        (comparison,) = _judged(_family(_bundle([CLEAR])))
        assert comparison.test == "paired"
        assert comparison.pairing_correlation is None

    def test_the_report_s_comparison_table_shows_it(self) -> None:
        from threetears.evals.analysis.report.build import build_code_only_report

        profile = _accuracy_threshold(None)
        accuracy = _correlated_accuracy(0.8, n_cases=12, seed=598)
        bundle = _bundle([], accuracy=accuracy, profile=profile)
        report = build_code_only_report(bundle, assembled_at="2026-10-11T00:00:00Z")
        table = _table(report, "comparison_statistics")
        (row,) = [row for row in table.values() if row["reading"] == "Field accuracy"]

        assert "Pairing r" in [column.header for column in table.columns]
        assert row["pairing_r"] == pytest.approx(pairing_correlation(*accuracy))


class TestPairingCorrelation:
    def test_perfectly_collinear_samples_read_one_and_opposed_ones_minus_one(self) -> None:
        assert pairing_correlation([1.0, 2.0, 3.0], [2.0, 4.0, 6.0]) == pytest.approx(1.0)
        assert pairing_correlation([1.0, 2.0, 3.0], [3.0, 2.0, 1.0]) == pytest.approx(-1.0)

    def test_fewer_than_three_pairs_or_a_constant_side_read_none(self) -> None:
        assert pairing_correlation([1.0, 2.0], [2.0, 4.0]) is None
        assert pairing_correlation([1.0, 1.0, 1.0], [2.0, 4.0, 5.0]) is None

    def test_samples_of_different_lengths_are_refused(self) -> None:
        with pytest.raises(ValueError, match="case by case"):
            pairing_correlation([1.0, 2.0, 3.0], [1.0, 2.0])
