"""The A/A check's statistical claims, checked against a known truth with a fixed seed.

| Claim | Set-up | Passes when |
|---|---|---|
| An honest rig rarely separates | No difference between the two set-ups; 7, 12, 20 and 40 cases; k 1 and 3; nine readings over three aspects (each aspect a pass rate, a score on 0 to 1 and an unbounded measure), called together; 2,000 campaigns a row | Any reading separated in at most 5% of campaigns (plus four Monte Carlo standard errors) |
| The cost of the set-aside | An honest rig and a candidate with a true improvement on one reading (the first aspect's count, by a case-level sd), the A/A family over all three aspects; 7 to 40 cases, k 3; 1,000 campaigns a row | Of the campaigns that found the improvement, the A/A check set it aside in at most 5% (plus four standard errors) |
| What the set-aside buys | The rig drifted between the control's launch and the launch of the candidate and the control run twice, by half a case-level sd on the first aspect's readings, enough to fake an improvement on its count, the other aspects still; 7, 12, 20 and 40 cases, k 3; 1,000 campaigns a row | Both firing rates recorded: how often the drift faked an improvement, and how often the A/A check set the fake aside. No bar |

Each A/A family is the rule ``identical_arms_family`` reads by, which is the rule that calls arms (owner ruling,
2026-12-24), over every reading of the pair on every aspect (design-judges C-8, owner ruling 2026-12-15). It is composed from
the engine's public statistics (:func:`~packages.evals.tests.simulation_support.campaign_verdicts`, over the nine readings,
the one look a plan of one allows, which spends the whole 5% on it) because thousands of bundles would take minutes;
``TestTheRuleIsTheEngines`` pins ``identical_arms_family`` to it
over two aspects' readings, and ``test_aa_check.py`` pins the checks a bundle publishes to the same rule.

**What the drift rows record** (seeded, as run): the drift faked an improvement in 52%, 90%, 100% and 100% of
campaigns at 7, 12, 20 and 40 cases, and the A/A check set aside 38%, 79%, 98% and 100% of those fakes. Close to the bar at
small sizes, so said plainly: at 7 cases the check misses most of a drift the candidate's own contrast is fooled by about
half the time; it is a guard against a gross rig fault there, not a proof the rig is sound. From 20 cases it catches nearly
every fake.
"""

from __future__ import annotations

import math
from collections.abc import Callable
import random

import pytest

from threetears.evals.kernel.scoring import PassStandard
from threetears.evals.analysis.bundle.comparisons import identical_arms_family, identical_arms_readings
from threetears.evals.analysis.bundle.deciding import DecidedOn
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from packages.evals.tests.factories import make_eval_result
from packages.evals.tests.simulation_support import FamilyVerdict, at_most, campaign_verdicts
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.test_aa_check import seeded_aa_campaign

#: The campaign's aspects: the A/A family is one Holm family over all of their readings.
ASPECTS = 3
SEPARATED = ("improved", "regressed")

#: Each aspect's readings: a pass rate (each case the share of its trials passed), a rate on 0 to 1, a count.
RANGES: tuple[tuple[float, float] | None, ...] = ((0.0, 1.0), (0.0, 1.0), None)
#: Which of them is a yes or no per trial, whose luck the paired sign-flip counts.
YES_NO = (True, False, False)


def _logistic(value: float) -> float:
    return 1.0 / (1.0 + math.exp(-value))


def _aspect(rng: random.Random, cases: int, repeats: int, shifts: tuple[float, ...]) -> list[list[dict[str, float]]]:
    """One aspect's three readings on each side, per case: every side shares each case's level, and side ``i`` is
    moved by ``shifts[i]`` (on the logit for the pass rate, in the rate's units on 0 to 1, in sds for the count).

    :return: Per reading, each side's per-case means by case id.
    """
    readings: list[list[dict[str, float]]] = [[{} for _ in shifts] for _ in RANGES]
    for index in range(cases):
        case = f"tc-{index:02d}"
        level = rng.gauss(0.0, 1.0)
        for side, shift in enumerate(shifts):
            passed = [
                1.0 if rng.random() < _logistic(math.log(0.7 / 0.3) + level + 10 * shift) else 0.0
                for _ in range(repeats)
            ]
            rate = [min(1.0, max(0.0, 0.6 + 0.08 * level + shift + rng.gauss(0.0, 0.05))) for _ in range(repeats)]
            count = [5.0 + level + 10 * shift + rng.gauss(0.0, 0.5) for _ in range(repeats)]
            for reading, values in enumerate((passed, rate, count)):
                readings[reading][side][case] = sum(values) / repeats
    return readings


def _aa(aspects: list[list[list[dict[str, float]]]], first: int, again: int) -> list[FamilyVerdict]:
    """The A/A family: side ``again`` read against side ``first`` on every reading of every aspect, called together.
    Reading ``r`` of aspect ``a`` is at ``a * 3 + r``."""
    return campaign_verdicts(
        [(by_side[first], by_side[again], True) for readings in aspects for by_side in readings],
        value_ranges=list(RANGES) * len(aspects),
        yes_no=list(YES_NO) * len(aspects),
    )


def _campaign(
    rng: random.Random, cases: int, repeats: int, shifts: tuple[float, ...], *, moved: tuple[float, ...] | None = None
) -> list[list[list[dict[str, float]]]]:
    """The campaign's three aspects: the first moved by ``moved`` where given, the others by ``shifts``."""
    return [_aspect(rng, cases, repeats, moved if index == 0 and moved is not None else shifts) for index in range(3)]


def _contrast(readings: list[list[dict[str, float]]], control: int, candidate: int) -> list[FamilyVerdict]:
    """A campaign of the one aspect: the candidate against the control on every reading, called together."""
    return campaign_verdicts(
        [(by_side[control], by_side[candidate], True) for by_side in readings],
        value_ranges=list(RANGES),
        yes_no=list(YES_NO),
    )


class TestAnHonestRigRarelySeparates:
    REPLICATES = 2000

    @pytest.mark.parametrize("repeats", [1, 3])
    @pytest.mark.parametrize("cases", [7, 12, 20, 40])
    def test_any_of_nine_readings_separates_at_most_five_percent_of_the_time(self, cases: int, repeats: int) -> None:
        rng = random.Random(f"aa-honest-{cases}-{repeats}")
        separated = 0
        for _ in range(self.REPLICATES):
            if any(verdict.verdict in SEPARATED for verdict in _aa(_campaign(rng, cases, repeats, (0.0, 0.0)), 0, 1)):
                separated += 1
        assert separated / self.REPLICATES <= at_most(SIGNIFICANCE_ALPHA, self.REPLICATES), (
            f"{cases} cases, k {repeats}: an honest rig separated in {separated} of {self.REPLICATES} campaigns"
        )


class TestTheSetAsideRarelyCostsATrueImprovement:
    REPLICATES = 1000

    @pytest.mark.parametrize("cases", [7, 12, 20, 40])
    def test_a_found_improvement_is_set_aside_at_most_five_percent_of_the_time(self, cases: int) -> None:
        rng = random.Random(f"aa-cost-{cases}")
        found = lost = 0
        for _ in range(self.REPLICATES):
            # Sides: the control, the control set up again, a candidate truly better on the first aspect's count.
            aspects = _campaign(rng, cases, 3, (0.0, 0.0, 0.0))
            aspects[0] = _aspect_with_improvement(aspects[0])
            if _contrast(aspects[0], 0, 2)[2].verdict != "improved":
                continue
            found += 1
            if _aa(aspects, 0, 1)[2].verdict in SEPARATED:
                lost += 1
        assert found, f"{cases} cases: the improvement was never found, so nothing was at stake"
        assert lost / found <= at_most(SIGNIFICANCE_ALPHA, found), f"{cases} cases: {lost} of {found} lost"


def _aspect_with_improvement(readings: list[list[dict[str, float]]]) -> list[list[dict[str, float]]]:
    """``readings`` with the candidate's count moved up by one case-level sd on every case: an improvement the t-test
    finds at every size here, where a move on a 0-1 rate is found by the bounded test only from about forty cases."""
    moved = [[dict(side) for side in by_side] for by_side in readings]
    moved[2][2] = {case: value + 1.0 for case, value in readings[2][2].items()}
    return moved


class TestWhatTheSetAsideBuys:
    REPLICATES = 1000
    #: Half a case-level sd on the count: a drift of the rig between launches large enough to read as an improvement.
    DRIFT = 0.05

    @pytest.mark.parametrize("cases", [7, 12, 20, 40])
    def test_both_firing_rates_are_recorded(self, cases: int, record_property: Callable[[str, object], None]) -> None:
        rng = random.Random(f"aa-drift-{cases}")
        faked = caught = 0
        for _ in range(self.REPLICATES):
            # The control's first set-up launched alone; its second set-up and the candidate, which is no better,
            # launched together on a rig that drifted, on the first aspect; the other two held still.
            aspects = _campaign(rng, cases, 3, (0.0, 0.0, 0.0), moved=(0.0, self.DRIFT, self.DRIFT))
            if _contrast(aspects[0], 0, 2)[2].verdict == "improved":
                faked += 1
                if _aa(aspects, 0, 1)[2].verdict in SEPARATED:
                    caught += 1
        record_property("faked_improvement_rate", faked / self.REPLICATES)
        record_property("set_aside_of_faked", caught / faked if faked else None)
        assert 0 <= caught <= faked <= self.REPLICATES


class TestTheRuleIsTheEngines:
    """``identical_arms_family`` corrects a pair's readings on every aspect by the rule the rows above run: on two
    aspects' seeded readings, every comparison carries the rule's adjusted p and verdict over all four together, at the
    half of the 5% a first look may spend where none is planned."""

    @pytest.mark.parametrize("drift", [0.0, 0.2])
    def test_two_aspects_readings_are_called_together(self, drift: float) -> None:
        held = [seeded_aa_campaign(drift=drift, seed=f"rule-{drift}-{aspect}") for aspect in ("a", "b")]
        names = ("field_accuracy", "fields_stripped")
        pairs = []
        for bundle, written in held:
            first, again = (
                [
                    make_eval_result(
                        id=f"{side}-{case}",
                        eval_run_id=side,
                        model="control-model",
                        test_case_id=case,
                        goal_state_outcomes=[],
                        rubric_scores=[],
                        cost_usd=None,
                        host_measures={name: written[(side, name)][case] for name in names},
                    )
                    for case in written[(side, "field_accuracy")]
                ]
                for side in ("first", "again")
            )
            pairs.append(
                identical_arms_readings(
                    None,
                    (("v", "first"), first),
                    (("v", "again"), again),
                    [],
                    catalog=bundle.measure_catalog,
                    measures_judged=[],
                    profile=toyhost_profile(),
                    standard=PassStandard(threshold=4, catalog=bundle.measure_catalog),
                    deciding=DecidedOn("asked", asked=True),
                )
            )

        corrected = identical_arms_family(pairs)

        assert [[comparison.name for comparison in one] for one in corrected] == [list(names), list(names)]
        expected = campaign_verdicts(
            [
                (written[("first", name)], written[("again", name)], comparison.higher_is_better)
                for (_bundle, written), one in zip(held, corrected, strict=True)
                for name, comparison in zip(names, one, strict=True)
            ],
            value_ranges=[(0.0, 1.0), None, (0.0, 1.0), None],
            share=0.5,
        )
        for comparison, rule in zip([c for one in corrected for c in one], expected, strict=True):
            assert comparison.p_adjusted == pytest.approx(rule.p_adjusted, rel=1e-9, abs=1e-12), comparison.name
            assert comparison.verdict == rule.verdict, comparison.name
