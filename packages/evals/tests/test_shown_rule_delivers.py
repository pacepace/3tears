"""What "shown" promises, and what it finds (owner ruling, 2026-12-24): a campaign whose versions behave alike calls
anything in at most 1 of 20, however many rows it is decided on and however often it was read; and a real drop of 24
points over twenty cases, each run six times, is shown more often than not.

Rates are counted on fixed seeds through the arithmetic the product calls a campaign's rows by, a few hundred campaigns a
cell, each case's own pass rate drawn about its version's, so cases differ as real ones do. The last test holds that
arithmetic to the product: whole campaigns, stored trial by trial and assembled, are called row for row as it calls them.
"""

from __future__ import annotations

import random
from collections.abc import Sequence

import pytest

from threetears.evals.analysis.shown import Call, Row, by_sign_flip, call_rows
from threetears.evals.analysis.significance import read_share
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA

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


def _passes(rng: random.Random, rate: float, drop: float) -> tuple[list[int], list[int]]:
    """How many of its repeats each case passes, on the control and on an arm ``drop`` below it."""
    control, arm = [], []
    for _ in range(_CASES):
        own = min(1.0, max(0.0, rate + rng.gauss(0.0, _CASE_SPREAD)))
        lower = max(0.0, own - drop)
        control.append(sum(rng.random() < own for _ in range(_REPEATS)))
        arm.append(sum(rng.random() < lower for _ in range(_REPEATS)))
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
