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

from threetears.evals.analysis.stats import (
    SIGNIFICANCE_ALPHA,
    DirectionBet,
    bounded_difference_interval,
    direction_bet,
)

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


def test_the_interval_leaves_out_zero_exactly_where_the_evidence_ever_reached_the_bar() -> None:
    """Read after every case, for one candidate and for three: a decision never stands beside an interval that reaches
    zero, an interval that leaves zero out is never beside no decision, and no case added ever widens it."""
    rng = random.Random("no contradiction")
    decisions = returned = 0
    for _ in range(60):
        repeats = rng.choice([1, 3, 6])
        rates = rng.choice([(0.6, 0.36), (0.5, 0.5), (0.1, 0.9), (0.9, 0.66)])
        whole = [[sum(rng.random() < rate for _ in range(repeats)) / repeats for _ in range(20)] for rate in rates]
        for bar in (_BAR, 3 * _BAR):
            before = (-1.0, 1.0)
            for count in range(2, 21):
                bet = direction_bet(whole[0][:count], whole[1][:count])
                interval, decided = bet.interval(bar), bet.decided_at(bar)
                assert interval is not None
                low, high = interval
                assert low >= before[0] - 1e-6 and high <= before[1] + 1e-6
                before = interval
                if decided is None:
                    assert low <= 0 <= high
                    continue
                decisions += decided[0] == count
                returned += max(bet.evidence) < bar
                assert low > 0 if decided[1] else high < 0
    assert decisions >= 30 and returned >= 5


def test_a_gap_is_ruled_out_only_where_both_bets_rule_it_out() -> None:
    """The bet on which way each case falls reads one shift, alike on every case, so turned around it understates a drop
    from a rate near the top, where a case can only fall. Each end is the wider of its own and the mixture bet's."""
    fell = [0.0] * 17 + [-1.0] * 3
    drawn = _bet(fell).interval(_BAR)
    alone = bounded_difference_interval(
        [max(0.0, -gap) for gap in fell], [0.0] * 20, paired=True, value_range=(0.0, 1.0), mixture=True
    )
    assert drawn is not None and alone is not None
    assert drawn[0] <= alone[0] + 1e-6 and drawn[1] >= alone[1] - 1e-6
    # Where that bet has called a drop and the mixture bet has not yet, its own end stands, and the other end is the wider.
    called = [-1.0] * 6
    drawn = _bet(called).interval(_BAR)
    alone = bounded_difference_interval([1.0] * 6, [0.0] * 6, paired=True, value_range=(0.0, 1.0), mixture=True)
    assert drawn is not None and alone is not None and alone[1] >= 0 > drawn[1] and drawn[0] == -1.0


def test_no_gap_is_left_where_the_earlier_cases_and_the_later_ones_show_opposite_changes() -> None:
    for way in (1.0, -1.0):
        bet = _bet([way] * 8 + [-way] * 40)
        assert max(bet.up) >= _BAR and max(bet.down) >= _BAR
        assert bet.interval(_BAR) is None


def test_an_interval_is_drawn_where_every_case_moved_by_the_same_amount() -> None:
    """There is no spread to turn this bet around on, and the mixture bet needs none: eight cases that all rose leave a
    true gap of a sixth of the range open, and eight that all tied one of near half of it either way."""
    rose, tied = _bet([1.0] * 8).interval(_BAR), _bet([0.0] * 8).interval(_BAR)
    assert rose is not None and tied is not None
    assert 0.1 < rose[0] < 0.17 and rose[1] == 1.0
    assert tied[0] == pytest.approx(-tied[1]) and 0.4 < tied[1] < 0.5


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
