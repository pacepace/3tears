"""A rerun's size and its price: the cases at which the test that reads the rerun settles a reading, and what they cost.

A report told its owner to rerun an aspect with 219 cases an arm. Its reading held 20 paired cases, a 10-point drop and
the strict test's interval at 98.3%, which the size read as a standard error and scaled by one over the root of the
cases. The case differences themselves support about 100 for that test, which reads a margin or a floor, and about 70 for
the one that calls better or worse.

Contracts held here (``threetears.evals.analysis.separation``, ``threetears.evals.analysis.depth`` and the ``settle.``
keys of ``analysis.report.figure_keys``):

- **the fault**: the interval read as a standard error gives 219, more than twice what the reading's case spread gives;
- **a size against a line keeps its promise**: a rerun of ``cases_needed_80`` cases is called by the strict test, the one that reads
  it, in about four reruns of five, and one of ``cases_needed`` in about half, on simulated pass rates over repeats;
  a plain paired test's size would be called far less often, so it is never the size printed;
- **the strict test has a floor**: however alike the cases read, a small gap takes it dozens of cases;
- **one case's spread is never read below the repeats' noise**, which every trial pins, and is the differences' own
  spread where they are wider or where no case was repeated;
- **the key reads it**: a paired pass-rate row (for the test that calls better or worse, ``test_rerun_sizes_deliver.py``
  holding what that size promises) and a margin are sized from the reading's case spread, state today's
  cases and what each size costs (the cases at each arm's measured spend a case), and a reading frozen before it
  carried a case spread is refused its sizes with the remedy, never sized off its interval;
- **what today's run could have shown**: a paired row states the gap a run of today's size finds four times in five,
  by a plain paired test and by the strict test;
- **before the money is spent**: a launch estimate plans the trial pass rate too, as the one comparison a question is
  decided on, and leads with that line;
- **one rerun, one size**: the step code plans for an unsettled aspect and the settle keys read one rule at one level;
- **what reads the rerun**: a size is at the level of the claim the rerun would be read as (no worse than the margin,
  tighter under a plan of looks; shown worse or better, at the family's), held by simulating the product's own test;
- **with a control or without, one size**: two arms over the same cases are paired by a reading against the control
  or by their pair reading, and are sized as independent only where they share too few cases to pair.
"""

from __future__ import annotations

import math
import re
import statistics
from dataclasses import replace
from statistics import NormalDist
from typing import Any

import pytest

from packages.evals.tests.analyst_support import KAIRO, budget_inputs, fixture_snapshots, with_case_spreads
from packages.evals.tests.factories import make_campaign, make_eval_result, make_eval_run
from packages.evals.tests.ops_support import ops_fixture
from packages.evals.tests.report_shapes_support import ArmTrials, AspectTrials, shape_of
from packages.evals.tests.simulation_support import SeededDraws
from threetears.evals.analysis import assemble_context_bundle, stats
from threetears.evals.analysis.analyst.settle import settle_cases
from threetears.evals.analysis.analyst.snapshot import analyst_input, frozen_input
from threetears.evals.analysis.campaign_bundle import build_campaign_bundle
from threetears.evals.analysis.caveats import caveat_step, plan_of, raise_caveats
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.depth import precision
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report.figure_keys import format_figure, resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report_input import CaveatEntry, Pricing, ReportInput
from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.kernel.numbers import spell_dollars
from threetears.evals.kernel import EvalStorage
from threetears.evals.kernel.errors import RefusedInput
from threetears.evals.ops import DetectableEffects
from threetears.evals.schema.models import GoalStateOutcome
from threetears.evals.ops.lenses import detectable_effect_lines, detectable_effects
from threetears.evals.storage import InMemoryDocumentStore
from threetears.evals.analysis.separation import (
    NoSpread,
    cases_to_separate,
    difference_spread,
    reading_cases_to_settle,
    reading_detectable_gap,
    reading_rerun_level,
    rerun_read,
    row_level,
    shown_gap,
)
from threetears.evals.analysis.significance import read_share

_NORMAL = NormalDist()

#: The reading the report sized: its change in points, the strict interval it stated, the level it stated it at (95%
#: over three aspects), the cases each arm ran, and one case's spread as its trials give it (six repeats a case).
_CHANGE, _INTERVAL, _LEVEL, _CASES, _CASE_SPREAD = -10.0, (-31.59, 17.36), 1 - 0.05 / 3, 20, 24.2


def test_a_strict_interval_read_as_a_standard_error_asked_for_twice_the_cases_its_case_spread_supports() -> None:
    """The fault, by its own arithmetic: the interval's half-width over the normal quantile, times the root of the
    cases, is no spread of one case, and sized so it asks for 219."""
    as_a_standard_error = (_INTERVAL[1] - _INTERVAL[0]) / 2 / _NORMAL.inv_cdf(0.5 + _LEVEL / 2)
    misread = cases_to_separate(as_a_standard_error * math.sqrt(_CASES), _CHANGE, _LEVEL, sided=2, power=0.8)
    assert misread == 219
    needed = reading_cases_to_settle(_CASE_SPREAD, _CHANGE, 0.0, _LEVEL, sided=2, power=0.8)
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
        cases = reading_cases_to_settle(spread, change, 0.0, level, sided=2, power=power)
        shares[power] = sum(_called(draws, cases, rates, repeats, level) for _ in range(reruns)) / reruns
    assert 0.73 <= shares[0.8] <= 0.90, shares
    assert 0.40 <= shares[0.5] <= 0.62, shares
    plain = cases_to_separate(spread, change, level, sided=2, power=0.8)
    assert sum(_called(draws, plain, rates, repeats, level) for _ in range(reruns)) / reruns < 0.70


def test_the_strict_test_takes_dozens_of_cases_to_call_a_small_gap_however_alike_the_cases_read() -> None:
    """Its stake on one case is capped, so a 10-point gap cannot be called in under about forty cases at 95%: a normal
    interval at a spread of 5 points would ask for four."""
    assert cases_to_separate(5.0, 10.0, 0.95, sided=2, power=0.8) <= 4
    assert reading_cases_to_settle(5.0, 10.0, 0.0, 0.95, sided=2, power=0.8) >= 40


def test_a_size_grows_as_the_gap_narrows_the_level_tightens_or_the_share_asked_rises() -> None:
    def size(spread: float = 25.0, change: float = -10.0, level: float = 0.95, power: float = 0.8) -> int:
        return reading_cases_to_settle(spread, change, 0.0, level, sided=2, power=power)

    assert size(change=-5.0) > size() > size(change=-20.0)
    assert size(level=0.99) > size() > size(level=0.90)
    assert size(power=0.8) > size(power=0.5)
    assert size(spread=40.0) > size()
    assert size(change=10.0) == size(change=-10.0), "a gain and a drop of one size take the same cases"
    one_sided = reading_cases_to_settle(25.0, -10.0, 0.0, 0.95, sided=1, power=0.8)
    assert one_sided < size()


def test_no_size_is_read_on_the_line_with_no_spread_or_past_what_can_be_planned() -> None:
    for spread, change, why in (
        (25.0, 0.0, "exactly on its line"),
        (0.0, -10.0, "every case reads alike"),
        (40.0, 0.01, "more than 100,000 cases"),
    ):
        with pytest.raises(NoSpread, match=why):
            reading_cases_to_settle(spread, change, 0.0, 0.95, sided=2, power=0.8)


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


def _limits(control: list[float], candidate: list[float], repeats: int | None) -> float:
    trials = None if repeats is None else ([repeats] * len(control), [repeats] * len(candidate))
    read = precision((control, candidate), trials, keys=("control", "candidate"), interval=(-0.2, 0.2), paired=True)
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
    apart = precision((control, mixed), None, keys=("control", "candidate"), interval=(-0.2, 0.2), paired=False)
    assert apart is not None and apart.case_spread is None, "sides that do not pair by case have no case differences"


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


def test_a_paired_pass_rate_row_is_sized_for_the_test_that_calls_it_and_says_so() -> None:
    """Better or worse is called by the sign-flip, at the campaign's next look over every row it is decided on; the page
    once printed the strict test's size, which reads a margin or a floor and asks for more."""
    held = with_case_spreads(_frozen(), _SPREAD)
    aspect, candidate, control = _pair(held)
    (reading,) = [r for a in held.aspects if a.id == aspect for r in a.readings if r.arm == candidate]
    prefix = f"settle.passed.{aspect}.{candidate}.{control}"
    level = rerun_read(None, 1, max(family.family_size or 0 for family in held.contrast_families)).level
    assert resolve(f"{prefix}.level", held).value == pytest.approx(level)
    for field, power in (("cases_needed", 0.5), ("cases_needed_80", 0.8)):
        size = resolve(f"{prefix}.{field}", held).value
        assert size == reading_cases_to_settle(
            _SPREAD, float(reading.change), 0.0, level, sided=2, power=power, test="sign_flip"
        )
        assert isinstance(size, float)
        assert size < reading_cases_to_settle(_SPREAD, float(reading.change), 0.0, level, sided=2, power=power)
    basis = str(resolve(f"{prefix}.basis", held).value)
    assert basis.startswith("paired:") and "the paired sign-flip" in basis and "strict test" not in basis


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
        assert isinstance(priced.value, float)
        assert priced.value == pytest.approx(cases * a_case) and priced.scale == "usd"
        assert format_figure(priced, forms=PageForms.of(held)) == spell_dollars(priced.value), "the one money rule"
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
    strict = reading_detectable_gap(_CASE_SPREAD, _CASES, _LEVEL, power=0.8)
    assert strict is not None and 33 <= strict <= 41, strict
    plain = stats.paired_detectable_difference(_CASES, _CASE_SPREAD, alpha=0.05)
    assert 15 <= plain <= 17, plain
    back = reading_cases_to_settle(_CASE_SPREAD, strict, 0.0, _LEVEL, sided=2, power=0.8)
    assert abs(back - _CASES) <= 1
    more = reading_detectable_gap(_CASE_SPREAD, 100, _LEVEL, power=0.8)
    assert more is not None and more < strict / 2
    assert reading_detectable_gap(_CASE_SPREAD, 4, _LEVEL, power=0.8) is None


def test_a_paired_row_states_the_gap_a_run_of_todays_size_finds_four_times_in_five() -> None:
    """The keys a page's own line reads: the gap this look calls better or worse, over every row the campaign is decided
    on, and the strict test's against a margin, on a paired row alone."""
    held = with_case_spreads(_frozen(), _SPREAD)
    aspect, candidate, control = _pair(held)
    prefix = f"settle.passed.{aspect}.{candidate}.{control}"
    cases = int(float(resolve(f"{prefix}.cases", held).value))  # type: ignore[arg-type]
    rows = max(family.family_size or 0 for family in held.contrast_families)
    called = resolve(f"{prefix}.detectable_gap", held).value
    assert called == pytest.approx(shown_gap(_SPREAD, cases, row_level(read_share(None, 1), rows), power=0.8))
    alone = stats.paired_detectable_difference(cases, _SPREAD, alpha=0.05)
    assert isinstance(called, float) and called > alone, "a plain paired test at 95% reads no other row beside it"
    strict = resolve(f"{prefix}.detectable_gap_strict", held).value
    assert strict == pytest.approx(reading_detectable_gap(_SPREAD, cases, 0.975, power=0.8)), "a first look's level"
    with pytest.raises(UnstatedFigure, match="build the report input again"):
        resolve(f"{prefix}.detectable_gap", _frozen())
    with pytest.raises(UnstatedFigure, match="paired reading"):
        others = [arm.id for arm in held.arms if arm.role != "control"]
        resolve(f"settle.passed.{aspect}.{others[0]}.{others[1]}.detectable_gap", held)


# --- before the money is spent: what a launch could detect on the pass rate -----------------------------------------

#: The scope and template the launch plans, and the check a trial of it passes or fails on.
_SCOPE, _TEMPLATE, _CHECK = "rerun-size", "tpl-rerun-size", "state.done == true"


def _gap_said(lead: str) -> int:
    """The gap a lead line opens with, in points."""
    said = re.search(r"a gap of about (\d+) points", lead)
    assert said is not None
    return int(said.group(1))


def _planned(repeats: int, *, graded: bool = True, n_arms: int = 2, n_cases: int = 20) -> DetectableEffects:
    """What a launch of ``n_cases`` cases could detect, planned from one earlier run of 30 cases, each run ``repeats`` times:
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
    return detectable_effects(host, _SCOPE, _TEMPLATE, n_cases=n_cases, k_runs=repeats, n_arms=n_arms)


def test_a_launch_estimate_leads_with_what_the_pass_rate_could_detect_at_its_own_family() -> None:
    """The pass rate was in no planning reading, and every reading was corrected over all of them, so an operator
    buying 20 cases at 6 tries was never told how small a gap the run finds. It is planned as what the campaign is
    decided on, one row a candidate, by the test that calls it at a first look with none planned, with the figure of the
    stricter test a margin is read by beside it."""
    block = _planned(6)
    assert TRIAL_PASS_NAME not in {effect.name for effect in block.effects}, "the other readings are as they were"
    planned = block.pass_rate
    assert planned is not None and planned.rate and planned.delta is not None and planned.difference_sd is not None
    assert planned.yes_no
    assert 100 * planned.delta == pytest.approx(
        shown_gap(100 * planned.difference_sd, 20, row_level(read_share(None, 1), 1), power=0.8)
    )
    assert 0.16 <= planned.delta <= 0.25, planned.delta
    assert planned.strict_delta is not None and planned.strict_delta > planned.delta
    assert block.lead == (
        f"20 cases, 6 tries each: a gap of about {round(100 * planned.delta)} points in the pass rate, every check "
        "counted, would be called better or worse about 4 times in 5, and smaller ones could be missed. That is at the "
        "first look where no number of looks is declared, in a campaign decided on the pass rate of one new version "
        "alone; anything else it is decided on makes the gap it needs larger. The stricter test a margin or a floor is "
        f"read by would call a gap of about {round(100 * planned.strict_delta)} points about 4 times in 5"
    )
    several = detectable_effect_lines(_planned(6, n_arms=4))[0]
    assert "decided on the pass rate of each of 3 new versions alone" in several
    assert _gap_said(several) > _gap_said(block.lead), "three rows share what one had"
    lines = detectable_effect_lines(block)
    assert lines[0] == block.lead and lines[1].startswith("detectable difference on every other reading (")


def test_the_stricter_test_s_reach_is_printed_only_where_it_is_the_larger() -> None:
    """The stricter test reads each version at a level it does not share with the others, so over seven new versions and
    enough cases it finds a smaller gap than the campaign's calls do. Printed there it would read as the easier test under
    a name that says otherwise, so the first figure stands alone. So it does where both print as the same whole point."""
    for n_arms, n_cases, larger in ((2, 20, True), (4, 20, True), (4, 100, None), (8, 100, False)):
        planned = _planned(6, n_arms=n_arms, n_cases=n_cases)
        effect = planned.pass_rate
        assert effect is not None and effect.delta is not None and effect.strict_delta is not None and planned.lead
        gap, strict = 100 * effect.delta, 100 * effect.strict_delta
        assert (f"{strict:.0f}" == f"{gap:.0f}") if larger is None else (strict - gap >= 1) == larger, (gap, strict)
        assert ("The stricter test" in planned.lead) == bool(larger)


def test_a_pass_rate_every_earlier_trial_passed_states_no_figure_and_says_why() -> None:
    """With no check to fail, every earlier trial passed: there is no spread to plan from, and the block says so in
    place of a line that would read as a promise."""
    block = _planned(3, graded=False)
    assert block.pass_rate is not None and block.pass_rate.delta is None and block.lead is None
    lines = detectable_effect_lines(block)
    assert lines[0].startswith("pass rate: cannot estimate what it could detect: the earlier runs show no spread")
    assert lines[1].startswith("detectable difference (")


# --- one rerun, one size ------------------------------------------------------------------------------------------


def _unsettled(held: ReportInput) -> list[tuple[CaveatEntry, str]]:
    """Each unsettled-aspect caveat the input raises, with its aspect."""
    return [(entry, entry.id.partition(":")[2]) for entry in raise_caveats(held) if entry.id.startswith("unsettled:")]


def test_a_step_that_adds_cases_and_the_settle_keys_size_one_rerun_alike() -> None:
    """A page prints a rerun's size twice: in the step code plans for an unsettled aspect (the cases to add) and in
    the settle key a writer cites (the whole run). Both read one rule at one level, so the step's cases and today's
    make the key's total, for the reading that needs most; where the key refuses a size the step states none. Against
    a margin the level is the nominal interval's, which is what lifts the caveat; with no margin it is the one the
    campaign's next look reads each of its rows at. Where its looks are spent no added case is read at anything, so the
    step sizes none."""
    margined = budget_inputs()["s1"].model_copy(update={"caveat_list": None})
    bare = margined.model_copy(
        update={
            "aspects": [
                aspect.model_copy(
                    update={
                        "margin": None,
                        "readings": [reading.model_copy(update={"margin": None}) for reading in aspect.readings],
                    }
                )
                for aspect in margined.aspects
            ]
        }
    )
    control = next(arm.id for arm in margined.arms if arm.role == "control")
    caveats = _unsettled(margined)
    assert caveats, "the control: s1 raises unsettled aspects"
    sized = 0
    for held, key in (
        (margined, "settle.margin.{aspect}.{arm}.cases_needed_two_sided_80"),
        (bare, "settle.passed.{aspect}.{arm}." + control + ".cases_needed_80"),
    ):
        for caveat, aspect in caveats:
            step = caveat_step(caveat, plan=plan_of(held, caveat))
            assert step.remedy == "add_cases", "a top-up: its cases are the ones to add"
            totals: list[float | None] = []
            for arm in caveat.arms:
                today = resolve(f"settle.passed.{aspect}.{arm}.{control}.cases", held).value
                assert isinstance(today, float)
                try:
                    total = resolve(key.format(aspect=aspect, arm=arm), held).value
                except UnstatedFigure:
                    totals.append(None)
                    continue
                assert isinstance(total, float)
                totals.append(max(total - today, 1.0))
            if None in totals:
                assert step.planned_cases is None and step.unsized is not None
                continue
            assert step.planned_cases == max(total for total in totals if total is not None)
            sized += 1
    assert sized >= 2, "the control: a margined and an unmargined aspect are both sized"
    levels = {
        resolve(f"settle.passed.{aspect.id}.{reading.arm}.{control}.level", bare).value
        for aspect in bare.aspects
        for reading in aspect.readings
    }
    assert levels == {rerun_read(None, 1, 18).level}, "every row's, over the eighteen the campaign is decided on"
    looked = [aspect.model_copy(update={"looks": Looks(planned=1, taken=1)}) for aspect in bare.aspects]
    spent = bare.model_copy(update={"aspects": looked})
    steps = [caveat_step(caveat, plan=plan_of(spent, caveat)) for caveat, _ in caveats]
    assert all(step.planned_cases is None and step.unsized is not None for step in steps)


#: The case (by its place) and try whose check fails and whose judge could not tell: decided, so not lost.
_DECIDED = (1, 3)


def test_the_launch_estimate_reads_a_trial_as_the_bundle_does_a_judge_that_could_not_tell_included() -> None:
    """The estimate reads earlier results as compact readings a page at a time, the bundle as a campaign's results:
    both end a trial by one rule, so a trial lost to a judge that could not tell is in neither's pass rate, and one a
    failed check had already decided fails in both. Held on a run of 12 cases at 3 tries where the judge could not
    tell on 7 trials, one of which a check failed: the spread the estimate plans the pass rate from is the spread of
    the bundle's own trial rows, case by case, and not what counting the lost trials either way would give."""
    host = replace(ops_fixture().host.eval_host, storage=EvalStorage(InMemoryDocumentStore()))
    cases = [f"case-{index:02d}" for index in range(12)]
    run = make_eval_run(
        id="run-earlier",
        scope_id=_SCOPE,
        template_id=_TEMPLATE,
        candidate_model="m-0",
        status="completed",
        k_runs=3,
        test_case_ids=cases,
        rubric_scales={"conversation.tone": "ordinal"},
    )
    host.storage.save_eval_run(run)
    for index, case in enumerate(cases):
        for repeat in range(1, 4):
            untold: dict[str, Any] = (
                {
                    "judge_cannot_tell": {"conversation.tone": "the transcript ends before the reply"},
                    "rubric_scores": [],
                }
                if (index + repeat) % 5 == 0 or (index, repeat) == _DECIDED
                else {}
            )
            host.storage.save_eval_result(
                make_eval_result(
                    id=f"{case}-{repeat}",
                    eval_run_id=run.id,
                    scope_id=_SCOPE,
                    model="m-0",
                    test_case_id=case,
                    k_iteration=repeat,
                    goal_state_outcomes=[GoalStateOutcome(expression=_CHECK, passed=(index * 7 + repeat * 3) % 4 != 0)],
                    **untold,
                )
            )
    campaign = make_campaign(scope_id=_SCOPE, template_id=_TEMPLATE, run_ids=[run.id])
    bundle = assemble_context_bundle(campaign, storage=host.storage, profile=host.profile)
    (board,) = bundle.scoreboard
    assert (board.ran, board.usable, board.lost) == (36, 30, {"judge_cannot_tell": 6}), "the control: six trials lost"
    (decided,) = [trial for trial in bundle.trials if trial.result_id == f"{cases[_DECIDED[0]]}-{_DECIDED[1]}"]
    assert (decided.state, decided.cause) == ("failed", "check"), "and a seventh, which its failed check had decided"

    def spread(lost_as: float | None) -> tuple[float, int]:
        by_case: dict[str, list[float]] = {}
        for trial in bundle.trials:
            value = lost_as if trial.state == "lost" else 1.0 if trial.state == "passed" else 0.0
            if value is not None:
                by_case.setdefault(trial.case_id, []).append(value)
        components = stats.variance_components([list(by_case.values())])
        assert components is not None
        return math.sqrt(components.within_case), components.n_cases

    planned = detectable_effects(host, _SCOPE, _TEMPLATE, n_cases=20, k_runs=3, n_arms=2).pass_rate
    assert planned is not None and planned.within_case_sd is not None
    within, history = spread(None)
    assert planned.within_case_sd == pytest.approx(within) and planned.n_history_cases == history
    for miscounted in (0.0, 1.0):
        assert planned.within_case_sd != pytest.approx(spread(miscounted)[0], rel=1e-3)


# --- with a control or without, one size -----------------------------------------------------------------------------


def _two_arms(*, control: bool) -> ReportInput:
    """One aspect, two arms over the same twenty cases at three tries: read as a change (the first arm the control) or
    as a choice with no control. The runs are the same either way."""
    shape = shape_of(
        "one size",
        [
            AspectTrials(
                "answers",
                [ArmTrials("first", k=3, passing=12, flaky=4), ArmTrials("second", k=3, passing=9, flaky=5)],
                margin=None,
            )
        ],
        control=control,
        question="Which answers better?",
    )
    bundle = build_campaign_bundle(
        shape.campaign, list(shape.bundles.values()), arms=shape.arms, readings=shape.readings
    )
    return analyst_input(bundle)


def test_two_arms_over_the_same_cases_read_one_size_with_a_control_or_without() -> None:
    """With no control the two arms' pair reading pairs them as a candidate's reading against the control does, and
    the size is read from the spread of their case differences by the one rule. It once read 1,173 cases where the
    same gap over the same paired cases read 376 with a control: the pairing was ignored."""
    change, choice = _two_arms(control=True), _two_arms(control=False)
    assert (change.meta.kind, choice.meta.kind) == ("change", "choice")
    assert change.aspects[0].readings and not change.aspects[0].pairs, "the control: a reading pairs them"
    assert choice.aspects[0].pairs and not choice.aspects[0].readings, "the control: a pair reading does"
    for first, second in (("second", "first"), ("first", "second")):
        prefix = f"settle.passed.answers.{first}.{second}"
        for field in ("difference", "cases_needed", "cases_needed_80", "wrong_side", "level", "detectable_gap"):
            with_control = resolve(f"{prefix}.{field}", change).value
            without = resolve(f"{prefix}.{field}", choice).value
            assert with_control == pytest.approx(without), (first, second, field)
    assert str(resolve("settle.passed.answers.second.first.basis", choice).value).startswith(
        "paired: the pair reading of first and second on answers"
    )


def test_two_arms_that_share_too_few_cases_to_pair_are_sized_as_independent_and_the_row_says_so() -> None:
    """A pair reading states the spread of case differences only where its arms were paired case by case; without
    it the row is the unpaired one, which asks for more cases, and its basis says which it is."""
    choice = _two_arms(control=False)
    (pair,) = choice.aspects[0].pairs
    assert pair.precision is not None and pair.precision.case_spread is not None
    apart = choice.model_copy(
        update={
            "aspects": [
                choice.aspects[0].model_copy(
                    update={
                        "pairs": [
                            pair.model_copy(
                                update={"precision": pair.precision.model_copy(update={"case_spread": None})}
                            )
                        ]
                    }
                )
            ]
        }
    )
    key = "settle.passed.answers.second.first"
    basis = str(resolve(f"{key}.basis", apart).value)
    assert basis.startswith("independent:") and "share too few cases to pair" in basis
    paired, unpaired = resolve(f"{key}.cases_needed_80", choice).value, resolve(f"{key}.cases_needed_80", apart).value
    assert isinstance(paired, float) and isinstance(unpaired, float) and unpaired > paired


# --- what test, at what level, reads the rerun -----------------------------------------------------------------------


def test_a_rerun_is_levelled_by_the_claim_it_would_be_read_as() -> None:
    """Inside a margin the claim is no worse than the margin: the nominal level, tighter under a plan of looks. Past
    it the claim is a drop past the margin: the reading's family level. Against no change it is a call of better or worse:
    the level the campaign's next look gives each of its rows, or a new campaign's one look where none is left."""
    family = 1 - 0.05 / 3
    assert reading_rerun_level(family, change=-2.0, line=-10.0) == 0.95
    assert reading_rerun_level(family, change=-2.0, line=-10.0, planned_looks=2) == pytest.approx(0.975)
    assert reading_rerun_level(family, change=-15.0, line=-10.0, planned_looks=2) == family
    assert reading_rerun_level(None, change=-15.0, line=-10.0) == 0.95
    for (planned, taken), share, fresh in (
        ((None, 1), 1 / 6, False),  # no plan: the second look's part
        ((None, None), 1 / 6, False),  # looks never recorded read as one
        ((3, 1), 1 / 3, False),
        ((3, 3), 1.0, True),  # spent: one look of a new campaign
        ((1, 4), 1.0, True),
    ):
        read = rerun_read(planned, taken, 9)
        assert read.level == pytest.approx(1 - 0.05 * share / 9) and read.fresh is fresh, (planned, taken)
    assert rerun_read(3, 1, 9, fresh=True) == rerun_read(1, 1, 9), (
        "a pick confirmed takes a new campaign whatever is left"
    )
    assert rerun_read(None, 1, 0) == rerun_read(None, 1, 1)


@pytest.mark.parametrize(
    ("rates", "repeats", "aspects", "looks"),
    [
        ((0.60, 0.45), 3, 3, None),  # past a 10-point margin, three aspects: shown worse at the family's level
        ((0.70, 0.68), 1, 3, 2),  # inside it, a plan of two looks: no worse than the margin at 97.5%
        ((0.70, 0.68), 1, 3, None),  # inside it, no plan: at 95%
    ],
)
def test_a_margined_rerun_of_the_printed_size_is_read_as_claimed_about_four_times_in_five(
    rates: tuple[float, float], repeats: int, aspects: int, looks: int | None
) -> None:
    """Seeded simulation of the product's own test, 300 reruns: the interval at the level the rerun is judged at sits
    wholly past the margin's line (shown worse) or wholly inside it (no worse than the margin) in at least 76% of
    reruns of the four-in-five size. Sized at 95% whatever the claim, a drop past the margin was called in 61 to 66%
    of reruns over three to five aspects, and a plan of looks in 68%."""
    margin, family = 10.0, 1 - 0.05 / aspects
    change, line = 100 * (rates[1] - rates[0]), -margin
    spread = 100 * math.sqrt(sum(rate * (1 - rate) for rate in rates) / repeats)
    level = reading_rerun_level(family, change=change, line=line, planned_looks=looks)
    cases = reading_cases_to_settle(spread, change, line, level, sided=2, power=0.8)
    draws = SeededDraws(20261225)
    reruns, read = 300, 0
    for _ in range(reruns):
        shares = [
            [sum(draws.random() < rate for _ in range(repeats)) / repeats for _ in range(cases)] for rate in rates
        ]
        interval = stats.bounded_difference_interval(
            shares[0], shares[1], paired=True, value_range=(0.0, 1.0), confidence=level
        )
        assert interval is not None
        read += interval[1] < line / 100 if change < line else interval[0] > line / 100
    assert 0.76 <= read / reruns <= 0.90, read / reruns
