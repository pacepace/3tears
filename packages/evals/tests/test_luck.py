"""The luck figure: how often two identical arms would differ by at least what was observed.

Contracts held here (``threetears.evals.analysis.stats.luck_p``, and the report input and figure keys that carry it):

- it is the exact paired sign-flip share where the values share a step (a share of a case's trials) at any number of
  cases, and where they share none (a cost) over few cases; past that it stays within a hair of it;
- it depends on no order of the cases, and draws nothing at random;
- identical arms read 5% or less no more than 5% of the time, on graded shares over few cases;
- unpaired arms, and arms with no case, get none; misaligned ones are refused;
- an analyst's report input carries it on every contrast its bundle holds case by case, and carries every exploratory
  contrast, the least likely by luck first; a page's own input carries neither;
- the analyst's ``contrasts_list`` lists the corrected contrasts, then the exploratory ones, each saying which it is and
  each figure reading under the key it is cited by.
"""

from __future__ import annotations

import itertools
import random

import pytest

from packages.evals.tests.fixtures.report_inputs.dataset import kairo_bundle
from threetears.evals.analysis.analyst.facts import contrasts_list
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.report.figure_keys import resolve
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.stats import luck_p


def _by_hand(differences: list[float]) -> float:
    observed = abs(sum(differences)) - 1e-9
    flips = list(itertools.product((1, -1), repeat=len(differences)))
    return sum(abs(sum(s * d for s, d in zip(signs, differences))) >= observed for signs in flips) / len(flips)


@pytest.mark.parametrize(
    "differences",
    [[0.5, -0.25, 0.25, 0.75, 0.0], [1 / 6] * 5 + [-1 / 6], [0.1, 0.2, -0.3, 0.4, 0.5, -0.6, 0.7]],
    ids=["one case level", "sixths", "mixed"],
)
def test_it_is_the_share_of_sign_patterns_at_least_as_far_from_zero(differences: list[float]) -> None:
    luck = luck_p([0.0] * len(differences), differences, paired=True)
    assert luck == pytest.approx(_by_hand(differences), abs=1e-12)


def test_every_case_a_win_reads_two_patterns_in_all() -> None:
    assert luck_p([0.0] * 8, [1.0] * 8, paired=True) == 2 / 2**8


def test_no_move_reads_certain_luck() -> None:
    assert luck_p([0.5, 0.25], [0.5, 0.25], paired=True) == 1.0
    assert luck_p([0.0, 1.0], [1.0, 0.0], paired=True) == 1.0


@pytest.mark.parametrize("step", [6, 3, 7], ids=["sixths", "thirds", "sevenths"])
def test_shares_of_a_cases_trials_are_counted_exactly_past_the_cases_flipped_one_by_one(step: int) -> None:
    draw = random.Random(step)
    differences = [draw.choice([-2, -1, 1, 2, 3]) / step for _ in range(19)]
    luck = luck_p([0.0] * 19, differences, paired=True)
    assert luck == pytest.approx(_by_hand(differences), abs=1e-9)


def test_costs_past_the_cases_flipped_one_by_one_stay_within_a_hair_of_the_exact_share() -> None:
    draw = random.Random(11)
    differences = [draw.gauss(0.004, 0.01) for _ in range(19)]
    luck = luck_p([0.0] * 19, differences, paired=True)
    assert luck == pytest.approx(_by_hand(differences), abs=0.002)


def test_three_hundred_cases_read_quickly_and_as_a_large_sample_does() -> None:
    """Each case one step either way is a coin: at least 165 of 300 on one side, by the binomial, is 9.39037%."""
    luck = luck_p([0.0] * 300, [1.0] * 165 + [-1.0] * 135, paired=True)
    assert luck == pytest.approx(0.0939037, abs=1e-7)


def test_the_order_of_the_cases_moves_nothing() -> None:
    draw = random.Random(5)
    control, contrast = [draw.random() for _ in range(30)], [draw.random() for _ in range(30)]
    places = list(range(30))
    draw.shuffle(places)
    shuffled = luck_p([control[i] for i in places], [contrast[i] for i in places], paired=True)
    assert shuffled == luck_p(control, contrast, paired=True)


def test_identical_arms_read_five_percent_or_less_no_more_often_than_that() -> None:
    draw = random.Random(3)
    tries, seen = 1_000, 0
    for _ in range(tries):
        rates = [draw.choice([0.1, 0.2, 0.3, 0.5, 0.7]) for _ in range(20)]
        one, two = ([sum(draw.random() < rate for _ in range(6)) / 6 for rate in rates] for _ in range(2))
        luck = luck_p(one, two, paired=True)
        assert luck is not None
        seen += luck <= 0.05
    assert 0 < seen <= 0.05 * tries


def test_unpaired_and_empty_arms_get_none_and_misaligned_ones_are_refused() -> None:
    assert luck_p([0.0, 1.0], [1.0, 1.0, 0.0], paired=False) is None
    assert luck_p([], [], paired=True) is None
    with pytest.raises(ValueError, match="must align: 1 control cases against 2"):
        luck_p([0.0], [1.0, 1.0], paired=True)


# --- where a report reads it -------------------------------------------------------------------------------------------


def _with_exploratory() -> CampaignBundle:
    """Kairo round 2 as if it had declared its first two readings primary: the rest read as exploratory."""
    bundle = kairo_bundle()
    aspects = []
    for aspect in bundle.aspects:
        (family, *others) = aspect.multiple_comparisons.families
        kept = family.model_copy(update={"comparisons": family.comparisons[:2]})
        rest = family.model_copy(update={"comparisons": family.comparisons[2:]})
        split = aspect.multiple_comparisons.model_copy(update={"families": [kept, *others], "exploratory": rest})
        aspects.append(aspect.model_copy(update={"multiple_comparisons": split}))
    return bundle.model_copy(update={"aspects": aspects})


def test_an_analysts_input_carries_it_and_a_pages_own_input_does_not() -> None:
    bundle = kairo_bundle()
    counted = analyst_input(bundle).contrasts
    assert counted and any(contrast.luck is not None for contrast in counted)
    assert all(contrast.luck is None or 0.0 < contrast.luck <= 1.0 for contrast in counted)
    plain = report_input(bundle)
    assert all(contrast.luck is None for contrast in plain.contrasts) and plain.exploratory == []
    assert "exploratory" not in plain.model_dump() and "luck" not in plain.model_dump()["contrasts"][0]


def test_exploratory_contrasts_follow_the_corrected_ones_the_least_likely_by_luck_first() -> None:
    held = analyst_input(_with_exploratory())
    assert held.exploratory, "the split leaves readings outside the decision"
    for aspect in {contrast.aspect for contrast in held.exploratory}:
        lucks = [c.luck for c in held.exploratory if c.aspect == aspect]
        known = [luck for luck in lucks if luck is not None]
        assert known == sorted(known) and lucks[: len(known)] == known, "the ones with no figure come last"

    listing = contrasts_list(held, limit=1_000)

    standings = [row.standing for row in listing.contrasts]
    assert standings == ["corrected"] * len(held.contrasts) + ["exploratory"] * len(held.exploratory)
    cited = 0
    for row, contrast in zip(listing.contrasts, [*held.contrasts, *held.exploratory], strict=True):
        for figure in row.figures:
            if figure.key.endswith(".luck"):
                assert resolve(figure.key, held).value == contrast.luck
                cited += 1
    assert cited == sum(c.luck is not None for c in [*held.contrasts, *held.exploratory])
