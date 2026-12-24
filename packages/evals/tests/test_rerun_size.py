"""A rerun's size and its price: the cases at which the test that reads the rerun settles a reading, and what they cost.

A report told its owner to rerun an aspect with 219 cases an arm. Its reading held 20 paired cases, a 10-point drop and
the strict test's interval at 98.3%, which the size read as a standard error and scaled by one over the root of the
cases. The case differences themselves support about 100 for that test, and about 50 for a plain paired test that
would not move the page's verdict.

Contracts held here (``threetears.evals.analysis.separation``, ``threetears.evals.analysis.depth`` and the ``settle.``
keys of ``analysis.report.figure_keys``):

- **the fault**: the interval read as a standard error gives 219, more than twice what the reading's case spread gives;
- **a size keeps its promise**: a rerun of ``cases_needed_80`` cases is called by the strict test, the one that reads
  it, in about four reruns of five, and one of ``cases_needed`` in about half, on simulated pass rates over repeats;
  a plain paired test's size would be called far less often, so it is never the size printed;
- **the strict test has a floor**: however alike the cases read, a small gap takes it dozens of cases;
- **one case's spread is never read below the repeats' noise**, which every trial pins, and is the differences' own
  spread where they are wider or where no case was repeated;
- **the key reads it**: a paired pass-rate row and a margin are sized from the reading's case spread, state today's
  cases and what each size costs (the cases at each arm's measured spend a case), and a reading frozen before it
  carried a case spread is refused its sizes with the remedy, never sized off its interval;
- **what today's run could have shown**: a paired row states the smallest gap a run of today's size usually shows, by
  a plain paired test and by the strict test, and one line for under a pass table says both in plain words;
- **before the money is spent**: a launch estimate plans the trial pass rate too, as the one comparison a question is
  decided on, and leads with that line.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import replace
from statistics import NormalDist

import pytest

from packages.evals.tests.analyst_support import KAIRO, fixture_snapshots, with_case_spreads
from packages.evals.tests.factories import make_eval_result, make_eval_run
from packages.evals.tests.ops_support import ops_fixture
from packages.evals.tests.simulation_support import SeededDraws
from threetears.evals.analysis import stats
from threetears.evals.analysis.analyst.settle import settle_cases
from threetears.evals.analysis.analyst.snapshot import frozen_input
from threetears.evals.analysis.depth import precision
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report.figure_keys import format_figure, render, resolve
from threetears.evals.analysis.report.keys.settle import missed_gap_line
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report_input import Precision, Pricing, ReportInput
from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.kernel import EvalStorage
from threetears.evals.kernel.errors import RefusedInput
from threetears.evals.ops import DetectableEffects
from threetears.evals.schema.models import GoalStateOutcome
from threetears.evals.ops.lenses import detectable_effect_lines, detectable_effects
from threetears.evals.storage import InMemoryDocumentStore
from threetears.evals.analysis.separation import (
    NoSpread,
    bounded_cases_to_separate,
    bounded_detectable_gap,
    cases_to_separate,
    difference_spread,
)

_NORMAL = NormalDist()

#: The bounds one case's change lies in, in points of a pass rate.
_POINTS = (-100.0, 100.0)

#: The reading the report sized: its change in points, the strict interval it stated, the level it stated it at (95%
#: over three aspects), the cases each arm ran, and one case's spread as its trials give it (six repeats a case).
_CHANGE, _INTERVAL, _LEVEL, _CASES, _CASE_SPREAD = -10.0, (-31.59, 17.36), 1 - 0.05 / 3, 20, 24.2


def test_a_strict_interval_read_as_a_standard_error_asked_for_twice_the_cases_its_case_spread_supports() -> None:
    """The fault, by its own arithmetic: the interval's half-width over the normal quantile, times the root of the
    cases, is no spread of one case, and sized so it asks for 219."""
    as_a_standard_error = (_INTERVAL[1] - _INTERVAL[0]) / 2 / _NORMAL.inv_cdf(0.5 + _LEVEL / 2)
    misread = cases_to_separate(as_a_standard_error * math.sqrt(_CASES), _CHANGE, _LEVEL, sided=2, power=0.8)
    assert misread == 219
    needed = bounded_cases_to_separate(_CASE_SPREAD, _CHANGE, 0.0, _LEVEL, value_range=_POINTS, sided=2, power=0.8)
    assert 85 <= needed <= 110, needed
    # A plain paired test at the same spread would need about half as many, and is not what reads the rerun.
    plain = cases_to_separate(_CASE_SPREAD, _CHANGE, 0.95, sided=2, power=0.8)
    assert 40 <= plain <= 55 and needed > 1.5 * plain, (plain, needed)


def _called(draws: SeededDraws, cases: int, rates: tuple[float, float], repeats: int, level: float) -> bool:
    """Whether the strict interval on one simulated rerun excludes no change: each case's share of ``repeats`` trials
    passed, on the control and on the candidate."""
    shares = [[sum(draws.random() < rate for _ in range(repeats)) / repeats for _ in range(cases)] for rate in rates]
    interval = stats.bounded_difference_interval(
        shares[0], shares[1], paired=True, value_range=(0.0, 1.0), confidence=level
    )
    assert interval is not None
    return interval[0] > 0 or interval[1] < 0


@pytest.mark.parametrize(
    ("rates", "repeats", "level"),
    [
        ((0.26, 0.16), 6, 1 - 0.05 / 3),  # the report's own reading
        ((0.26, 0.16), 6, 0.95),
        ((0.60, 0.72), 3, 0.95),
        ((0.26, 0.02), 6, 0.975),  # a large gap, where the test's floor decides the size
        ((0.50, 0.38), 1, 0.95),  # no repeats: a case passes or fails
    ],
)
def test_a_rerun_of_the_printed_size_is_called_by_the_test_that_reads_it_about_as_often_as_said(
    rates: tuple[float, float], repeats: int, level: float
) -> None:
    """Seeded simulation of the real test, 300 reruns a size. The truth is the planning truth: the two rates, and one
    case's spread as binomial repeats give it. The four-in-five size is called in 73% to 90% of reruns and the
    coin-toss size in 40% to 62%; a plain paired test's size, the one this never prints, in under 70%."""
    spread = 100 * math.sqrt(sum(rate * (1 - rate) for rate in rates) / repeats)
    change = 100 * (rates[1] - rates[0])
    draws = SeededDraws(20261224)
    reruns = 300
    shares = {}
    for power in (0.5, 0.8):
        cases = bounded_cases_to_separate(spread, change, 0.0, level, value_range=_POINTS, sided=2, power=power)
        shares[power] = sum(_called(draws, cases, rates, repeats, level) for _ in range(reruns)) / reruns
    assert 0.73 <= shares[0.8] <= 0.90, shares
    assert 0.40 <= shares[0.5] <= 0.62, shares
    plain = cases_to_separate(spread, change, level, sided=2, power=0.8)
    assert sum(_called(draws, plain, rates, repeats, level) for _ in range(reruns)) / reruns < 0.70


def test_the_strict_test_takes_dozens_of_cases_to_call_a_small_gap_however_alike_the_cases_read() -> None:
    """Its stake on one case is capped, so a 10-point gap cannot be called in under about forty cases at 95%: a normal
    interval at a spread of 5 points would ask for four."""
    assert cases_to_separate(5.0, 10.0, 0.95, sided=2, power=0.8) <= 4
    assert bounded_cases_to_separate(5.0, 10.0, 0.0, 0.95, value_range=_POINTS, sided=2, power=0.8) >= 40


def test_a_size_grows_as_the_gap_narrows_the_level_tightens_or_the_share_asked_rises() -> None:
    def size(spread: float = 25.0, change: float = -10.0, level: float = 0.95, power: float = 0.8) -> int:
        return bounded_cases_to_separate(spread, change, 0.0, level, value_range=_POINTS, sided=2, power=power)

    assert size(change=-5.0) > size() > size(change=-20.0)
    assert size(level=0.99) > size() > size(level=0.90)
    assert size(power=0.8) > size(power=0.5)
    assert size(spread=40.0) > size()
    assert size(change=10.0) == size(change=-10.0), "a gain and a drop of one size take the same cases"
    one_sided = bounded_cases_to_separate(25.0, -10.0, 0.0, 0.95, value_range=_POINTS, sided=1, power=0.8)
    assert one_sided < size()


def test_no_size_is_read_on_the_line_with_no_spread_or_past_what_can_be_planned() -> None:
    for spread, change, why in (
        (25.0, 0.0, "exactly on its line"),
        (0.0, -10.0, "every case reads alike"),
        (40.0, 0.01, "more than 100,000 cases"),
    ):
        with pytest.raises(NoSpread, match=why):
            bounded_cases_to_separate(spread, change, 0.0, 0.95, value_range=_POINTS, sided=2, power=0.8)


def test_a_readings_spread_is_its_case_spread_over_the_root_of_its_cases_and_never_its_interval() -> None:
    spread = difference_spread(_CHANGE, _CASE_SPREAD, _LEVEL, (20.0, 20.0))
    assert (spread.mean, spread.per_case, spread.n, spread.basis) == (_CHANGE, _CASE_SPREAD, 20.0, "case_spread")
    assert spread.se == pytest.approx(_CASE_SPREAD / math.sqrt(20))
    uneven = difference_spread(_CHANGE, _CASE_SPREAD, _LEVEL, (20.0, 30.0))
    assert uneven.n == pytest.approx(24.0), "the harmonic mean of the arms' cases"
    with pytest.raises(NoSpread, match="build the report input again"):
        difference_spread(_CHANGE, None, _LEVEL, (20.0, 20.0))
    with pytest.raises(NoSpread, match="no stated level"):
        difference_spread(_CHANGE, _CASE_SPREAD, None, (20.0, 20.0))


# --- one case's spread, as the pipeline states it ----------------------------------------------------------------


def _limits(control: list[float], candidate: list[float], repeats: int | None, *, paired: bool = True) -> float:
    trials = None if repeats is None else ([repeats] * len(control), [repeats] * len(candidate))
    read = precision((control, candidate), trials, keys=("control", "candidate"), interval=(-0.2, 0.2), paired=paired)
    assert read is not None and read.case_spread is not None
    return read.case_spread


def test_one_cases_spread_is_never_read_below_the_noise_its_repeats_show() -> None:
    """Twenty cases at six repeats whose differences happen to be nearly alike: their own spread is a third of the
    noise the trials show (a pass rate near a quarter over six repeats a side), so the spread is the noise's."""
    control = [2 / 6, 1 / 6] * 10
    candidate = [1 / 6, 1 / 6, 2 / 6, 1 / 6] * 5
    observed = 100 * statistics.stdev(b - a for a, b in zip(control, candidate, strict=True))
    within = statistics.fmean(share * (1 - share) * 6 / 5 for share in (*control, *candidate))
    noise = 100 * math.sqrt(within * (1 / 6 + 1 / 6))
    assert observed < 0.6 * noise
    assert _limits(control, candidate, 6) == pytest.approx(noise)


def test_one_cases_spread_is_the_differences_own_where_they_are_wider_than_the_noise_or_nothing_was_repeated() -> None:
    control = [1.0, 0.0] * 10
    candidate = [0.0, 1.0] * 10
    observed = 100 * statistics.stdev(b - a for a, b in zip(control, candidate, strict=True))
    assert _limits(control, candidate, 6) == pytest.approx(observed), "the arms disagree case by case, with no noise"
    mixed = [0.0, 1.0, 1.0, 0.0, 1.0] * 4
    alone = 100 * statistics.stdev(b - a for a, b in zip(control, mixed, strict=True))
    assert _limits(control, mixed, None) == pytest.approx(alone), "no trials a case: the differences' own spread"
    unpaired = 100 * math.sqrt(statistics.variance(control) + statistics.variance(mixed))
    assert _limits(control, mixed, None, paired=False) == pytest.approx(unpaired), "one case a side"


# --- the keys ----------------------------------------------------------------------------------------------------

#: One case's spread of the change the Kairo readings are given, in points.
_SPREAD = 25.0


def _frozen() -> ReportInput:
    """Kairo round 2 as its snapshot froze it, before readings carried a case spread."""
    return frozen_input(fixture_snapshots("s")[KAIRO])


def _pair(held: ReportInput) -> tuple[str, str, str]:
    control = next(arm.id for arm in held.arms if arm.role == "control")
    (aspect,) = [aspect for aspect in held.aspects if aspect.readings]
    return aspect.id, aspect.readings[-1].arm, control


def test_a_paired_pass_rate_row_is_sized_for_the_strict_test_and_says_so() -> None:
    held = with_case_spreads(_frozen(), _SPREAD)
    aspect, candidate, control = _pair(held)
    (reading,) = [r for a in held.aspects if a.id == aspect for r in a.readings if r.arm == candidate]
    prefix = f"settle.passed.{aspect}.{candidate}.{control}"
    level = float(reading.gain_confidence or 0)
    for field, power in (("cases_needed", 0.5), ("cases_needed_80", 0.8)):
        assert resolve(f"{prefix}.{field}", held).value == bounded_cases_to_separate(
            _SPREAD, float(reading.change), 0.0, level, value_range=_POINTS, sided=2, power=power
        )
    basis = str(resolve(f"{prefix}.basis", held).value)
    assert basis.startswith("paired:") and "strict test" in basis and "plain paired test would need fewer" in basis


def test_a_run_is_priced_from_todays_cases_the_cases_needed_and_each_arms_measured_spend() -> None:
    """Today's cases, the cases needed and about what they cost are three keys of one row: the cost is the cases, each
    run as often as today, at each arm's spend on its trials on the aspect (every role's) over the cases it ran."""
    held = with_case_spreads(_frozen(), _SPREAD)
    aspect, candidate, control = _pair(held)
    prefix = f"settle.passed.{aspect}.{candidate}.{control}"
    board = held.scoreboard
    assert resolve(f"{prefix}.cases", held).value == min(board[candidate].cases or 0, board[control].cases or 0)
    a_case = sum(float(board[arm].test_cost_usd or 0) / float(board[arm].cases or 1) for arm in (candidate, control))
    assert a_case > 0
    for size, cost in (("cases_needed", "cost_needed"), ("cases_needed_80", "cost_needed_80")):
        cases = resolve(f"{prefix}.{size}", held).value
        assert isinstance(cases, float)
        priced = resolve(f"{prefix}.{cost}", held)
        assert priced.value == pytest.approx(cases * a_case) and priced.scale == "usd"
        assert format_figure(priced, forms=PageForms.of(held)).startswith("$")
    margin = f"settle.margin.{aspect}.{candidate}"
    two_sided = resolve(f"{margin}.cases_needed_two_sided_80", held).value
    assert isinstance(two_sided, float)
    assert resolve(f"{margin}.cost_needed_two_sided_80", held).value == pytest.approx(two_sided * a_case)
    assert resolve(f"{margin}.cases", held).value == resolve(f"{prefix}.cases", held).value
    (row,) = settle_cases(held, [candidate, control], measure="passed", limit=5).rows
    assert row.cost_needed_80 is not None and row.cost_needed_80.key == f"{prefix}.cost_needed_80"


def test_a_run_is_not_priced_where_an_arms_spend_is_unstated_or_priced_in_part() -> None:
    held = with_case_spreads(_frozen(), _SPREAD)
    aspect, candidate, control = _pair(held)
    key = f"settle.passed.{aspect}.{candidate}.{control}.cost_needed_80"
    for update, why in (
        ({"test_cost_usd": None}, "are not stated"),
        ({"pricing": Pricing(calls=10, priced_calls=7)}, "only some of its calls were priced"),
    ):
        board = dict(held.scoreboard)
        board[candidate] = board[candidate].model_copy(update=update)
        with pytest.raises(UnstatedFigure, match=why):
            resolve(key, held.model_copy(update={"scoreboard": board}))


def test_a_reading_frozen_before_it_carried_a_case_spread_keeps_its_change_and_is_refused_its_sizes() -> None:
    """Never sized off its interval: the row still says what it is and why no size is read, with the remedy."""
    held = _frozen()
    aspect, candidate, control = _pair(held)
    prefix = f"settle.passed.{aspect}.{candidate}.{control}"
    (reading,) = [r for a in held.aspects if a.id == aspect for r in a.readings if r.arm == candidate]
    assert reading.precision is None or reading.precision.case_spread is None, "the control: frozen with none"
    assert resolve(f"{prefix}.difference", held).value == pytest.approx(float(reading.change))
    assert "no size is read" in str(resolve(f"{prefix}.basis", held).value)
    for field in ("cases_needed", "cases_needed_80", "cost_needed_80", "wrong_side"):
        with pytest.raises(UnstatedFigure, match="build the report input again"):
            resolve(f"{prefix}.{field}", held)
    with pytest.raises(RefusedInput, match="build the report input again"):
        settle_cases(held, [candidate, control], measure="passed", limit=5)


# --- what a run of today's size could have shown ---------------------------------------------------------------------


def test_the_gap_a_run_could_show_is_the_size_arithmetic_read_the_other_way() -> None:
    """Twenty cases at the report's spread: the strict test usually calls only gaps past about 37 points at the
    reading's level, where a plain paired test at 95% finds 16; a rerun sized for that gap is the run's own size."""
    strict = bounded_detectable_gap(_CASE_SPREAD, _CASES, _LEVEL, value_range=_POINTS, sided=2, power=0.8)
    assert strict is not None and 33 <= strict <= 41, strict
    plain = stats.paired_detectable_difference(_CASES, _CASE_SPREAD, alpha=0.05)
    assert 15 <= plain <= 17, plain
    back = bounded_cases_to_separate(_CASE_SPREAD, strict, 0.0, _LEVEL, value_range=_POINTS, sided=2, power=0.8)
    assert abs(back - _CASES) <= 1
    more = bounded_detectable_gap(_CASE_SPREAD, 100, _LEVEL, value_range=_POINTS, sided=2, power=0.8)
    assert more is not None and more < strict / 2
    assert bounded_detectable_gap(_CASE_SPREAD, 4, _LEVEL, value_range=_POINTS, sided=2, power=0.8) is None


def test_one_line_under_a_pass_table_says_what_todays_run_could_have_shown() -> None:
    """The line reads the aspect's reading whose cases spread widest: here the one whose arms ran each case three
    times, so it says so."""
    frozen = _frozen()
    aspect, candidate, control = _pair(frozen)
    wider = {candidate: _SPREAD + 5.0}
    held = with_case_spreads(
        frozen.model_copy(
            update={
                "aspects": [
                    one.model_copy(
                        update={
                            "readings": [
                                reading.model_copy(update={"precision": Precision(case_spread=wider[reading.arm])})
                                if reading.arm in wider
                                else reading
                                for reading in one.readings
                            ]
                        }
                    )
                    for one in frozen.aspects
                ]
            }
        ),
        _SPREAD,
    )
    prefix = f"settle.passed.{aspect}.{candidate}.{control}"
    cases = int(float(resolve(f"{prefix}.cases", held).value))  # type: ignore[arg-type]
    assert resolve(f"{prefix}.repeats", held).value == 3
    plain = resolve(f"{prefix}.detectable_gap", held).value
    assert plain == pytest.approx(stats.paired_detectable_difference(cases, _SPREAD + 5.0, alpha=0.05))
    strict = resolve(f"{prefix}.detectable_gap_strict", held).value
    assert isinstance(strict, float) and isinstance(plain, float) and round(strict) > round(plain)
    line = missed_gap_line(held, aspect)
    assert line is not None
    said = render(line, {arm.id: arm.name or arm.id for arm in held.arms}, forms=PageForms.of(held))
    assert said == (
        f"{cases} cases, 3 tries each: gaps under about {round(plain)} points would usually be missed, and the "
        f"stricter test would usually not call one under about {round(strict)}."
    )
    assert missed_gap_line(_frozen(), aspect) is None, "no case spread, no line"
    with pytest.raises(UnstatedFigure, match="paired reading"):
        others = [arm.id for arm in held.arms if arm.role != "control"]
        resolve(f"settle.passed.{aspect}.{others[0]}.{others[1]}.detectable_gap", held)


# --- before the money is spent: what a launch could detect on the pass rate -----------------------------------------

#: The scope and template the launch plans, and the check a trial of it passes or fails on.
_SCOPE, _TEMPLATE, _CHECK = "rerun-size", "tpl-rerun-size", "state.done == true"


def _planned(repeats: int, *, graded: bool = True) -> DetectableEffects:
    """What a launch of 20 cases could detect, planned from one earlier run of 30 cases, each run ``repeats`` times:
    a case's trials pass in a fixed pattern near one in four, so the earlier run's pass rate has repeat noise and
    little else."""
    host = replace(ops_fixture().host.eval_host, storage=EvalStorage(InMemoryDocumentStore()))
    cases = [f"case-{index:02d}" for index in range(30)]
    run = make_eval_run(
        id="run-earlier",
        scope_id=_SCOPE,
        template_id=_TEMPLATE,
        candidate_model="m-0",
        status="completed",
        k_runs=repeats,
        test_case_ids=cases,
    )
    host.storage.save_eval_run(run)
    for index, case in enumerate(cases):
        for repeat in range(1, repeats + 1):
            passed = (index * 7 + repeat * 3) % 4 == 0
            host.storage.save_eval_result(
                make_eval_result(
                    id=f"{case}-{repeat}",
                    eval_run_id=run.id,
                    scope_id=_SCOPE,
                    model="m-0",
                    test_case_id=case,
                    k_iteration=repeat,
                    host_measures={"latency_ms": 100.0 + index},
                    goal_state_outcomes=[GoalStateOutcome(expression=_CHECK, passed=passed)] if graded else [],
                )
            )
    return detectable_effects(host, _SCOPE, _TEMPLATE, n_cases=20, k_runs=repeats, n_arms=2)


def test_a_launch_estimate_leads_with_what_the_pass_rate_could_detect_at_its_own_family() -> None:
    """The pass rate was in no planning reading, and every reading was corrected over all of them, so an operator
    buying 20 cases at 6 tries was never told the run finds only gaps of about 16 points. It is planned as the one
    comparison a candidate's question is decided on, at 5% uncorrected, with the strict test's figure beside it."""
    block = _planned(6)
    assert TRIAL_PASS_NAME not in {effect.name for effect in block.effects}, "the other readings are as they were"
    planned = block.pass_rate
    assert planned is not None and planned.rate and planned.delta is not None and planned.difference_sd is not None
    assert planned.delta == pytest.approx(stats.paired_detectable_difference(20, planned.difference_sd, alpha=0.05))
    assert 0.12 <= planned.delta <= 0.20, planned.delta
    assert planned.strict_delta is not None and planned.strict_delta > 1.5 * planned.delta
    assert block.lead == (
        f"20 cases, 6 tries each: gaps in the pass rate under about {round(100 * planned.delta)} points would usually "
        "be missed, and the stricter test that decides a pass rate would usually not call one under about "
        f"{round(100 * planned.strict_delta)}"
    )
    lines = detectable_effect_lines(block)
    assert lines[0] == block.lead and lines[1].startswith("detectable difference on every other reading (")


def test_a_pass_rate_every_earlier_trial_passed_states_no_figure_and_says_why() -> None:
    """With no check to fail, every earlier trial passed: there is no spread to plan from, and the block says so in
    place of a line that would read as a promise."""
    block = _planned(3, graded=False)
    assert block.pass_rate is not None and block.pass_rate.delta is None and block.lead is None
    lines = detectable_effect_lines(block)
    assert lines[0].startswith("pass rate: cannot estimate what it could detect: the earlier runs show no spread")
    assert lines[1].startswith("detectable difference (")
