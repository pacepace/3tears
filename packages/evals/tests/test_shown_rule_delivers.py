"""What "shown" promises, and what it finds (owner ruling, 2026-12-24): a campaign whose versions behave alike calls
anything in at most 1 of 20, however many rows it is decided on and however often it was read; and a real drop of 24
points over twenty cases, each run six times, is shown more often than not. A quick comparison keeps the first after
every case, at whatever repeats it runs.

Rates are counted on fixed seeds, a few hundred campaigns a cell, each case's own pass rate drawn about its version's, so
cases differ as real ones do. How often a campaign read whole calls anything is counted through the arithmetic the product
calls its rows by; one test holds that arithmetic to the product, row for row. How often one read again and again as its
results arrive does is counted through the product: every campaign whose own lucks could have anything called is stored
trial by trial and assembled at each read that could call it, and the rest can call nothing.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import replace

import pytest

from threetears.evals.analysis.shown import Call, Row, by_sign_flip, call_rows
from threetears.evals.analysis.significance import read_share
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA, direction_bet

from packages.evals.tests.campaign_moment_support import BEFORE, CONTROL, Launch, campaign_at
from packages.evals.tests.report_shapes_support import ArmTrials, AspectTrials, shape_of

_CASES = 20
_REPEATS = 6

#: The rows a campaign of three candidates on three aspects is decided on.
_ROWS = 9

#: How far one case's own pass rate sits from its version's, as a standard deviation.
_CASE_SPREAD = 0.15

#: The candidates of a stored campaign that behave as the control does.
_OTHERS = ("v3", "v4")

#: Campaigns a cell.
_CAMPAIGNS = 300


def _passes(
    rng: random.Random, rate: float, drop: float, *, repeats: int = _REPEATS, cases: int = _CASES
) -> tuple[list[int], list[int]]:
    """How many of its repeats each case passes, on the control and on an arm ``drop`` below it."""
    control, arm = [], []
    for _ in range(cases):
        own = min(1.0, max(0.0, rate + rng.gauss(0.0, _CASE_SPREAD)))
        lower = max(0.0, own - drop)
        control.append(sum(rng.random() < own for _ in range(repeats)))
        arm.append(sum(rng.random() < lower for _ in range(repeats)))
    return control, arm


def _luck(control: Sequence[int], arm: Sequence[int]) -> float:
    """One row's own luck, over as many trials on every case."""
    trials = [_REPEATS] * len(control)
    sides = [value / _REPEATS for value in control], [value / _REPEATS for value in arm]
    return by_sign_flip(sides, trials=(trials, trials), both_ways=None, lost_open=False, most=SIGNIFICANCE_ALPHA).luck


def _campaign(rng: random.Random, rate: float, drop: float, share: float) -> list[Call]:
    """A campaign of nine rows whose first arm is ``drop`` below the control and whose others behave as it does."""
    return call_rows([Row(_luck(*_passes(rng, rate, drop if row == 0 else 0.0)), share) for row in range(_ROWS)])


@pytest.mark.parametrize("rate", [0.05, 0.5, 0.95])
def test_versions_that_behave_alike_are_called_apart_in_at_most_one_campaign_in_twenty(rate: float) -> None:
    rng = random.Random(f"alike at {rate}")
    wrong = sum(any(call.shown for call in _campaign(rng, rate, 0.0, 1.0)) for _ in range(_CAMPAIGNS))
    assert wrong / _CAMPAIGNS <= SIGNIFICANCE_ALPHA


@pytest.mark.parametrize(
    ("rate", "planned", "at_least"),
    [
        pytest.param(0.60, 1, 0.60, id="60 to 36, one look declared"),
        pytest.param(0.90, 1, 0.85, id="90 to 66, one look declared"),
        pytest.param(0.60, None, 0.50, id="60 to 36, a first look with none planned"),
    ],
)
def test_a_drop_of_24_points_is_shown_among_nine_rows(rate: float, planned: int | None, at_least: float) -> None:
    rng = random.Random(f"a drop from {rate} planned {planned}")
    share = read_share(planned, 1)
    found = sum(_campaign(rng, rate, 0.24, share)[0].shown for _ in range(_CAMPAIGNS))
    assert found / _CAMPAIGNS >= at_least


def test_five_looks_with_none_planned_call_versions_that_behave_alike_apart_in_at_most_one_question_in_twenty() -> None:
    """One row read after every batch of twenty cases, stopped at the first call: a question asked again and again pays
    for each look, so it is not asked its way to an answer."""
    rng = random.Random("read five times")
    questions, wrong = 600, 0
    for _ in range(questions):
        control: list[int] = []
        arm: list[int] = []
        for look in range(1, 6):
            for held, more in zip((control, arm), _passes(rng, 0.5, 0.0), strict=True):
                held.extend(more)
            if call_rows([Row(_luck(control, arm), read_share(None, look))])[0].shown:
                wrong += 1
                break
    assert wrong / questions <= SIGNIFICANCE_ALPHA


@pytest.mark.parametrize("drop", [0.0, 0.4])
def test_a_stored_campaign_is_called_row_for_row_by_the_arithmetic_the_rates_are_counted_on(drop: float) -> None:
    rng = random.Random(f"stored {drop}")
    aspects, lucks = [], {}
    for label in ("billing", "tone", "refunds"):
        control, first = _passes(rng, 0.6, drop)
        # The other candidates wander a trial a case from the control, so each has a luck of its own.
        arms = {name: [min(_REPEATS, max(0, value + rng.choice([-1, 0, 1]))) for value in control] for name in _OTHERS}
        arms = {"production": control, "v2": first, **arms}
        aspects.append(
            AspectTrials(label, [ArmTrials(name, k=_REPEATS, passes=passes) for name, passes in arms.items()])
        )
        lucks.update({(label, name): _luck(control, passes) for name, passes in arms.items() if name != "production"})
    readings = shape_of("rates", aspects, control=True).readings.readings
    assert len(readings) == _ROWS == len(lucks)
    calls = call_rows([Row(lucks[row.aspect, row.arm_label], read_share(None, 1)) for row in readings])
    assert [row.p_holm for row in readings] == pytest.approx([call.figure for call in calls])
    assert [row.reading in ("better", "worse") for row in readings] == [call.shown for call in calls]
    assert any(call.shown for call in calls) == (drop > 0.0)


#: One aspect's two versions, as how many of its repeats each case passes.
_Sides = tuple[list[int], list[int]]


def _shown(lucks: Sequence[float], share: float, absent: int = 0) -> bool:
    """Whether a campaign holding these rows calls any, ``absent`` more counted at a luck of 1."""
    return any(call.shown for call in call_rows([Row(luck, share) for luck in [*lucks, *([1.0] * absent)]]))


def _stored(label: str, sides: _Sides, at: float = 0.0) -> list[Launch]:
    """One aspect's two versions, launched together."""
    control, arm = sides
    return [Launch(CONTROL, control, label, at, k=_REPEATS), Launch("v2", arm, label, at, k=_REPEATS)]


def test_five_declared_aspects_read_as_each_arrives_call_something_in_at_most_one_campaign_in_twenty() -> None:
    """Were only the aspects holding results counted, the first to finish would be read as the only one asked. Whatever is
    called on the way is still called at the end."""
    rng = random.Random("five aspects, one at a time")
    aspects = {f"aspect {n}": BEFORE for n in range(1, 6)}
    finished_alone = wrong = 0
    for _ in range(_CAMPAIGNS):
        sides = {label: _passes(rng, 0.5, 0.0) for label in aspects}
        lucks = [_luck(*held) for held in sides.values()]
        reads = [read for read in range(1, len(lucks) + 1) if _shown(lucks[:read], 1.0)]
        if not reads:
            continue  # a family no smaller calls nothing either
        finished_alone += 1
        arriving = [one for n, (label, held) in enumerate(sides.items()) for one in _stored(label, held, 100.0 * n)]
        called = [
            campaign_at(arriving[: 2 * read], aspects=aspects, planned=1).called for read in (reads[0], len(lucks))
        ]
        assert called[0] <= called[1]
        assert bool(called[1]) == _shown(lucks, 1.0)
        wrong += bool(called[1])
    assert wrong / _CAMPAIGNS <= SIGNIFICANCE_ALPHA < finished_alone / _CAMPAIGNS


def test_a_running_launch_read_after_each_case_calls_versions_that_behave_alike_apart_once_in_twenty_at_most() -> None:
    """Read after every case from the sixth, a row whose luck is counted as it runs dips under the line far more often than
    one read once. It is called when its runs have finished, and not before."""
    rng = random.Random("read as it runs")
    as_it_runs = wrong = 0
    for _ in range(_CAMPAIGNS):
        control, arm = _passes(rng, 0.5, 0.0)
        dips = [n for n in range(6, _CASES + 1) if _luck(control[:n], arm[:n]) <= SIGNIFICANCE_ALPHA]
        if not dips:
            continue  # nothing is called of a row whose own luck is over the line
        as_it_runs += 1
        whole = _stored("billing", (control, arm))
        running = [replace(one, status="running", landed=dips[0]) for one in whole]
        assert campaign_at(running, planned=1).called == set()
        called = campaign_at(whole, planned=1).called if dips[-1] == _CASES else set()
        assert bool(called) == (dips[-1] == _CASES)
        wrong += bool(called)
    assert wrong / _CAMPAIGNS <= SIGNIFICANCE_ALPHA < as_it_runs / _CAMPAIGNS


def test_nine_aspects_nobody_declared_ahead_call_something_in_at_most_one_campaign_in_twenty_with_no_plan() -> None:
    """With no plan each joins the family as it arrives, and a first look may spend half of the 5%: at this size nine
    arrivals, each read, call something 4.2% of the time (16,000 campaigns). At sixty cases it is 5.2% (8,000), a limit
    ``docs/open-problems.md`` states. The first campaigns that call anything are
    read through the product too."""
    rng = random.Random("nine arrivals, no plan")
    share, campaigns, wrong, stored = read_share(None, 1), 1000, 0, 0
    for _ in range(campaigns):
        sides = {f"aspect {n}": _passes(rng, 0.5, 0.0) for n in range(1, 10)}
        lucks = [_luck(*held) for held in sides.values()]
        called = next((read for read in range(1, len(lucks) + 1) if _shown(lucks[:read], share)), None)
        wrong += called is not None
        if called is None or called == 1 or stored == 5:
            continue
        stored += 1
        declared = {label: 100.0 * n if n else BEFORE for n, label in enumerate(sides)}
        arriving = [one for label, held in sides.items() for one in _stored(label, held, max(declared[label], 0.0))]
        for read in (called - 1, called):
            moment = campaign_at(arriving[: 2 * read], aspects=dict(list(declared.items())[:read]))
            assert moment.readings.family_size == read
            assert bool(moment.called) == (read == called)
    assert stored == 5 and wrong / campaigns <= SIGNIFICANCE_ALPHA


def _decided_quick(
    rng: random.Random, rate: float, drop: float, arms: int, *, repeats: int = _REPEATS, cases: int = _CASES
) -> list[bool | None]:
    """A quick comparison of ``arms`` candidates read after every case, the first ``drop`` below the control: which way
    each was ever decided, True for better, None where it never was."""
    came_to: list[bool | None] = []
    for arm in range(arms):
        control, candidate = _passes(rng, rate, drop if arm == 0 else 0.0, repeats=repeats, cases=cases)
        bet = direction_bet([value / repeats for value in control], [value / repeats for value in candidate])
        decided = bet.decided_at(arms / SIGNIFICANCE_ALPHA)
        came_to.append(None if decided is None else decided[1])
    return came_to


@pytest.mark.parametrize("arms", [1, 3])
@pytest.mark.parametrize(
    ("rate", "repeats"), [(0.05, 6), (0.5, 6), (0.95, 6), (0.05, 3), (0.5, 3), (0.05, 1), (0.5, 1)]
)
def test_a_quick_comparison_read_after_every_case_decides_on_versions_alike_in_at_most_one_in_twenty(
    rate: float, repeats: int, arms: int
) -> None:
    """However many times each case is run, once and the default three included."""
    rng = random.Random(f"quick, alike at {rate}, {arms} arms, {repeats} repeats")
    campaigns = 1000
    wrong = sum(
        any(way is not None for way in _decided_quick(rng, rate, 0.0, arms, repeats=repeats)) for _ in range(campaigns)
    )
    assert wrong / campaigns <= SIGNIFICANCE_ALPHA


@pytest.mark.parametrize(
    ("repeats", "cases", "at_least"),
    [
        # 73.3% [72.6, 73.9] of 20,000 campaigns. Of three candidates each needs three times the evidence, and the same
        # drop is found in 56.4% [55.7, 57.0], which is recorded and held to no floor.
        (6, 20, 0.65),
        # The rest are floors set under what the bet was counted at, by about three standard errors of a run of this size:
        # 39.3% [38.6, 40.0] at the default repeats, and 17.8% [17.3, 18.3] where each case is run once.
        (3, 20, 0.34),
        (1, 20, 0.14),
        # Run once, it is found by adding cases: 71.9% [70.5, 73.3] of 4,000 campaigns by a hundred. A bet whose stakes
        # are all too big for a case run once stalls there, at 56%.
        (1, 100, 0.65),
    ],
)
def test_a_quick_comparison_finds_a_drop_of_24_points(repeats: int, cases: int, at_least: float) -> None:
    rng = random.Random(f"quick, 60 to 36, {cases} cases of {repeats}")
    campaigns = 600
    found = sum(_decided_quick(rng, 0.6, 0.24, 1, repeats=repeats, cases=cases) == [False] for _ in range(campaigns))
    assert found / campaigns >= at_least


@pytest.mark.parametrize(
    ("rate", "arm", "repeats"),
    [
        (0.60, 0.36, 1),
        (0.60, 0.36, 6),
        # A version that passes nearly everything can only fall, so its cases do not shift alike: an interval that took
        # them to understated a drop from here in up to one comparison in five.
        (0.95, 0.85, 1),
        (0.95, 0.90, 1),
        (1.00, 0.90, 1),
        (1.00, 0.50, 1),
        (0.99, 0.02, 3),
    ],
)
def test_a_quick_interval_read_after_every_case_holds_the_true_gap_in_nineteen_comparisons_of_twenty(
    rate: float, arm: float, repeats: int
) -> None:
    """The interval is what every read so far allows, so one of sixty cases misses where any read up to it did. Where one
    difference holds throughout, the change over all the cases is hardly ever outside it: only there would the page say
    that the cases disagree."""
    rng = random.Random(f"quick interval, {rate} to {arm}, {repeats} repeats")
    comparisons, cases = 300, 60
    missed = parted = 0
    for _ in range(comparisons):
        bet = direction_bet(
            *([sum(rng.random() < at for _ in range(repeats)) / repeats for _ in range(cases)] for at in (rate, arm))
        )
        interval, change = bet.interval(1 / SIGNIFICANCE_ALPHA), sum(bet.lows) / cases
        missed += interval is None or not interval[0] <= arm - rate <= interval[1]
        parted += interval is None or not interval[0] <= change <= interval[1]
    assert missed / comparisons <= SIGNIFICANCE_ALPHA
    assert parted / comparisons <= 0.03
