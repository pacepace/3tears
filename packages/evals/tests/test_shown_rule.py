"""The rule that calls a campaign's rows, worked by hand (owner ruling, 2026-12-24): better or worse means more than
luck, and at most 1 campaign in 20 whose versions behave alike calls anything, over every row it is decided on and every
look it may have.

A yes/no reading over the same cases is a coin tossed for each case that moved: ``n`` cases rising and none falling is
luck once in ``2 ** (n - 1)``, so the figures here are fractions a reader can check.
"""

from __future__ import annotations

import random

import pytest

from threetears.evals.analysis.luck import Sides
from threetears.evals.analysis.shown import (
    Alone,
    Call,
    Row,
    SideTrials,
    by_its_own_test,
    by_sign_flip,
    call_rows,
    flip_interval,
    lost_trials,
    step_edge,
    tuned_edge,
)
from threetears.evals.analysis.significance import read_share
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA, interval_permits_separation

from packages.evals.tests.report_shapes_support import ArmTrials, AspectTrials, shape_of

_CASES = 20


def _rose(cases: int, *, of: int = _CASES) -> Sides:
    """A control failing every case of ``of`` and an arm passing the first ``cases`` of them."""
    return [0.0] * of, [1.0] * cases + [0.0] * (of - cases)


def _alone(
    sides: Sides,
    *,
    trials: tuple[list[int], list[int]] | None = None,
    both_ways: tuple[Sides, Sides] | None = None,
    lost_open: bool = False,
    most: float = SIGNIFICANCE_ALPHA,
) -> Alone:
    return by_sign_flip(sides, trials=trials, both_ways=both_ways, lost_open=lost_open, most=most)


# --- one row's figure, and the rows together --------------------------------------------------------------------------


def test_a_figure_is_the_luck_over_what_the_look_may_spend_corrected_over_every_row() -> None:
    # Holm: the smallest counts three times, the next twice, the last once, and a figure never falls below one before it.
    assert [call.figure for call in call_rows([Row(0.001, 1.0), Row(0.02, 1.0), Row(0.03, 1.0)])] == pytest.approx(
        [0.003, 0.04, 0.04]
    )
    # A look that may spend half of the 5% doubles each.
    assert [call.figure for call in call_rows([Row(0.001, 0.5), Row(0.02, 0.5), Row(0.03, 0.5)])] == pytest.approx(
        [0.006, 0.08, 0.08]
    )


def test_a_row_is_shown_at_five_in_a_hundred_and_not_past_it() -> None:
    at, past = call_rows([Row(SIGNIFICANCE_ALPHA, 1.0)])[0], call_rows([Row(SIGNIFICANCE_ALPHA * 1.001, 1.0)])[0]
    assert at.shown and not past.shown


def test_two_aspects_at_different_reads_are_each_paid_for_and_called_in_one_family() -> None:
    """One aspect read once and one read twice, neither with a plan: a half and a sixth. The second's luck counts six
    times, and the first's twice, before either is corrected over both."""
    once, twice = read_share(None, 1), read_share(None, 2)
    assert [once, twice] == pytest.approx([1 / 2, 1 / 6])
    first, second = call_rows([Row(0.004, once), Row(0.004, twice)])
    assert [first.figure, second.figure] == pytest.approx([0.016, 0.024])
    assert first.shown and second.shown
    # Each interval is read at what its own look may spend.
    assert [first.edge, second.edge] == pytest.approx([0.05 / 2, 0.05 / 6])
    first, second = call_rows([Row(0.004, once), Row(0.012, twice)])
    assert first.shown and not second.shown and second.figure == pytest.approx(0.072)


def test_what_every_look_may_spend_adds_up_to_no_more_than_the_whole() -> None:
    assert sum(read_share(None, look) for look in range(1, 10_000)) == pytest.approx(1.0, abs=1e-3)
    assert sum(read_share(None, look) for look in range(1, 10_000)) < 1.0
    for planned in range(1, 9):
        assert sum(read_share(planned, look) for look in range(1, 40)) == pytest.approx(1.0)


def test_a_look_past_its_plan_calls_nothing_and_still_counts_against_the_rest() -> None:
    assert read_share(2, 3) == 0.0
    spent, other = call_rows([Row(1e-9, read_share(2, 3)), Row(0.02, 1.0)])
    assert spent == Call(1.0, False, None), "no figure, no call and no interval, however unlikely its gap"
    # Alone the other would read 2%; the spent row is still a row the campaign is decided on.
    assert other.figure == pytest.approx(0.04) and call_rows([Row(0.02, 1.0)])[0].figure == pytest.approx(0.02)


def test_a_row_held_back_stays_in_the_family_and_helps_no_other() -> None:
    held = Row(1.0, 1.0)
    alone, beside = call_rows([Row(0.03, 1.0)])[0], call_rows([Row(0.03, 1.0), held])[0]
    assert alone.shown and not beside.shown and beside.figure == pytest.approx(0.06)


def test_a_test_that_fixes_its_level_in_advance_is_read_at_its_even_share() -> None:
    rows = [Row(0.0001, 0.5), Row(0.0001, 0.5, tuned=True), Row(0.9, 0.5), Row(0.9, 0.5)]
    calls = call_rows(rows)
    assert calls[1].edge == tuned_edge(0.5, 4) == pytest.approx(0.05 / 2 / 4)
    # The others are read at the level Holm stopped at: two rows still standing.
    assert calls[0].edge == step_edge(0.5, rows) == pytest.approx(0.05 / 2 / 2)
    # Its even share is the stricter, so it can withhold a call Holm would make and never the reverse.
    assert calls[1].edge is not None and calls[0].edge is not None and calls[1].edge <= calls[0].edge


def test_a_row_its_even_share_withholds_says_so_by_its_own_figure_and_moves_no_other() -> None:
    """Holm alone would read the second row at 4%, while its interval, at its even share, reaches zero."""
    first, withheld, *others = call_rows([Row(0.001, 1.0), Row(0.02, 1.0, tuned=True), Row(0.03, 1.0)])
    assert withheld.figure == pytest.approx(0.06) and not withheld.shown
    assert withheld.edge is not None and withheld.edge < 0.02
    plain = call_rows([Row(0.001, 1.0), Row(0.02, 1.0), Row(0.03, 1.0)])
    assert [first, *others] == [plain[0], plain[2]]


# --- every reason a row can claim nothing ------------------------------------------------------------------------------


def test_a_row_with_nothing_against_it_brings_its_own_luck() -> None:
    read = _alone(_rose(7))
    assert read.luck == pytest.approx(2 / 2**7) and read.held_back is None


def test_sides_averaging_too_different_numbers_of_trials_on_a_case_claim_nothing() -> None:
    """The coin is fair only where a case's two shares spread alike. One trial against six on every case does not."""
    read = _alone(_rose(12), trials=([6] * _CASES, [1] * _CASES))
    assert (read.luck, read.held_back) == (1.0, "repeats")
    assert _alone(_rose(12), trials=([6] * _CASES, [6] * _CASES)).held_back is None


def test_a_gap_the_trials_nobody_read_could_turn_round_claims_nothing() -> None:
    """At one end of the unread trials the arm is ahead on eight cases, at the other behind on eight."""
    ahead, behind = _rose(8), (_rose(8)[1], _rose(8)[0])
    read = _alone(_rose(8), both_ways=(behind, ahead))
    assert (read.luck, read.held_back) == (1.0, "unread")
    # Where both ends point one way it brings the larger of their lucks: never more than any filling would give.
    milder = _alone(_rose(10), both_ways=(_rose(8), _rose(12)))
    assert milder.luck == pytest.approx(2 / 2**8) and milder.held_back is None


def test_a_gap_the_trials_the_setup_lost_could_close_claims_nothing() -> None:
    read = _alone(_rose(12), lost_open=True)
    assert (read.luck, read.held_back) == (1.0, "lost")
    # A gap luck would give anyway is withheld for its luck, never for the trials lost.
    mild = _alone(_rose(2), lost_open=True)
    assert mild.luck == pytest.approx(1 / 2) and mild.held_back is None


@pytest.mark.parametrize(
    ("control", "arm", "uneven"),
    [
        # Five to none is luck once in 16, counted on both sides; six to none is once in 32.
        ((5, 40), (0, 40), False),
        ((0, 40), (5, 40), False),
        ((6, 40), (0, 40), True),
        ((0, 40), (6, 40), True),
        # Nine each, and one side ran three times the trials: it should have lost three times as many (3.9%).
        ((9, 100), (9, 300), True),
        ((9, 200), (9, 200), False),
    ],
)
def test_a_loss_is_uneven_by_what_each_side_ran_and_whichever_side_lost_more(
    control: tuple[int, int], arm: tuple[int, int], uneven: bool
) -> None:
    """Every control trial failed and every one of the arm's passed, so no lost trial could close the gap: the row is held
    for the losses' split alone."""
    (first, ran), (second, of) = control, arm
    held = lost_trials(SideTrials(0, ran - first, 0, first), SideTrials(of - second, of - second, 0, second))
    assert (held is not None and held.uneven) == uneven and (held is None) == (not uneven)


def test_a_row_on_another_test_is_held_back_the_same_ways() -> None:
    sides = _rose(12)
    assert by_its_own_test(0.001, [sides], lost_open=False, most=0.05) == Alone(0.001, None, None)
    assert by_its_own_test(0.001, [sides], lost_open=True, most=0.05).held_back == "lost"
    turned = by_its_own_test(0.001, [sides, (sides[1], sides[0])], lost_open=False, most=0.05)
    assert (turned.luck, turned.held_back) == (1.0, "unread")


# --- the interval beside a call ----------------------------------------------------------------------------------------


def test_a_row_is_called_exactly_where_its_interval_leaves_out_zero() -> None:
    """Over random campaigns of one to five rows, each at a look of its own: the interval is the row's own test turned
    round at the level Holm stopped at, so neither says what the other denies."""
    rng = random.Random(20261224)
    thirds = [0.0, 1 / 3, 2 / 3, 1.0]
    seen: set[bool] = set()
    for _ in range(150):
        rows, reads = [], []
        for _ in range(rng.choice([1, 2, 3, 5])):
            cases, shift = rng.choice([8, 12, 20]), rng.choice([0.0, 1 / 3, 2 / 3, 1.0])
            control = [rng.choice(thirds) for _ in range(cases)]
            arm = [min(1.0, value + shift) if rng.random() < 0.7 else rng.choice(thirds) for value in control]
            read = _alone((control, arm))
            reads.append(read)
            rows.append(Row(read.luck, rng.choice([1.0, 1 / 2, 1 / 6])))
        for read, call in zip(reads, call_rows(rows), strict=True):
            assert read.paired is not None and call.edge is not None
            interval = flip_interval(read.paired, call.edge)
            if interval is None:
                continue  # every case moved alike: no spread to turn round
            assert interval_permits_separation(interval) == call.shown, (interval, call)
            seen.add(call.shown)
    assert seen == {True, False}


def test_too_few_cases_to_call_anything_leave_every_difference_open() -> None:
    """Five cases all rising is luck once in sixteen, so no five cases can be called and the interval says so."""
    read = _alone(_rose(4, of=5))
    assert read.paired is not None and flip_interval(read.paired, SIGNIFICANCE_ALPHA) == (-1.0, 1.0)


def test_a_gap_every_case_shares_has_no_interval() -> None:
    read = _alone(_rose(_CASES))
    assert read.paired is not None and flip_interval(read.paired, SIGNIFICANCE_ALPHA) is None
    assert call_rows([Row(read.luck, 1.0)])[0].shown


# --- each kind of row, by its own test ---------------------------------------------------------------------------------


def test_each_kind_of_row_in_one_campaign_is_read_by_its_own_test() -> None:
    """One campaign decided on a pass rate and a score over the same cases, and on a pass rate whose two arms share no
    case: the count of luck, the t test, and the test that assumes nothing, corrected as the one family they are."""
    scores = {"production": [3, 4, 2, 3, 4] * 4, "v2": [4, 5, 4, 4, 5] * 4}
    shape = shape_of(
        "kinds",
        [
            AspectTrials(
                "tone",
                [ArmTrials(arm, passes=passes, scores={"answer.clear": scores[arm]}) for arm, passes in _TONE.items()],
                primary=("passed", "answer.clear"),
            ),
            AspectTrials(
                "billing",
                [ArmTrials("production", passing=2), ArmTrials("v2", passing=20, starts=_CASES)],
            ),
        ],
        control=True,
    )
    found = {
        (label, comparison.name): comparison
        for label, bundle in shape.bundles.items()
        for family in bundle.multiple_comparisons.families
        for comparison in family.comparisons
        if comparison.p_raw is not None
    }
    assert {key: comparison.basis for key, comparison in found.items()} == {
        ("tone", "passed"): "sign_flip",
        ("tone", "answer.clear"): "t",
        ("billing", "passed"): "bounded",
    }
    paid = [Row(one.p_raw or 0.0, 1 / 2, tuned=one.basis == "bounded") for one in found.values()]
    assert [comparison.p_adjusted for comparison in found.values()] == pytest.approx(
        [call.figure for call in call_rows(paid)]
    )
    assert {comparison.verdict for comparison in found.values()} == {"improved"}


#: Each arm's passes on tone: production passes four cases of twenty and v2 sixteen.
_TONE = {"production": [1] * 4 + [0] * 16, "v2": [1] * 16 + [0] * 4}
