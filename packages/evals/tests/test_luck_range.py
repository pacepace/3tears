"""How big a difference could be, by the reading luck takes (``threetears.evals.analysis.luck.luck_range``), and when
that reading is withheld (``luck_misled``).

Contracts held here:

- the range is the 5% and 95% points of the means of every subset of the cases, exact against brute force on the grain
  the data comes in, and for values on no step over few cases;
- it holds zero exactly where luck is over 10%, on stepped values near that edge, on costs, and past the cases read one
  by one;
- it depends on no order of the cases, turns over with its sign, and holds the average;
- it covers the true shift about nine times in ten;
- there is none for unpaired arms, under five cases, or where every case moved alike;
- an approximated luck is never rarer than every case falling one way;
- luck is withheld where one arm's values average many fewer trials than the other's, and a stray missing trial never
  does that;
- an analyst's input holds a range wherever it holds luck and the cases moved differently, and a page's own input none.
"""

from __future__ import annotations

import itertools
import random
from fractions import Fraction

import pytest

from packages.evals.tests.fixtures.report_inputs.dataset import kairo_bundle
from threetears.evals import Eval
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.luck import LUCK_EDGE, luck_misled, luck_p, luck_range


def _range(differences: list[float]) -> tuple[float, float] | None:
    return luck_range([0.0] * len(differences), differences, paired=True)


def _luck(differences: list[float]) -> float:
    luck = luck_p([0.0] * len(differences), differences, paired=True)
    assert luck is not None
    return luck


def _by_hand(differences: list[Fraction]) -> tuple[float, float]:
    """The ends read off every subset's mean: the least centre with over 5% of the subsets, the empty one counted, at or
    under it, and the greatest with as many at or over it."""
    subsets = itertools.chain.from_iterable(
        itertools.combinations(differences, size) for size in range(1, len(differences) + 1)
    )
    means = sorted(sum(subset, Fraction(0)) / len(subset) for subset in subsets)
    allowed = Fraction(LUCK_EDGE) * 2 ** len(differences) / 2
    place = next(at for at in range(len(means)) if at + 2 > allowed)
    return float(means[place]), float(means[-1 - place])


def test_on_the_datas_own_grain_it_is_the_subset_means_points_and_agrees_with_luck_about_zero() -> None:
    draw, edges = random.Random(1), 0
    for _ in range(250):
        cases, step = draw.randint(5, 10), draw.choice([6, 3, 1])
        grain = [Fraction(draw.randint(-step, step) + (draw.random() < 0.4), step) for _ in range(cases)]
        if len(set(grain)) == 1:
            continue
        differences = [float(one) for one in grain]
        held, luck = _range(differences), _luck(differences)
        assert held is not None
        assert held == pytest.approx(_by_hand(grain), abs=1e-12), differences
        assert (held[0] <= 0 <= held[1]) is (luck > LUCK_EDGE), (differences, held, luck)
        edges += 0.07 < luck < 0.13
    assert edges > 5, "the draws reach the edge, where the two could part"


def test_values_on_no_step_are_read_over_every_subset_of_few_cases() -> None:
    draw = random.Random(7)
    grain = [Fraction(draw.gauss(0.01, 0.02)) for _ in range(10)]
    assert _range([float(one) for one in grain]) == pytest.approx(_by_hand(grain), abs=1e-12)


@pytest.mark.parametrize("cases", [20, 45, 130], ids=["twenty costs", "forty-five", "past the counted cases"])
def test_past_the_cases_read_one_by_one_it_still_agrees_with_luck_about_zero(cases: int) -> None:
    draw, near = random.Random(cases), 0
    for _ in range(12):
        differences = [draw.gauss(0.37 / cases**0.5, 0.2) for _ in range(cases)]
        held, luck = _range(differences), _luck(differences)
        assert held is not None and held[0] <= sum(differences) / cases <= held[1]
        assert (held[0] <= 0 <= held[1]) is (luck > LUCK_EDGE), (held, luck)
        near += 0.02 < luck < 0.4
    assert near, "some draw lands near the edge"


def test_a_cost_under_a_billionth_of_a_dollar_reads_as_the_same_cost_at_any_size() -> None:
    """A step near enough by a fixed amount takes every such cost for none, and its range then runs backwards."""
    control, arm = [0.001, 0.002, 0.001, 0.002, 0.001, 0.002], [0.0014, 0.0025, 0.0013, 0.0024, 0.0015, 0.0023]
    whole = luck_range(control, arm, paired=True)
    tiny = luck_range([one * 1e-6 for one in control], [one * 1e-6 for one in arm], paired=True)
    assert whole is not None and tiny is not None
    assert tiny[0] < tiny[1] and [end * 1e6 for end in tiny] == pytest.approx(list(whole))


def test_neither_the_order_of_the_cases_nor_the_side_read_from_moves_it() -> None:
    draw = random.Random(5)
    control, contrast = [draw.random() for _ in range(24)], [draw.random() for _ in range(24)]
    places = list(range(24))
    draw.shuffle(places)
    held = luck_range(control, contrast, paired=True)
    turned = luck_range(contrast, control, paired=True)

    assert held is not None and turned is not None
    assert luck_range([control[i] for i in places], [contrast[i] for i in places], paired=True) == held
    assert turned == pytest.approx((-held[1], -held[0]), abs=1e-12)


def test_it_covers_a_true_shift_about_nine_times_in_ten() -> None:
    draw, tries, covered = random.Random(3), 400, 0
    for _ in range(tries):
        rates = [draw.uniform(0.15, 0.7) for _ in range(20)]
        control = [sum(draw.random() < rate for _ in range(6)) / 6 for rate in rates]
        contrast = [sum(draw.random() < rate + 0.15 for _ in range(6)) / 6 for rate in rates]
        held = luck_range(control, contrast, paired=True)
        assert held is not None
        covered += held[0] - 1e-12 <= 0.15 <= held[1] + 1e-12
    assert 0.86 * tries <= covered <= 0.95 * tries


def test_there_is_none_where_it_would_say_nothing_or_too_much() -> None:
    assert luck_range([0.0, 1.0], [1.0, 1.0, 0.0], paired=False) is None
    assert _range([0.5, -0.25, 0.25, 0.75]) is None, "over four cases luck is over 10% about any centre"
    assert _range([0.5, -0.25, 0.25, 0.75, 0.1]) is not None, "the control"
    assert _range([0.0] * 20) is None, "no case moved: a range of nothing would read as proof of no difference"
    assert _range([0.05] * 20) is None


def test_an_approximated_luck_is_never_rarer_than_every_case_falling_one_way() -> None:
    draw = random.Random(2)
    differences = [0.0005 + draw.random() * 1e-6 for _ in range(20)]
    assert _luck(differences) == 2.0**-19


@pytest.mark.parametrize(
    ("control", "contrast", "misled"),
    [
        ([6] * 20, [6] * 20, False),
        ([6] * 20, [6] * 18 + [5, 4], False),
        ([6] * 20, [6] * 18 + [2, 1], False),
        ([5] * 20, [4] * 20, False),
        ([4] * 20, [5] * 20, False),
        # Exactly one and a half times as noisy is withheld, as anything past it is.
        ([6] * 20, [6] * 18 + [1, 1], True),
        ([6] * 20, [4] * 20, True),
        ([4] * 20, [6] * 20, True),
        ([3] * 20, [2] * 20, True),
        ([6] * 20, [3] * 20, True),
        ([1] * 20, [6] * 20, True),
        ([6] * 20, [2] * 10 + [6] * 10, True),
    ],
)
def test_luck_is_withheld_only_where_one_arm_averages_many_fewer_trials(
    control: list[int], contrast: list[int], misled: bool
) -> None:
    assert luck_misled(control, contrast) is misled


def test_a_side_with_no_trials_is_refused() -> None:
    with pytest.raises(ValueError, match="each case a trial"):
        luck_misled([6, 0], [6, 6])


def test_an_analysts_input_holds_it_beside_luck_and_a_pages_own_input_does_not() -> None:
    bundle = kairo_bundle()
    held = [contrast for contrast in analyst_input(bundle).contrasts if contrast.luck is not None]

    assert any(contrast.luck_range is not None for contrast in held)
    for contrast in held:
        if contrast.luck_range is not None and contrast.luck is not None:
            low, high = contrast.luck_range
            assert (low <= 0 <= high) is (contrast.luck > LUCK_EDGE), contrast
            assert contrast.delta is not None and low - 1e-9 <= contrast.delta <= high + 1e-9
    assert all(contrast.luck_range is None and contrast.baseline is None for contrast in report_input(bundle).contrasts)


@pytest.mark.parametrize("cases", [1_023, 1_024, 5_000])
def test_a_range_is_read_however_many_cases_there_are(cases: int) -> None:
    """Two to the power of 1,024 is past what a float holds: a comparison of that many cases ended in a traceback once
    every call was paid for."""
    rng = random.Random(1024)
    found = _range([float(rng.random() < 0.6) - float(rng.random() < 0.5) for _ in range(cases)])
    assert found is not None and 0.0 < found[0] < 0.1 < found[1] < 0.2


async def test_a_quick_comparison_of_over_a_thousand_cases_runs_and_prints() -> None:
    async def today(case: dict[str, int]) -> str:
        return "yes" if case["n"] % 3 else "no"

    async def better(case: dict[str, int]) -> str:
        return "yes" if case["n"] % 9 else "no"

    def right(case: dict[str, int], answer: str) -> bool:
        return answer == "yes"

    compared = Eval([{"n": n} for n in range(1_100)], {"today": today, "better": better}, right, k=1, name="many")
    result = await compared.run(store=":memory:")
    assert "switch to better" in str(result)
