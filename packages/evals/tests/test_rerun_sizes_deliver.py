"""Every size the package prints delivers what it says, and one reading has one size wherever it is printed.

"Settles it 4 runs in 5: 91 cases" was read off a normal formula by two arms nothing pairs, and the strict test that
reads such a rerun separates them in 17% of runs that size; a floor on a check's own rate was given 139 cases that
showed it held in 55%. The campaign's page said 109 cases of a reading whose report said 203, the first about an even
chance and neither saying which.

Contracts held here (``test_rerun_size.py`` holds the paired reading's size and the level each rerun is read at, and
``test_quick_claims.py`` the quick print's estimate, whose test is read after every case):

- **better or worse over the same cases** is sized for the rule that calls it, the campaign's: at its next look's part
  of the 1 in 20 over every row it is decided on, or, where its plan is spent, a new campaign's one look, and the row
  says which. A rerun of the size calls today's gap in 75% to 85% of simulated reruns. A size said to call it half the
  time does, and none is given under thirty cases, where none would;
- **two arms nothing pairs** are sized for the strict test as it reads them, each arm's rate bounded on its own cases:
  about four reruns in five are called at the size that says so, at one try a case and never fewer at several;
- **a floor on another rate** than the aspect's is sized from the change in that rate, case by case, at the level a
  floor is read at, and delivers likewise;
- **every case alike** says nothing of how far new ones will vary, so no share of reruns is promised at any size: the
  refusal and the page state the fewest cases the strict test could settle it on, and it can on no fewer;
- **a cost floor's count** leaves room for the difference's own luck, so four reruns in five show it held;
- **one reading, one size, one price**: the campaign page's To settle table and the settle keys state one number;
- **the cases a reading rests on** are those both arms ran, never the smaller arm's own count, which a page, a key and
  a step read alike; a reading states them only where the two differ, so a document whose arms ran the same cases
  reads and digests as it did.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Callable
from dataclasses import replace
from functools import cache
from typing import Any, Literal

import pytest

from packages.evals.tests.analyst_support import budget_inputs, shape_bundle
from packages.evals.tests.report_shapes_support import ArmTrials, AspectTrials, Shape, s1_change, shape_of
from packages.evals.tests.simulation_support import SeededDraws
from threetears.evals.analysis import stats
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.campaign_bundle import CampaignBundle, build_campaign_bundle
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.floors import project_sample
from threetears.evals.analysis.luck import paired_luck
from threetears.evals.analysis.report.figure_keys import format_figure, resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.model import TableBlock
from threetears.evals.analysis.report_input import FloorRate, ReportInput
from threetears.evals.analysis.separation import (
    POWER,
    EveryCaseAlike,
    NoSpread,
    cases_to_separate,
    reading_cases_to_settle,
    reading_detectable_gap,
    shown_gap,
)
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.analysis.shown import Row, call_rows
from threetears.evals.analysis.significance import read_share
from threetears.evals.kernel.declaration import RateDrop

#: The share of simulated reruns a four-in-five size may deliver and still be about that, and an even chance's.
_FOUR_IN_FIVE, _EVEN = (0.74, 0.92), (0.38, 0.66)


def _shares(draws: SeededDraws, cases: int, rate: float, tries: int, agree: float) -> list[float]:
    """One arm's cases on one simulated rerun, each the share of its ``tries`` passed. ``agree`` spreads the cases' own
    rates about the arm's, from none (every try independent) to as wide as the rate allows (every try of a case the
    same)."""
    swing = agree * min(rate, 1 - rate)
    passed = []
    for _ in range(cases):
        own = rate + (swing if draws.random() < 0.5 else -swing)
        passed.append(sum(draws.random() < own for _ in range(tries)) / tries)
    return passed


def _delivers(
    seed: int,
    cases: int,
    rates: tuple[float, float],
    line: float,
    level: float,
    *,
    paired: bool,
    tries: int = 1,
    agree: float = 0.0,
) -> float:
    """The share of simulated reruns of ``cases`` cases an arm that the product's own interval reads wholly on the
    truth's side of ``line`` (points of the second rate less the first), over 300 reruns, or 1,000 where they are
    short enough to be cheap: one standard error of four in five is 2.3 points, or 1.3."""
    draws, change, read = SeededDraws(seed), 100 * (rates[1] - rates[0]), 0
    reruns = 1000 if cases < 100 else 300
    for _ in range(reruns):
        control, contrast = (_shares(draws, cases, rate, tries, agree) for rate in rates)
        interval = stats.bounded_difference_interval(
            control, contrast, paired=paired, value_range=(0.0, 1.0), confidence=level
        )
        assert interval is not None
        read += interval[1] < line / 100 if change < line else interval[0] > line / 100
    return read / reruns


# --- two arms nothing pairs ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rates", "line", "level"),
    [
        ((0.50, 0.70), 0.0, 0.95),
        ((0.20, 0.80), 0.0, 1 - 0.05 / 3),  # a large gap over few cases: the least any pair of rates was seen to give
        ((0.95, 0.93), -10.0, 0.95),  # inside a margin: no worse than it
        ((0.90, 0.60), -10.0, 0.975),  # past it: shown worse
    ],
)
def test_a_rerun_of_two_arms_on_cases_of_their_own_is_called_about_as_often_as_said(
    rates: tuple[float, float], line: float, level: float
) -> None:
    """The strict test bounds each arm on its own cases, so it needs far more of them than a plain test of two rates:
    the plain size these rows once printed is called in under two thirds of reruns, and in 17% of the first row's.
    Where a case's tries differ among themselves each case says more, so several tries deliver at least as often."""
    change = 100 * (rates[1] - rates[0])

    def size(power: float) -> int:
        return reading_cases_to_settle(None, change, line, level, sided=2, power=power, rate=100 * rates[0])

    four_in_five, even = size(POWER), size(0.5)
    assert even < four_in_five
    low, high = _FOUR_IN_FIVE
    assert low <= _delivers(20261226, four_in_five, rates, line, level, paired=False) <= high
    for agree in (0.0, 0.5):
        assert _delivers(20261227, four_in_five, rates, line, level, paired=False, tries=3, agree=agree) >= low
    assert _EVEN[0] <= _delivers(20261228, even, rates, line, level, paired=False) <= _EVEN[1]
    plain = cases_to_separate(
        100 * math.sqrt(sum(rate * (1 - rate) for rate in rates)), change - line, level, sided=2, power=POWER
    )
    assert _delivers(20261229, plain, rates, line, level, paired=False) < 0.65


def test_a_size_where_nothing_pairs_the_arms_is_the_same_whichever_arm_it_is_read_from() -> None:
    """The first arm against the second or the second against the first: one pair of rates, one size; and always more
    than the paired size of the same two rates, since a case both arms ran cancels its own difficulty."""
    forward = reading_cases_to_settle(None, 20.0, 0.0, 0.95, sided=2, power=POWER, rate=50.0)
    assert forward == reading_cases_to_settle(None, -20.0, 0.0, 0.95, sided=2, power=POWER, rate=70.0)
    independent = 100 * math.sqrt(0.5 * 0.5 + 0.7 * 0.3)
    assert forward > reading_cases_to_settle(independent, 20.0, 0.0, 0.95, sided=2, power=POWER)


def test_two_arms_nothing_pairs_need_the_rate_the_change_is_from() -> None:
    """With neither a case spread nor a rate there is nothing to plan from, and a gap too small for any plan is refused by
    name. Where the change would carry the second rate past every case passing (the pooled rate and the change it is
    read beside may differ a little), the change is kept and the rate gives way."""
    with pytest.raises(NoSpread, match="neither the spread of one case's change nor the rate it is from is stated"):
        reading_cases_to_settle(None, 20.0, 0.0, 0.95, sided=2, power=POWER)
    kept, given = (reading_cases_to_settle(None, 6.0, 0.0, 0.95, sided=2, power=POWER, rate=r) for r in (95.0, 94.0))
    assert kept == given
    with pytest.raises(NoSpread, match="more than 100,000 cases"):
        reading_cases_to_settle(None, 0.1, 0.0, 0.95, sided=2, power=POWER, rate=50.0)


# --- better or worse, by the test that calls it ----------------------------------------------------------------------

#: The share of simulated reruns a four-in-five size of better or worse may deliver: 75% to 85%, and the simulation's own
#: luck, two standard errors of 600 reruns at four in five.
_CALLED = (0.717, 0.883)


def _asked_apart(
    rates: tuple[float, float], tries: int, *, cases: int = 20, rows: int = 1, looks: Looks | None = None
) -> tuple[ReportInput, str]:
    """An input whose one candidate reading states a known truth, the change from the control and the spread one case's
    change has where each of its ``tries`` falls on its own, in a campaign decided on ``rows`` rows and read as ``looks``
    says; and the prefix of the keys that settle the two arms apart."""
    held = budget_inputs()["s1"]
    aspect = held.aspects[0]
    control = next(arm.id for arm in held.arms if arm.role == "control")
    read = aspect.readings[0]
    assert read.precision is not None
    known = read.model_copy(
        update={
            "change": 100 * (rates[1] - rates[0]),
            "cases": [cases, cases],
            "precision": read.precision.model_copy(
                update={"case_spread": 100 * math.sqrt(sum(rate * (1 - rate) for rate in rates) / tries)}
            ),
        }
    )
    aspects = [aspect.model_copy(update={"readings": [known], "looks": looks})]
    families = [family.model_copy(update={"family_size": rows}) for family in held.contrast_families]
    told = held.model_copy(update={"aspects": aspects, "contrast_families": families})
    return told, f"settle.passed.{aspect.id}.{read.arm}.{control}"


def _shown(seed: int, cases: int, rates: tuple[float, float], tries: int, *, rows: int, share: float) -> float:
    """The share of 600 simulated reads of ``cases`` cases on which the campaign's own rule calls the row, beside
    ``rows`` less one others that claim nothing, where the read may spend ``share`` of the 1 in 20."""
    draws, called = SeededDraws(seed), 0
    others = [Row(1.0, share)] * (rows - 1)
    for _ in range(600):
        control, contrast = (_shares(draws, cases, rate, tries, 0.0) for rate in rates)
        luck = paired_luck((control, contrast), trials=None).p
        assert luck is not None
        called += call_rows([Row(luck, share), *others])[0].shown
    return called / 600


def _number_at(held: ReportInput, key: str) -> float:
    value = resolve(key, held).value
    assert isinstance(value, float)
    return value


@pytest.mark.parametrize(
    ("rates", "tries", "rows", "looks", "halved"),
    [
        # No plan: the next look may spend a sixth of the 1 in 20. Its even-chance size is under 30 cases, so none is given.
        ((0.60, 0.36), 6, 9, None, False),
        ((0.26, 0.16), 6, 3, Looks(planned=3, taken=1), True),  # the second look of three
        ((0.90, 0.80), 3, 1, Looks(planned=2, taken=1), True),
        ((0.60, 0.40), 3, 18, Looks(planned=1, taken=1), True),  # the plan is spent: a new campaign, one look declared
        ((0.70, 0.45), 1, 2, Looks(planned=2, taken=5), True),
    ],
)
def test_a_rerun_of_the_printed_size_calls_todays_gap_four_times_in_five_by_the_rule_that_judges_it(
    rates: tuple[float, float], tries: int, rows: int, looks: Looks | None, halved: bool
) -> None:
    """The printed size is the total its next look reads, or a new campaign's where no look is left, and the campaign's
    rule on that many cases, at that look's part of the 1 in 20 over every row, calls today's gap. Sized for the strict
    test a margin is read by, a gap was called in nearly every such rerun, on up to twice the cases."""
    held, prefix = _asked_apart(rates, tries, rows=rows, looks=looks)
    planned, taken = (None, 1) if looks is None else (looks.planned, looks.taken or 1)
    share = read_share(planned, taken + 1) or read_share(1, 1)
    low, high = _CALLED
    four_in_five = int(_number_at(held, f"{prefix}.cases_needed_80"))
    assert low <= _shown(20261230, four_in_five, rates, tries, rows=rows, share=share) <= high
    if not halved:
        with pytest.raises(UnstatedFigure, match="under 30 cases"):
            resolve(f"{prefix}.cases_needed", held)
        return
    even = int(_number_at(held, f"{prefix}.cases_needed"))
    assert _EVEN[0] <= _shown(20261231, even, rates, tries, rows=rows, share=share) <= _EVEN[1]


@pytest.mark.parametrize(
    ("rates", "tries", "rows"), [((0.95, 0.55), 6, 18), ((0.90, 0.30), 3, 6), ((0.90, 0.20), 1, 6)]
)
def test_a_size_under_twenty_cases_is_not_an_even_chance_in_disguise(
    rates: tuple[float, float], tries: int, rows: int
) -> None:
    """A big gap takes few cases, over which the test's luck moves in wide steps: the size a t test gives was called in
    about half of these reruns, under a line that says four in five. Two cases more call it in at least two of three."""
    held, prefix = _asked_apart(rates, tries, rows=rows, looks=Looks(planned=1, taken=1))
    size = int(_number_at(held, f"{prefix}.cases_needed_80"))
    assert size < 20
    assert _shown(20270215, size, rates, tries, rows=rows, share=1.0) >= 0.66
    assert _shown(20270216, size - 2, rates, tries, rows=rows, share=1.0) < 0.62


@pytest.mark.parametrize(
    ("rates", "tries", "rows"),
    [((0.90, 0.20), 1, 6), ((1.00, 0.80), 1, 1), ((0.90, 0.30), 3, 6), ((0.80, 0.40), 6, 3), ((0.70, 0.30), 2, 1)],
)
def test_no_even_chance_s_size_is_given_where_few_cases_would_make_it_false(
    rates: tuple[float, float], tries: int, rows: int
) -> None:
    """90% against 20% over six rows, each case run once: the 8 cases a t test calls an even chance called it in 7% of
    reruns, and a control that never fails 20 cases later in 20%. Over so few cases the test's luck moves in steps no
    size lands between, so the row states the four-in-five size alone and says why."""
    held, prefix = _asked_apart(rates, tries, rows=rows, looks=Looks(planned=1, taken=1))
    assert _number_at(held, f"{prefix}.cases_needed_80") >= 5
    with pytest.raises(UnstatedFigure, match="under 30 cases .* four times in five"):
        resolve(f"{prefix}.cases_needed", held)


@pytest.mark.parametrize(
    ("rates", "tries", "rows"),
    [((0.90, 0.65), 1, 3), ((1.00, 0.80), 1, 6), ((0.80, 0.50), 1, 9), ((0.70, 0.48), 2, 3), ((0.90, 0.75), 3, 9)],
)
def test_an_even_chance_s_size_is_about_that_wherever_it_is_given(
    rates: tuple[float, float], tries: int, rows: int
) -> None:
    held, prefix = _asked_apart(rates, tries, rows=rows, looks=Looks(planned=1, taken=1))
    size = int(_number_at(held, f"{prefix}.cases_needed"))
    assert 30 <= size <= 70
    assert _EVEN[0] <= _shown(20270215, size, rates, tries, rows=rows, share=1.0) <= _EVEN[1]


def test_a_size_says_which_read_it_is_for() -> None:
    """A campaign that can be read again is told the total for its next look, and one whose plan is spent the size of a
    new campaign with one look declared: more of its own cases would be read at nothing."""
    going, prefix = _asked_apart((0.60, 0.36), 6, rows=9, looks=Looks(planned=3, taken=1))
    spent, _ = _asked_apart((0.60, 0.36), 6, rows=9, looks=Looks(planned=3, taken=3))
    said, anew = (str(resolve(f"{prefix}.basis", held).value) for held in (going, spent))
    assert "this campaign's next look" in said and "that many cases in all" in said and "new campaign" not in said
    assert "a new campaign" in anew and "one look declared" in anew and "next look" not in anew
    assert _number_at(going, f"{prefix}.level") == pytest.approx(1 - 0.05 / 3 / 9)
    assert _number_at(spent, f"{prefix}.level") == pytest.approx(1 - 0.05 / 9)
    assert _number_at(spent, f"{prefix}.cases_needed_80") < _number_at(going, f"{prefix}.cases_needed_80")


def test_a_choice_s_sizes_count_every_pair_on_every_aspect_among_the_rows_it_is_decided_on() -> None:
    """With no control a campaign states no families of contrasts, and every pair of arms on every aspect is a row."""
    choice = analyst_input(shape_bundle("s2"))
    pairs = [pair for aspect in choice.aspects for pair in aspect.pairs]
    assert len(pairs) == 3 and not choice.contrast_families, "the control: three arms, one aspect"
    first, second = pairs[0].arms
    level = _number_at(choice, f"settle.passed.{choice.aspects[0].id}.{first}.{second}.level")
    assert level == pytest.approx(1 - 0.05 / 6 / 3), "the second look of a campaign with no plan"


@pytest.mark.parametrize(("rates", "tries", "rows"), [((0.60, 0.36), 6, 9), ((0.70, 0.45), 3, 1)])
def test_the_gap_a_row_says_today_s_size_shows_is_called_four_times_in_five(
    rates: tuple[float, float], tries: int, rows: int
) -> None:
    """It is this look's reach among every row the campaign is decided on. A plain paired test at 95% was printed in its
    place: with nine rows a gap of the size it named was called in about 40% of runs."""
    cases = 40
    held, prefix = _asked_apart(rates, tries, cases=cases, rows=rows, looks=Looks(planned=1, taken=1))
    gap = _number_at(held, f"{prefix}.detectable_gap") / 100
    # Two rates that gap apart whose cases vary as the reading's do, so the size's own premise holds.
    middle = sum(rates) / 2
    sizes = [(middle + gap / 2, middle - gap / 2)]
    spread = math.sqrt(sum(rate * (1 - rate) for rate in rates))
    assert math.sqrt(sum(rate * (1 - rate) for rate in sizes[0])) == pytest.approx(spread, rel=0.05), "the control"
    low, high = _CALLED
    assert low <= _shown(20270101, cases, sizes[0], tries, rows=rows, share=1.0) <= high


def test_the_fewest_cases_a_call_of_better_or_worse_takes_are_those_its_test_could_make_one_on() -> None:
    """Where every case moved alike no size can be promised, and the refusal states the fewest that could be called:
    the sign-flip on that many cases falling one way is called at the level, and on one fewer is not."""
    for level in (0.95, 1 - 0.05 / 9, 1 - 0.05 / 60):
        with pytest.raises(EveryCaseAlike) as alike:
            reading_cases_to_settle(0.0, -20.0, 0.0, level, sided=2, power=POWER, test="sign_flip")
        for cases, called in ((alike.value.fewest, True), (alike.value.fewest - 1, False)):
            luck = paired_luck(([1.0] * cases, [0.8] * cases), trials=None).p
            assert luck is not None and (luck <= 1 - level) is called, (level, cases)
        assert reading_cases_to_settle(1.0, -90.0, 0.0, level, sided=2, power=POWER, test="sign_flip") >= (
            alike.value.fewest
        ), "a gap however large takes as many"
    with pytest.raises(ValueError, match="calls a change from none, either way"):
        reading_cases_to_settle(25.0, -20.0, -10.0, 0.95, sided=2, power=POWER, test="sign_flip")


# --- a floor on another rate than the aspect's -----------------------------------------------------------------------


def _floor_on_a_check(rates: tuple[float, float], tries: int, margin: float) -> tuple[ReportInput, str]:
    """An input whose floor on one check states a known truth: the two arms' rates on it, the change and the spread one
    case's change has where each of its ``tries`` falls on its own; and the prefix of the floor's keys."""
    held = budget_inputs()["s1"]
    (read,) = [read for read in held.floors if read.arm == "v4" and read.reading is not None]
    known = FloorRate(
        reading=read.reading,
        change=100 * (rates[1] - rates[0]),
        cases=20,
        case_spread=100 * math.sqrt(sum(rate * (1 - rate) for rate in rates) / tries),
    )
    told = read.model_copy(update={"margin": margin, "to_settle": [known]})
    floors = [told if one is read else one for one in held.floors]
    return held.model_copy(update={"floors": floors}), f"settle.floor.{read.aspect}.{read.floor}.{read.arm}"


def _sized_from(held: ReportInput, prefix: str, change: Callable[[FloorRate], list[FloorRate]]) -> ReportInput:
    """The input with the rates the floor under ``prefix`` states a rerun must settle put another way."""
    floors = [
        read.model_copy(update={"to_settle": change(*read.to_settle)})
        if f"settle.floor.{read.aspect}.{read.floor}.{read.arm}" == prefix
        else read
        for read in held.floors
    ]
    return held.model_copy(update={"floors": floors})


@pytest.mark.parametrize(
    ("rates", "tries", "margin"),
    [
        ((0.95, 0.93), 1, 10.0),  # held: it was given 139 cases, which showed it in 55% of reruns
        ((0.97, 0.97), 1, 5.0),
        ((0.90, 0.88), 3, 10.0),
        ((0.90, 0.65), 3, 10.0),  # broken, which a floor reads at the nominal level too
    ],
)
def test_a_rerun_of_a_floor_on_a_check_s_rate_reads_it_about_as_often_as_said(
    rates: tuple[float, float], tries: int, margin: float
) -> None:
    """The product's own paired interval at the floor's level, on the check's rate. The size is for cases that pass or
    fail outright, so it is about right at one try a case; at several, whose shares fall closer together, it can be
    more than is needed, never less."""
    held, prefix = _floor_on_a_check(rates, tries, margin)
    assert resolve(f"{prefix}.level", held).value == pytest.approx(0.95)
    for field, (low, high) in (("cases_needed_two_sided_80", _FOUR_IN_FIVE), ("cases_needed_two_sided", _EVEN)):
        cases = resolve(f"{prefix}.{field}", held).value
        assert isinstance(cases, float)
        delivered = _delivers(20261230, round(cases), rates, -margin, 0.95, paired=True, tries=tries)
        assert low <= delivered <= (high if tries == 1 else 1.0), (field, cases, delivered)


def test_a_floor_on_a_check_only_some_cases_carry_is_sized_as_the_run_that_holds_enough_of_them() -> None:
    """A check read on 10 of a run's 20 cases takes twice the cases: a size is the whole run's."""
    held, prefix = _floor_on_a_check((0.90, 0.88), 1, 10.0)
    key = f"{prefix}.cases_needed_two_sided_80"
    whole = resolve(key, held).value
    assert isinstance(whole, float)
    assert (
        resolve(key, _sized_from(held, prefix, lambda rate: [rate.model_copy(update={"cases": 10})])).value == 2 * whole
    )


def test_a_floor_that_leaves_several_rates_open_is_sized_on_the_one_that_needs_most() -> None:
    """It holds only when each of them does, so the size is the largest of theirs, whichever decided its status; its
    change, its distance and how often a run of today's size reads the other way are the deciding rate's. Where the
    one that needs most is one whose every case read alike, no share of reruns is promised for the floor either."""
    held, prefix = _floor_on_a_check((0.90, 0.88), 1, 10.0)
    key = f"{prefix}.cases_needed_two_sided_80"
    one = resolve(key, held).value
    noisier = {"reading": None, "change": -4.0, "case_spread": 60.0}
    both = _sized_from(held, prefix, lambda rate: [rate, rate.model_copy(update=noisier)])
    other = _sized_from(held, prefix, lambda rate: [rate.model_copy(update=noisier)])
    most = resolve(key, other).value
    assert isinstance(one, float) and isinstance(most, float) and most > one
    assert resolve(key, both).value == most
    for field in ("change", "distance", "wrong_side"):
        assert resolve(f"{prefix}.{field}", both).value == resolve(f"{prefix}.{field}", held).value != 0

    alike = {"change": 0.0, "case_spread": 0.0}
    settled = _sized_from(held, prefix, lambda rate: [rate, rate.model_copy(update=alike)])
    assert resolve(key, settled).value == one, "the fewest that could settle it is under what the other needs"
    steady = {"change": 5.0, "case_spread": 5.0}
    fewer = _sized_from(held, prefix, lambda rate: [rate.model_copy(update=steady), rate.model_copy(update=alike)])
    with pytest.raises(UnstatedFigure, match=r"at least \d+ cases"):
        resolve(key, fewer)


# --- every case alike ------------------------------------------------------------------------------------------------


def _calls(cases: int, change: float, line: float, level: float, *, paired: bool) -> bool:
    """Whether the strict test reads that many cases, every one of which reads alike, on their side of ``line``."""
    control = 1.0 if change <= 0 else 1.0 - change / 100
    arms = [control] * cases, [control + change / 100] * cases
    interval = stats.bounded_difference_interval(*arms, paired=paired, value_range=(0.0, 1.0), confidence=level)
    assert interval is not None
    return interval[1] < line / 100 if change < line else interval[0] > line / 100


@pytest.mark.parametrize("paired", [True, False], ids=["paired", "apart"])
@pytest.mark.parametrize(
    ("change", "line", "level"), [(0.0, -15.0, 0.95), (0.0, -10.0, 0.975), (0.0, -5.0, 0.95), (-100.0, 0.0, 0.95)]
)
def test_the_fewest_cases_a_size_is_refused_with_are_the_fewest_the_strict_test_could_settle(
    change: float, line: float, level: float, paired: bool
) -> None:
    """No share of reruns is promised, at an even chance or at four in five: both are refused alike, naming the count
    at which the strict test calls that many cases that all read alike, and calls no fewer."""
    for sided in (1, 2):
        for power in (0.5, POWER):
            asked: dict[str, Any] = {"sided": sided, "power": power, "rate": None if paired else 100.0}
            with pytest.raises(EveryCaseAlike, match="every case reads alike") as refused:
                reading_cases_to_settle(0.0 if paired else None, change, line, level, **asked)
            fewest = refused.value.fewest
            assert f"at least {fewest} cases, and more where a new one reads apart" in str(refused.value)
            assert _calls(fewest, change, line, level, paired=paired)
            assert not _calls(fewest - 1, change, line, level, paired=paired)


# --- a cost floor ----------------------------------------------------------------------------------------------------


def test_a_cost_floor_s_count_shows_it_held_in_about_four_reruns_of_five() -> None:
    """The interval is a t interval on the cost difference, which needs to lie wholly below zero. Scaled until it only
    just fits, half of reruns show it: their own difference falls either side of the truth."""
    cases, half_width, observed = 12, 1.0, -0.5
    spread = half_width * math.sqrt(cases) / stats.t_critical_two_sided(0.95, cases - 1)
    needed = project_sample(half_width=half_width, cases=cases, margin=0.0, observed=observed).if_observed.cases
    fits = stats.cases_to_clear(half_width, cases, -observed)
    assert fits == 48 and needed == 92

    def shown(size: int) -> float:
        draws, held = SeededDraws(20261231), 0
        for _ in range(1000):
            change = [draws.gauss(observed, spread) for _ in range(size)]
            reach = stats.t_critical_two_sided(0.95, size - 1) * statistics.stdev(change) / math.sqrt(size)
            held += statistics.fmean(change) + reach < 0
        return held / 1000

    assert 0.76 <= shown(needed) <= 0.88
    assert shown(fits) <= 0.60


# --- one reading, one size, one price --------------------------------------------------------------------------------


def _on_a_check() -> Shape:
    """One aspect whose floor names a check: production passes it on 19 cases of 20, the candidate on 18, two of its
    failures on cases production passed."""
    arms = [ArmTrials("production", passing=12, second=19), ArmTrials("v2", passing=14, second=18)]
    floors = (RateDrop(max_points=15.0, reading="reply.cites_policy"),)
    return shape_of("on a check", [AspectTrials("tone", arms, margin=20.0, floors=floors)], control=True)


@pytest.mark.parametrize("build", [s1_change, _on_a_check], ids=["s1", "a floor on a check"])
def test_the_page_s_to_settle_table_and_the_settle_keys_state_one_count_and_one_price(
    build: Callable[[], Shape],
) -> None:
    """The page once projected the cases at which today's, repeated, clear the line: 109 where the key said 203, and
    priced every arm's cases where the key priced the two a rerun runs. A reading whose every case is alike says "at
    least" on the page, and the key's refusal names the same count. A floor on every pass rate is counted by both for
    whichever still open needs most."""
    shape = build()
    held = analyst_input(
        build_campaign_bundle(shape.campaign, list(shape.bundles.values()), arms=shape.arms, readings=shape.readings)
    )
    (settle,) = [block for block in shape.page().blocks if isinstance(block, TableBlock) and block.name == "to_settle"]
    forms, compared = PageForms.of(held), 0
    for row in settle.rows:
        aspect, arm, observed = row["aspect"].text, row["arm"].text, row["observed"].text
        if observed == "none would":
            continue
        prefix = f"settle.margin.{aspect}.{arm}"
        if "floor" in row["shows"].text:
            (floor,) = [read for read in held.floors if (read.aspect, read.arm) == (aspect, arm)]
            prefix = f"settle.floor.{aspect}.{floor.floor}.{arm}"
        counted = re.fullmatch(r"(at least )?([\d,]+) cases, (\$[\d.,]+)", observed)
        assert counted is not None, observed
        least, count, price = counted[1], int(counted[2].replace(",", "")), counted[3]
        compared += 1
        if least:
            with pytest.raises(UnstatedFigure, match=f"at least {count} cases"):
                resolve(f"{prefix}.cases_needed_two_sided_80", held)
            continue
        assert resolve(f"{prefix}.cases_needed_two_sided_80", held).value == count, (aspect, arm)
        assert format_figure(resolve(f"{prefix}.cost_needed_two_sided_80", held), forms=forms) == price
    assert compared, "the control: the table states a count"


# --- the cases a reading rests on ------------------------------------------------------------------------------------


@cache
def _overlapping(control: tuple[int, int], candidate: tuple[int, int]) -> CampaignBundle:
    """Two arms at three tries, each run on the cases from its first to before its second: one campaign's runs, the
    cases outside each arm's range left unrun."""
    shape = shape_of(
        "overlap",
        [
            AspectTrials(
                "answers", [ArmTrials("old", k=3, passing=9, flaky=6), ArmTrials("new", k=3, passing=7, flaky=8)]
            )
        ],
        control=True,
    )
    runs, results = [], {}
    for run, (first, last) in zip(shape.runs, (control, candidate), strict=True):
        cases = run.test_case_ids[first:last]
        runs.append(run.model_copy(update={"test_case_ids": cases}))
        results[run.id] = [result for result in shape.results[run.id] if result.test_case_id in cases]
    return assemble_campaign_bundle(
        replace(shape, runs=runs, results=results).host(), shape.campaign.id, shape.campaign.scope_id
    )


def test_a_reading_rests_on_the_cases_both_arms_ran_not_on_the_smaller_arm_s_own_count() -> None:
    """Fifteen cases an arm, ten of them shared. The change, its interval and its spread read the ten; today's cases,
    the gap a run of today's size could show and a page's missed-gap line once read fifteen, a smaller gap than the
    pairs support."""
    held = analyst_input(_overlapping((0, 15), (5, 20)))
    (aspect,) = held.aspects
    (reading,) = aspect.readings
    assert (list(reading.cases), reading.paired_cases, reading.rests_on()) == ([15, 15], 10, 10)
    assert reading.precision is not None and reading.precision.case_spread is not None
    spread = float(reading.precision.case_spread)
    prefix = f"settle.passed.{aspect.id}.new.old"
    assert resolve(f"{prefix}.cases", held).value == resolve(f"settle.margin.{aspect.id}.new.cases", held).value == 10
    plain, strict = (resolve(f"{prefix}.detectable_gap{which}", held).value for which in ("", "_strict"))
    # What this look calls the campaign's one row at, with no plan of looks: half the 1 in 20.
    assert plain == pytest.approx(shown_gap(spread, 10, 1 - 0.05 / 2, power=POWER))
    # The strict test's reach is at the level a margin is read at, the claim it decides (owner ruling, 2026-12-24), which
    # pays for this look as a call does.
    level = float(reading.within_level or 0)
    assert level == pytest.approx(1 - 0.05 / 2)
    supported, overstated = (reading_detectable_gap(spread, cases, level, power=POWER) for cases in (10, 15))
    assert supported is not None and overstated is not None
    assert strict == pytest.approx(supported) and supported > 1.2 * overstated


def test_arms_that_ran_the_same_cases_state_no_paired_count_so_nothing_stored_moves() -> None:
    """The count is stated only where it is not the smaller arm's own, so a reading over one set of cases is the
    document it was, and one stored before the field reads its cases the same way."""
    whole = _overlapping((0, 15), (0, 15))
    assert "paired_cases" not in whole.to_json() and "paired_cases" in _overlapping((0, 15), (5, 20)).to_json()
    nested = _overlapping((0, 20), (5, 20))
    ((reading,),) = [aspect.readings for aspect in analyst_input(nested).aspects]
    assert (list(reading.cases), reading.paired_cases, reading.rests_on()) == ([20, 15], None, 15)


def test_arms_that_share_too_few_cases_to_pair_are_each_read_and_sized_on_their_own() -> None:
    """One shared case pairs nothing: the reading says so (0), and its size is the unpaired rule's, from the control's
    rate, over the arm with fewer cases."""
    held = analyst_input(_overlapping((0, 10), (9, 19)))
    (aspect,) = held.aspects
    (reading,) = aspect.readings
    assert (reading.paired_cases, reading.rests_on()) == (0, 10)
    board = aspect.scoreboard if aspect.scoreboard is not None else held.scoreboard
    rate = 100 * float(board["old"].passed or 0) / float(board["old"].usable or 1)
    change = float(reading.change)
    sides: tuple[tuple[str, str, float, Literal[1, 2]], ...] = (
        ("settle.margin", "", -10.0, 2),
        ("settle.passed", ".old", 0.0, 2),
    )
    for family, other, line, sided in sides:
        prefix = f"{family}.{aspect.id}.new{other}"
        field = "cases_needed_80" if other else "cases_needed_two_sided_80"
        level = float(str(resolve(f"{prefix}.level", held).value))
        assert resolve(f"{prefix}.cases", held).value == 10
        assert resolve(f"{prefix}.{field}", held).value == reading_cases_to_settle(
            None, change, line, level, sided=sided, power=POWER, rate=rate
        )


# --- stored documents ------------------------------------------------------------------------------------------------


def test_a_row_frozen_with_an_even_chance_s_count_still_loads_and_its_page_states_todays() -> None:
    """A bundle stored by an earlier build holds the count at which today's cases, repeated, cleared the margin. It
    reads back as stored, and the page states the one size every reading has, from the evidence beside it."""
    bundle = shape_bundle("s1")
    stored = bundle.to_dict()
    row = next(one for one in stored["readings"]["readings"] if (one["projection"] or {}).get("if_observed"))
    row["projection"]["if_observed"]["cases"] = 31
    again = CampaignBundle.from_dict(stored)
    kept = [one.projection.if_observed.cases for one in again.readings.readings if one.projection is not None]
    assert 31 in kept
    assert again.fingerprint() == bundle.fingerprint(), (
        "a campaign is named by its evidence, not by what is read off it"
    )
