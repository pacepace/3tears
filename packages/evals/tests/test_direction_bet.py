"""The bet on which way each case falls: what decides a quick comparison's yes/no reading (owner ruling, 2026-12-24).

Its evidence for each side is one figure at every count of cases, fair wherever the two versions behave alike on each
case; the decision, the advice and the interval are all read off it. How often it decides on versions that behave alike,
and how often it finds a real drop, are counted in ``test_shown_rule_delivers.py``.
"""

from __future__ import annotations

import itertools
import math
import random
from collections.abc import Sequence

import pytest

from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA, DirectionBet, direction_bet

#: The evidence a comparison of one candidate is decided at.
_BAR = 1 / SIGNIFICANCE_ALPHA


def _bet(gaps: Sequence[float]) -> DirectionBet:
    """The bet over cases whose arm sits ``gaps`` above the control."""
    return direction_bet([max(0.0, -gap) for gap in gaps], [max(0.0, gap) for gap in gaps])


def _drawn(rng: random.Random, cases: int, repeats: int, control: float, arm: float) -> DirectionBet:
    """The bet over ``cases`` cases of ``repeats`` trials, each arm passing at its own rate."""
    shares = [
        [sum(rng.random() < rate for _ in range(repeats)) / repeats for _ in range(cases)] for rate in (control, arm)
    ]
    return direction_bet(*shares)


def test_the_evidence_is_the_stakes_multiplied_out_for_each_size_and_averaged() -> None:
    rng = random.Random("by hand")
    for _ in range(50):
        gaps = [rng.randint(-6, 6) / 6 for _ in range(rng.randint(2, 20))]
        by_hand = [
            math.fsum(
                math.prod(1 + way * math.tanh(size * gap) for gap in gaps) for size in (0.25, 0.5, 1, 2, 4, 8, 16)
            )
            / 14
            for way in (1, -1)
        ]
        assert _bet(gaps).evidence == pytest.approx(by_hand)


def test_the_evidence_is_worth_half_on_average_whichever_way_each_case_falls() -> None:
    """Versions that behave alike on a case are as likely to differ one way as the other, so over every way the cases
    could have fallen each side's evidence averages the half it started with, after any number of them: it can be read
    after every case, and passes 20 on either side at most once in 20."""
    sizes = (1.0, 1 / 6, 0.5, 5 / 6, 1 / 3, 0.0)
    fallen = [_bet([size * way for size, way in zip(sizes, ways)]) for ways in itertools.product((1, -1), repeat=6)]
    for count in range(len(sizes)):
        for side in ("up", "down"):
            held = [getattr(bet, side)[count] for bet in fallen]
            assert math.fsum(held) / len(held) == pytest.approx(0.5)


def test_six_cases_that_all_rise_decide_and_five_do_not() -> None:
    assert _bet([1.0] * 5).decided_at(_BAR) is None
    decided = _bet([1.0] * 8).decided_at(_BAR)
    assert decided is not None
    cases, upward, evidence = decided
    assert (cases, upward) == (6, True) and evidence == pytest.approx(20.9, abs=0.1)


def test_on_cases_run_once_a_moderate_difference_gains_as_cases_are_added() -> None:
    """Every gap is then a whole case, and a bet that stakes too much of itself on each loses more on the cases that fall
    the other way than it wins: its evidence for a real difference would shrink with every case added."""
    for drop in (0.10, 0.15, 0.24):
        # The mix a drop from 60% gives on average, each outcome in its share of a hundred cases.
        fell, rose = round(100 * 0.6 * (0.4 + drop)), round(100 * (0.6 - drop) * 0.4)
        block = [-1.0] * fell + [1.0] * rose + [0.0] * (100 - fell - rose)
        held = [_bet(block * blocks).evidence[1] for blocks in (1, 2, 4, 8)]
        assert held == sorted(held) and held[-1] >= _BAR, (drop, held)


def test_a_decision_stands_and_its_side_is_the_one_that_carried_it() -> None:
    fell_then_rose = _bet([-1.0] * 6 + [1.0] * 6)
    decided = fell_then_rose.decided_at(_BAR)
    assert decided is not None and decided[:2] == (6, False)
    assert max(fell_then_rose.evidence) < 1 and fell_then_rose.p == pytest.approx(1 / decided[2])


def test_the_interval_leaves_out_zero_exactly_where_the_evidence_now_reaches_the_bar() -> None:
    """Read after every case, for one candidate and for three: a decision is never made beside an interval that reaches
    zero, an interval that leaves zero out is never beside no decision, and it always holds the gap observed."""
    rng = random.Random("no contradiction")
    decisions = 0
    for _ in range(60):
        repeats = rng.choice([1, 3, 6])
        rates = rng.choice([(0.6, 0.36), (0.5, 0.5), (0.1, 0.9), (0.9, 0.66)])
        whole = [[sum(rng.random() < rate for _ in range(repeats)) / repeats for _ in range(20)] for rate in rates]
        for bar in (_BAR, 3 * _BAR):
            for count in range(2, 21):
                control, arm = whole[0][:count], whole[1][:count]
                bet = direction_bet(control, arm)
                interval = bet.interval(bar)
                if interval is None:
                    continue
                low, high = interval
                assert low <= sum(bet.lows) / count <= high
                assert (low > 0) == (bet.evidence[0] >= bar) and (high < 0) == (bet.evidence[1] >= bar)
                decided = bet.decided_at(bar)
                if decided is not None and decided[0] == count:
                    decisions += 1
                    assert low > 0 if decided[1] else high < 0
                if decided is None:
                    assert low <= 0 <= high
    assert decisions >= 30


def test_no_interval_is_drawn_where_every_case_moved_by_the_same_amount() -> None:
    """There is no spread to read one off, and one read off none leaves the true gap out far more often than it states.
    One case that moves differently brings it back."""
    assert _bet([1.0] * 8).interval(_BAR) is None
    assert _bet([0.0] * 8).interval(_BAR) is None
    # A third off by a float's last digit is still a third.
    assert direction_bet([1 / 3, 0.0, 2 / 3], [2 / 3, 1 / 3, 1.0]).interval(_BAR) is None
    interval = _bet([1.0] * 8 + [0.0]).interval(_BAR)
    assert interval is not None and 0 < interval[0] < 8 / 9 < interval[1]


def test_a_trial_nobody_read_counts_against_either_side() -> None:
    """Each side's evidence is over the cases with the trials of unknown pass counted against it, and the interval
    reaches as far as either way of counting them allows."""
    against, for_it = ([0.0] * 8, [1.0] * 7 + [0.0]), ([0.0] * 8, [1.0] * 8)
    bet = direction_bet(*against, highest=for_it)
    assert bet.evidence == (direction_bet(*against).evidence[0], direction_bet(*for_it).evidence[1])
    alone, whole = direction_bet(*against).interval(_BAR), bet.interval(_BAR)
    assert alone is not None and whole is not None
    assert whole[0] == alone[0] and whole[1] == 1.0
    # Counted against it, the arm never reached the bar, whatever the trials that were read would have said alone.
    read = ([0.0] * 6, [1.0] * 6)
    assert direction_bet(*read).decided_at(_BAR) is not None
    assert direction_bet([0.0] * 6, [1.0] * 5 + [0.0], highest=read).decided_at(_BAR) is None


def test_the_advice_stands_once_reached_and_withdraws_while_the_arm_is_no_longer_ahead() -> None:
    wins = [1.0] * 4
    assert [_bet(wins[:count]).advises(3.0) for count in (2, 3, 4)] == [False, True, True]
    assert _bet([*wins, 0.0, 0.0]).advises(3.0)
    assert not _bet([*wins, *[-1.0] * 4]).advises(3.0)
    # Read for a reading where lower is better, the same cases advise the other way.
    assert _bet([-gap for gap in wins]).advises(3.0, upward=False)
    assert not _bet(wins).advises(3.0, upward=False)


def test_thousands_of_agreeing_cases_hold_a_finite_figure() -> None:
    bet = _bet([1.0] * 3000)
    assert math.isfinite(bet.evidence[0]) and bet.p > 0.0


@pytest.mark.parametrize("rates", [(0.6, 0.36), (0.5, 0.5)])
def test_a_longer_reading_is_the_same_bet_read_later(rates: tuple[float, float]) -> None:
    rng = random.Random(f"prefix {rates}")
    whole = _drawn(rng, 20, 3, *rates)
    for count in range(2, 20):
        read = _bet(whole.lows[:count])
        assert read.up == pytest.approx(whole.up[:count]) and read.down == pytest.approx(whole.down[:count])
