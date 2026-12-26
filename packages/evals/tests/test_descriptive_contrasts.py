"""A measure with no better direction is compared case by case, described, and decides nothing.

How often an arm calls a tool can be what explains a result that was tested ("it checks facts in 55% of trials against
10%"), so a reader needs its luck like any other gap's. Contracts held here:

- **the bundle** holds each such measure per arm (``MultipleComparisons.descriptive``) and no family, p or fingerprint
  reads it;
- **every paired comparison** holds its values case by case whether or not its reading declares a range, and how many
  observations each value is the mean of;
- **the report input** lists them after the exploratory ones, with luck and in "higher"/"lower" words, and a bundle
  assembled before they were compared states the difference, no luck, and why.
"""

from __future__ import annotations

from packages.evals.tests.fixtures.toyhost.kind import FIELD_COUNT_ERROR
from packages.evals.tests.run_facts_support import ASPECT, CASES, aspect_bundle, campaign_over, result_of, run_of
from threetears.evals.analysis.analyst.facts import contrasts_list
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.bundle.schema import FLOOR_COST_MEASURE, AnalysisContextBundle, evidence_digest
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.report.figure_keys import resolve
from threetears.evals.schema.models import EvalResult, EvalRun

#: The arms: the control and the candidate.
BASE, FAST = "base", "fast"


def _trials() -> list[tuple[EvalRun, list[EvalResult]]]:
    """The candidate reads 3 on every case where the control reads 1; the control ran its first case twice."""
    base, fast = run_of(BASE), run_of(FAST)
    control = [result_of(base, index, host_measures={FIELD_COUNT_ERROR: 1.0}) for index in range(CASES)]
    control.append(result_of(base, 0, id="run-base-again", k_iteration=2, host_measures={FIELD_COUNT_ERROR: 1.0}))
    return [
        (base, control),
        (fast, [result_of(fast, index, host_measures={FIELD_COUNT_ERROR: 3.0}) for index in range(CASES)]),
    ]


def _bundle() -> AnalysisContextBundle:
    return aspect_bundle(_trials())[1]


def test_the_bundle_describes_the_measure_and_no_family_holds_it() -> None:
    comparisons = _bundle().multiple_comparisons
    (held,) = comparisons.descriptive
    assert held.name == FIELD_COUNT_ERROR and held.test == "paired"
    assert held.case_values == ([1.0] * CASES, [3.0] * CASES)
    assert held.case_observations == ([2, *[1] * (CASES - 1)], [1] * CASES)
    tested = [one.name for family in comparisons.stated_families() for one in family.comparisons]
    assert tested and FIELD_COUNT_ERROR not in tested


def test_a_paired_comparison_holds_its_cases_with_no_declared_range() -> None:
    bundle = _bundle()
    held = [one for family in bundle.multiple_comparisons.stated_families() for one in family.comparisons]
    (cost,) = [one for one in held if one.name == FLOOR_COST_MEASURE]
    assert cost.case_values is None and cost.sample == cost.paired_values == ([0.002] * CASES, [0.002] * CASES)
    assert cost.case_observations == ([2, *[1] * (CASES - 1)], [1] * CASES)
    (ranged, *_) = [one for one in held if one.case_values is not None]
    assert ranged.paired_values is None and ranged.sample == ranged.case_values
    (floor,) = [one for one in bundle.floor_contrasts if one.name == FLOOR_COST_MEASURE]
    assert floor.case_observations == cost.case_observations


def _as_before(bundle: AnalysisContextBundle) -> AnalysisContextBundle:
    """The bundle as a build before any of this assembled it."""
    unset = {"paired_values": None, "case_observations": None}
    comparisons = bundle.multiple_comparisons
    (family, leads) = (
        family.model_copy(update={"comparisons": [one.model_copy(update=unset) for one in family.comparisons]})
        for family in comparisons.stated_families()
    )
    floors = [one.model_copy(update={"case_observations": None}) for one in bundle.floor_contrasts]
    without = comparisons.model_copy(update={"families": [family], "exploratory": leads, "descriptive": []})
    return bundle.model_copy(update={"multiple_comparisons": without, "floor_contrasts": floors})


def test_holding_them_moves_no_fingerprint() -> None:
    now = _bundle()
    before = _as_before(now)
    for name in ("paired_values", "case_observations", "descriptive"):
        assert f"'{name}'" in str(now.to_dict()) and f"'{name}'" not in str(before.to_dict())
    for like in (None, "v2:"):
        assert evidence_digest(now.to_dict(), like=like) == evidence_digest(before.to_dict(), like=like)


def test_the_analyst_reads_it_last_with_its_luck_and_no_better_direction() -> None:
    held = analyst_input(campaign_over(_trials()))
    (contrast,) = held.descriptive
    assert (contrast.verdict, contrast.delta, contrast.luck) == ("untested", 2.0, 2 / 2**CASES)
    assert contrast.reason is not None and "never tested" in contrast.reason
    assert contrast not in held.contrasts and contrast not in held.exploratory
    stem = f"aspects.{ASPECT}.contrast.{FAST}.{FIELD_COUNT_ERROR}"
    assert resolve(f"{stem}.luck", held).value == contrast.luck
    # The campaign is not decided on it, so it has a number and no word (owner ruling, 2026-12-24).
    assert resolve(f"{stem}.verdict", held).value == "a lead"
    listed = contrasts_list(held, limit=1_000).contrasts
    assert listed[-1].standing == "descriptive" and [row.standing for row in listed].count("descriptive") == 1


def test_a_bundle_from_before_states_the_difference_no_luck_and_why() -> None:
    campaign = campaign_over(_trials())
    older = campaign.model_copy(update={"aspects": [_as_before(aspect) for aspect in campaign.aspects]})
    assert isinstance(older, CampaignBundle)
    (contrast,) = analyst_input(older).descriptive
    assert (contrast.arm, contrast.delta, contrast.luck) == (FAST, 2.0, None)
    assert contrast.reason is not None and "case by case are not held" in contrast.reason
