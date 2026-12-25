"""A rate's family contrast is called by how often luck alone would move that many cases, drawn on the interval that
count gives, and carries the bounded interval a margin reads beside it (owner ruling, 2026-12-24).

A rate is a reading whose per-case value is a share on 0 to 1: the overall pass rate, a check's or a goal check's pass
rate, a classifier's accuracy, and a judged dimension scored pass or fail. Two arms on the same cases are compared by
giving each case's difference either sign, a coin's toss, and counting: the p is exact and the interval is the same
count read backwards. The campaign's reading of the pass rate is that contrast. A measure that is no rate keeps its t
interval and its t p.

The change below drops from eight passing cases of twenty to one, one trial per case: seven cases fell and none rose,
which luck does once in sixty-four. Read as the campaign's one row it is called. Over the four rows the campaign says
it is decided on it is not, though the paired t test, corrected, would call it.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``_read_alone``: reading a paired rate by the bounded test (the rule before the ruling), so the lone drop is called
  nothing.
- ``_is_rate``: reading a judged dimension as a rate whatever its scale, so the ordinal one loses its t interval.
- ``reads_as_rate``: dropping the check branch (``is_check``), so a measure declared ``pass_fail`` is drawn on its t
  interval.
- ``_fixed_count_test``: reading a rate's p by the t test, so the drop is called over four rows.

A rate that is not called gives no reason of a withheld separation, on the bundle or in the report's verdict: its
figure is over 5% and its interval reaches zero, one said by the other.
"""

from __future__ import annotations

import pytest

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, ComparisonFamily, FamilyComparison
from threetears.evals.analysis.stats import (
    bounded_difference_interval,
    INTERVAL_LEVEL,
    composite_significance,
    difference_interval,
    holm_adjust,
)
from dataclasses import replace

from threetears.evals.analysis import assemble_context_bundle
from threetears.evals.analysis.report.build import build_code_only_report
from threetears.evals.kernel import CampaignArm
from threetears.evals.kernel.host import MeasureRegistry
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.schema import EvalResult
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.report_shapes_support import CHECKS, ArmTrials, AspectTrials, Shape, shape_of


@pytest.fixture(scope="module")
def drop() -> Shape:
    """A control passing eight cases of twenty and a candidate passing one, one trial per case, on one aspect, decided
    on every reading it carries."""
    return _dropped(("passed", *CHECKS, "production_replicating_cost"))


def _dropped(primary: tuple[str, ...]) -> Shape:
    """Production passing eight cases of twenty and the candidate one, decided on ``primary``."""
    arms = [ArmTrials("production", passing=8), ArmTrials("v2", passing=1)]
    return shape_of("rate drop", [AspectTrials("billing", arms, primary=primary)], control=True)


@pytest.fixture(scope="module")
def judged() -> Shape:
    """Two arms judged on a pass/fail dimension and an ordinal one, with no checks: a rate and a measure that is none."""
    correct = {"production": [1] * 14 + [0] * 6, "v2": [1] * 6 + [0] * 14}
    clear = {"production": [5, 4, 4, 3, 5] * 4, "v2": [3, 2, 4, 2, 3] * 4}
    return shape_of(
        "judged",
        [
            AspectTrials(
                "tone",
                [
                    ArmTrials(arm, scores={"answer.correct": correct[arm], "answer.clear": clear[arm]})
                    for arm in ("production", "v2")
                ],
                checks=False,
                primary=("answer.correct", "answer.clear", "production_replicating_cost"),
            )
        ],
        control=True,
    )


def _family(bundle: AnalysisContextBundle) -> ComparisonFamily:
    (family,) = bundle.multiple_comparisons.families
    return family


def _one(family: ComparisonFamily, reading: str, name: str) -> FamilyComparison:
    (comparison,) = [c for c in family.comparisons if (c.reading, c.name) == (reading, name)]
    return comparison


def _t_interval(comparison: FamilyComparison, level: float) -> tuple[float, float] | None:
    assert comparison.case_values is not None
    return difference_interval(
        *comparison.case_values, paired=comparison.test == "paired", confidence=level, value_range=(0.0, 1.0)
    )


def test_a_rate_contrast_is_drawn_on_the_interval_its_count_of_luck_gives_and_keeps_the_bounded_one_beside_it(
    drop: Shape,
) -> None:
    family = _family(drop.bundles["billing"])
    comparison = _one(family, "trial", "passed")
    assert family.bounded_level is not None and comparison.case_values is not None

    assert (comparison.basis, comparison.interval_basis) == ("sign_flip", "sign_flip")
    # Seven cases of twenty fell and none rose: all heads or all tails, twice in 2 ** 7.
    assert comparison.p_raw == pytest.approx(2 / 2**7)
    control, candidate = comparison.case_values
    observed = sum(candidate) / len(candidate) - sum(control) / len(control)
    assert comparison.interval is not None and comparison.interval[0] < observed < comparison.interval[1]
    # What a margin is read on is the test that assumes nothing, at the level the bundle states for it.
    assert comparison.bounded_interval == bounded_difference_interval(
        control, candidate, paired=True, value_range=(0.0, 1.0), confidence=family.bounded_level
    )


def test_a_lone_rate_is_called_on_a_drop_the_bounded_test_would_not_call() -> None:
    """Owner ruling, 2026-12-24: shown is more than luck, 1 in 20 over the campaign. Seven cases falling and none rising
    is luck once in sixty-four, and a first look with none planned may spend half of the 1 in 20."""
    shape = _dropped(("passed",))
    family = _family(shape.bundles["billing"])
    comparison = _one(family, "trial", "passed")
    assert comparison.verdict == "regressed" and comparison.p_adjusted == pytest.approx(2 / 64)
    assert comparison.interval is not None and comparison.interval[1] < 0.0
    assert comparison.bounded_interval is not None and comparison.bounded_interval[1] < 0.0
    (reading,) = shape.readings.on_aspect("billing")
    assert reading.reading == "worse"


def test_a_rate_the_t_test_separates_and_the_count_of_luck_does_not_is_not_separated(drop: Shape) -> None:
    family = _family(drop.bundles["billing"])
    comparison = _one(family, "trial", "passed")
    assert family.interval_level is not None and comparison.interval is not None

    t = _t_interval(comparison, family.interval_level)
    assert t is not None and t[1] < 0.0, "the t interval excludes zero"
    assert comparison.case_values is not None
    t_p = composite_significance(*comparison.case_values, paired=True)[2]
    assert t_p is not None and t_p * family.family_size < family.alpha, "and the t test's p, corrected, is under α"
    # A sixty-fourth, twice for a first look with none planned, over four rows.
    assert comparison.p_adjusted == pytest.approx(4 * 2 / 64)
    assert comparison.interval[0] < 0.0 <= comparison.interval[1], "and its interval reaches zero"
    assert comparison.verdict == "not_separated"


def test_a_rate_that_is_not_called_gives_no_withheld_separation_s_reason(drop: Shape) -> None:
    bundle = drop.bundles["billing"]
    comparison = _one(_family(bundle), "trial", "passed")
    assert comparison.verdict == "not_separated"
    assert comparison.p_adjusted is not None and comparison.p_adjusted >= _family(bundle).alpha

    assert comparison.not_separated_reason is None, "no separation was withheld: the p did not separate"
    report = build_code_only_report(bundle, assembled_at="2026-10-31T00:00:00Z")
    (verdict,) = [v for v in report.verdicts if v.kind == "contrast" and (v.reading, v.name) == ("trial", "passed")]
    assert verdict.reason_detail is None, "nor does the report's verdict say one was"


def test_every_rate_in_the_family_is_called_by_the_count_of_luck(drop: Shape) -> None:
    family = _family(drop.bundles["billing"])
    rates = [c for c in family.comparisons if c.reading == "trial" or c.name.startswith("goal_state:")]
    assert {c.reading for c in rates} == {"trial", "measure"}, "the pass rate and its checks' pass rates"

    for comparison in rates:
        if comparison.p_adjusted is None:
            continue
        assert comparison.basis == "sign_flip", comparison.name
        assert comparison.interval_basis in ("sign_flip", None), "None where every case read alike"
        assert comparison.verdict not in ("improved", "regressed"), comparison.name


def test_a_reading_is_its_family_contrast_s_and_its_margin_s_interval_nests_inside_the_contrast_s(drop: Shape) -> None:
    """One call, on the contrast and on the campaign's row of it: one figure and one interval. What the row reads its
    margin on is the same bounded test the contrast carries, at the nominal level, so it lies inside it."""
    family = _family(drop.bundles["billing"])
    contrast = _one(family, "trial", "passed")
    (reading,) = drop.readings.on_aspect("billing")
    assert contrast.interval is not None and reading.interval is not None
    assert reading.interval == pytest.approx([100.0 * end for end in contrast.interval])
    assert (reading.confidence, reading.p, reading.p_holm) == (
        family.interval_level,
        contrast.p_raw,
        contrast.p_adjusted,
    )

    assert contrast.bounded_interval is not None and reading.within_interval is not None
    assert family.bounded_level is not None and family.bounded_level > INTERVAL_LEVEL
    low, high = (100.0 * end for end in contrast.bounded_interval)
    assert low <= reading.within_interval[0] <= reading.within_interval[1] <= high


def test_a_judged_dimension_scored_pass_or_fail_is_a_rate_and_an_ordinal_one_keeps_its_t_interval(
    judged: Shape,
) -> None:
    family = _family(judged.bundles["tone"])
    assert family.interval_level is not None
    correct = _one(family, "judged", "answer.correct")
    clear = _one(family, "judged", "answer.clear")

    assert correct.basis == correct.interval_basis == "sign_flip"
    assert clear.basis == "t" and clear.interval is not None
    assert clear.interval == _t_interval_on(clear, family.interval_level, (1.0, 5.0))
    assert clear.interval != clear.bounded_interval


def _t_interval_on(
    comparison: FamilyComparison, level: float, value_range: tuple[float, float]
) -> tuple[float, float] | None:
    assert comparison.case_values is not None
    return difference_interval(
        *comparison.case_values, paired=comparison.test == "paired", confidence=level, value_range=value_range
    )


@pytest.mark.parametrize("shape", ["drop", "judged"])
def test_every_figure_is_holm_s_over_the_raw_p_s_paid_for_and_a_margin_s_is_corrected_apart(
    shape: str, request: pytest.FixtureRequest
) -> None:
    built: Shape = request.getfixturevalue(shape)
    for bundle in built.bundles.values():
        family = _family(bundle)
        tested = [c for c in family.comparisons if c.p_raw is not None]
        assert family.family_size == len(tested)
        # A first look with none planned spends half of the 5%, so each p counts double.
        paid = [min(1.0, 2 * c.p_raw) for c in tested if c.p_raw is not None]
        assert [c.p_adjusted for c in tested] == pytest.approx(holm_adjust(paid))
        inside = [c for c in tested if c.equivalence_p_raw is not None]
        assert [c.equivalence_p_adjusted for c in inside] == pytest.approx(
            holm_adjust([c.equivalence_p_raw for c in inside if c.equivalence_p_raw is not None])
        )
        for comparison in tested:
            if comparison.basis == "t":
                assert comparison.case_values is not None
                assert comparison.p_raw == composite_significance(*comparison.case_values, paired=True)[2]


#: A host measure declared pass/fail on a merit axis: each observation 1 or 0, higher passing.
_PASS_FAIL = MetricDescriptor(
    name="answered_in_full",
    reader_name="Answered in full",
    data_type="numeric",
    family="mechanical",
    transferability_class="mechanical",
    attribution_scope="end_to_end",
    description="Whether the reply answered every part of the question.",
    higher_is_better=True,
    merit_axis="reliability",
    value_range=(0.0, 1.0),
    pass_fail=True,
)

#: Each case's repeats that answered in full, of three: the control mostly, the contrast rarely.
_FULL: dict[str, tuple[int, ...]] = {
    "control-model": (3, 2, 3, 3, 2, 3, 3, 3, 2, 3, 3, 3),
    "contrast-model": (1, 0, 1, 1, 0, 0, 1, 0, 1, 1, 0, 1),
}

#: One repeat a case over twenty: the control answers six in full and the contrast one of them, so the paired t test
#: would separate the two; five falling and none rising is luck once in sixteen, so it is not called.
_FULL_DROP: dict[str, tuple[int, ...]] = {"control-model": (1,) * 6 + (0,) * 14, "contrast-model": (1,) + (0,) * 19}


def _pass_fail_bundle(full: dict[str, tuple[int, ...]], repeats: int, *, margin: float | None) -> AnalysisContextBundle:
    """A control and a contrast, each case run ``repeats`` times and answered in full as often as ``full`` says, each
    result carrying the pass/fail measure, declared with ``margin``."""
    measure = _PASS_FAIL.model_copy(update={"materiality_threshold": margin})
    profile = toyhost_profile()
    profile = replace(
        profile, measures=MeasureRegistry((*TOYHOST_MEASURES, measure), families=profile.measures.families)
    )
    runs = []
    results: dict[str, list[EvalResult]] = {}
    for model, answered in full.items():
        run = make_eval_run(status="completed", candidate_model=model)
        runs.append(run)
        results[run.id] = [
            make_eval_result(
                id=f"{model}-{case}-{k}",
                eval_run_id=run.id,
                scope_id=run.scope_id,
                model=model,
                test_case_id=f"tc-{case:02d}",
                k_iteration=k,
                goal_state_outcomes=[],
                rubric_scores=[],
                cost_usd=None,
                host_measures={"answered_in_full": 1.0 if k <= answered[case] else 0.0},
            )
            for case in range(len(answered))
            for k in range(1, repeats + 1)
        ]
    asked = min(run.created_at for run in runs)
    campaign = make_aspect_campaign(
        label="answers",
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(merit_axes=["reliability"]),
        question="does the contrast answer in full as often?",
        asked_at=asked,
        control=CampaignArm(
            label="control",
            role="control",
            variant_key=fixture_variant_key("control-model"),
            named_at=asked,
            identity_version=IDENTITY_VERSION,
        ),
        scope_id=runs[0].scope_id,
        name="pass fail",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
    )
    return assemble_context_bundle(campaign, storage=ToyhostStorage(runs, results), profile=profile)


@pytest.fixture(scope="module")
def pass_fail() -> AnalysisContextBundle:
    """A control and a contrast over twelve cases at three repeats on the pass/fail measure."""
    return _pass_fail_bundle(_FULL, 3, margin=None)


def test_a_measure_declared_pass_fail_is_a_rate_called_by_the_count_of_luck(pass_fail: AnalysisContextBundle) -> None:
    comparison = _one(_family(pass_fail), "measure", "answered_in_full")

    assert comparison.p_adjusted is not None and comparison.basis == "sign_flip"
    assert comparison.interval is not None and comparison.interval_basis == "sign_flip"


def test_a_rate_with_a_margin_that_is_not_called_reads_not_inside_its_margin() -> None:
    bundle = _pass_fail_bundle(_FULL_DROP, 1, margin=0.1)
    comparison = _one(_family(bundle), "measure", "answered_in_full")
    assert comparison.case_values is not None
    t_p = composite_significance(*comparison.case_values, paired=True)[2]
    assert t_p is not None and t_p < _family(bundle).alpha, "the t test would have separated the drop"
    assert comparison.p_adjusted is not None and comparison.p_adjusted >= _family(bundle).alpha
    assert comparison.equivalence_p_adjusted is not None, "the margin is tested"
    assert comparison.verdict == "not_separated" and comparison.not_separated_reason is None

    report = build_code_only_report(bundle, assembled_at="2026-10-31T00:00:00Z")
    (verdict,) = [v for v in report.verdicts if v.kind == "contrast" and v.name == "answered_in_full"]
    assert verdict.reason == "not_inside_margin"
    assert verdict.reason_detail is None
