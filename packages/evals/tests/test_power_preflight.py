"""The power pre-flight beside a launch's price (#594), checked against data with a known answer.

A launch estimate states, per reading, the smallest difference its paired comparison would find with 80%
power: "with N cases and k repeats this campaign can detect Δ ≥ x". That is a number, so it is checked the
way every number here is, by drawing:

- **the power arithmetic** agrees with an independent reference (``simulation_support.paired_t_power``, a
  4,000-panel Simpson integral that shares no code with the engine's quadrature);
- **the stated Δ is found about four times in five** when the variance components are known, through the
  family rule a bundle applies (``family_verdicts``: per-case means, the paired test, Holm over the family —
  pinned to the bundle by ``test_simulated_multiple_comparisons``), and at least that often where it was
  planned without credit for a pairing the arms in fact share;
- **the variance components are recovered** from earlier runs with known components;
- **the estimate reads the store**: earlier runs of the template give the block its runs and its basis, and a
  template with none, or with no repeated cases, says it cannot estimate rather than borrowing a variance.
"""

from __future__ import annotations

import asyncio
import math
import random
import tracemalloc
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

import pytest
from threetears.evals.analysis import assemble_context_bundle, reads
from threetears.evals.analysis.bundle import comparisons
from threetears.evals.analysis.bundle.comparisons import planning_readings
from threetears.evals.analysis.stats import (
    DETECTABLE_POWER,
    SIGNIFICANCE_ALPHA,
    bounded_difference_interval,
    paired_case_variance,
    paired_detectable_difference,
    paired_t_power,
    separation_p,
    variance_components,
)
from threetears.evals.kernel import EvalStorage, ValidationFailedError
from threetears.evals.kernel import storage as storage_module
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.result_condition import candidate_failure_cause, harness_faulted
from threetears.evals.schema.models import ClaimCut, ClaimTally, EvalResult, EvalRun, RubricScore
from threetears.evals.ops import DetectableEffect, DetectableEffects, LaunchArguments, launch_estimate
from threetears.evals.ops.lenses import (
    DETECTABLE_EFFECT_ASSUMPTIONS,
    detectable_effect_lines,
    detectable_effects,
    estimate_text,
)
from threetears.evals.storage import InMemoryDocumentStore

from packages.evals.tests.factories import make_campaign, make_eval_result, make_eval_run
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.run import toyhost_template
from packages.evals.tests.hot_path_support import hot_path_corpus
from packages.evals.tests.ops_support import TOYHOST_SCOPE, TOYHOST_SUBJECT, ops_fixture
from packages.evals.tests.read_path_support import EngineOnlyStore
from packages.evals.tests.run_pages_support import BatchRecordingStore
from packages.evals.tests.simulation_support import (
    ClusteredDesign,
    at_least,
    case_means,
    draw_paired_arms,
    family_verdicts,
    within,
)
from packages.evals.tests.simulation_support import paired_t_power as reference_power

#: A host measure with a better end (lower), on the quality axis and with no declared range: what a family tests.
READING = "fields_stripped"
SCOPE = "power-scope"
TEMPLATE = "tpl-power"


class TestThePowerArithmetic:
    @pytest.mark.parametrize("n_pairs", [2, 3, 5, 8, 15, 40])
    @pytest.mark.parametrize("alpha", [SIGNIFICANCE_ALPHA, SIGNIFICANCE_ALPHA / 4])
    def test_it_agrees_with_an_independent_integral(self, n_pairs: int, alpha: float) -> None:
        for effect_size in (0.3, 0.8, 1.5, 3.0):
            engine = paired_t_power(n_pairs, effect_size, 1.0, alpha=alpha)
            assert engine == pytest.approx(reference_power(n_pairs, effect_size, alpha), abs=0.002)

    def test_the_detectable_difference_is_the_power_inverted_and_scales_with_the_spread(self) -> None:
        delta = paired_detectable_difference(10, 1.0, alpha=SIGNIFICANCE_ALPHA)
        assert reference_power(10, delta, SIGNIFICANCE_ALPHA) == pytest.approx(DETECTABLE_POWER, abs=0.002)
        assert paired_detectable_difference(10, 2.5, alpha=SIGNIFICANCE_ALPHA) == pytest.approx(2.5 * delta)

    def test_too_few_pairs_or_no_spread_is_refused(self) -> None:
        with pytest.raises(ValueError, match="at least two pairs"):
            paired_t_power(1, 1.0, 1.0, alpha=SIGNIFICANCE_ALPHA)
        with pytest.raises(ValueError, match="must be positive"):
            paired_detectable_difference(5, 0.0, alpha=SIGNIFICANCE_ALPHA)


def _detection_rate(
    rng: random.Random, design: ClusteredDesign, *, correlation: float, readings: int, effect: float, replicates: int
) -> float:
    """How often the family rule calls the one moved reading improved, the other ``readings − 1`` unmoved."""
    cases = [f"case-{index}" for index in range(design.n_cases)]
    found = 0
    for _ in range(replicates):
        family = []
        for reading in range(readings):
            control, contrast = draw_paired_arms(
                rng, design, effect=effect if reading == 0 else 0.0, correlation=correlation
            )
            family.append((dict(zip(cases, case_means(control))), dict(zip(cases, case_means(contrast))), True))
        found += family_verdicts(family)[0].verdict == "improved"
    return found / replicates


class TestTheStatedDifferenceIsFoundFourTimesInFive:
    """With the variance components known, the stated Δ is detected at 80%, within 4 Monte-Carlo SEs."""

    #: 2,000 replicates: SE at 80% is 0.0089, a 4-SE band of ±0.036.
    REPLICATES = 2000

    @pytest.mark.parametrize(
        ("n_cases", "repeats", "between_sd", "repeat_sd", "correlation", "readings"),
        [(8, 3, 1.0, 0.5, 0.5, 1), (5, 3, 1.0, 0.5, 0.0, 1), (15, 2, 0.5, 1.0, 0.3, 1), (10, 3, 1.0, 0.5, 0.5, 3)],
    )
    def test_through_the_family_rule(
        self, n_cases: int, repeats: int, between_sd: float, repeat_sd: float, correlation: float, readings: int
    ) -> None:
        """The truth of ``draw_paired_arms``: a case's difference of means has variance
        ``2 between² (1 − ρ) + 2 repeat² / k``; the family of ``readings`` asks the moved one to clear α/m."""
        rng = random.Random(f"power-{n_cases}-{repeats}-{correlation}-{readings}")
        design = ClusteredDesign(n_cases=n_cases, repeats=repeats, between_case_sd=between_sd, repeat_sd=repeat_sd)
        difference_sd = math.sqrt(2 * between_sd**2 * (1 - correlation) + 2 * repeat_sd**2 / repeats)
        delta = paired_detectable_difference(n_cases, difference_sd, alpha=SIGNIFICANCE_ALPHA / readings)

        rate = _detection_rate(
            rng, design, correlation=correlation, readings=readings, effect=delta, replicates=self.REPLICATES
        )

        assert within(rate, DETECTABLE_POWER, self.REPLICATES), f"Δ={delta:.3f} found {rate:.4f} of the time"

    def test_planned_with_no_credit_for_pairing_it_is_found_at_least_as_often(self) -> None:
        """The ``unrelated_case_effects`` basis takes two arms' case levels as unrelated; where they agree (ρ = 0.6)
        the pairing cancels more, so the stated Δ is found more often than 80%, never less."""
        rng = random.Random("power-unrelated-basis")
        design = ClusteredDesign(n_cases=10, repeats=3, between_case_sd=1.0, repeat_sd=0.5)
        delta = paired_detectable_difference(10, math.sqrt(2 * 1.0 + 2 * 0.25 / 3), alpha=SIGNIFICANCE_ALPHA)

        rate = _detection_rate(rng, design, correlation=0.6, readings=1, effect=delta, replicates=self.REPLICATES)

        assert rate >= at_least(DETECTABLE_POWER, self.REPLICATES)


class TestARatesStatedDifferenceIsTheLeastItCouldDetect:
    """The figure plans the paired t-test. A family separates a rate only where its bounded interval excludes zero
    too, and that interval needs more cases, so at the stated Δ a rate is separated less often than the 80% stated.
    The estimate says so on every rate's line (``DetectableEffect.rate``); this holds the size of the gap.

    Twenty cases at three repeats, a pass rate of 0.5 against 0.5 + Δ, each repeat an independent pass or fail.
    1,000 replicates: the t-test alone rejects about 79% of the time, the t-test and the bounded interval together
    about 37%."""

    REPLICATES = 1000
    CASES, REPEATS, BASE = 20, 3, 0.5

    def test_at_the_stated_difference_the_bounded_interval_separates_under_half_the_time(self) -> None:
        delta = 0.25
        for _ in range(50):
            # The spread of one case's difference of two shares depends on the difference; iterate to the fixed point.
            spread = math.sqrt(
                (self.BASE * (1 - self.BASE) + (self.BASE + delta) * (1 - self.BASE - delta)) / self.REPEATS
            )
            delta = paired_detectable_difference(self.CASES, spread, alpha=SIGNIFICANCE_ALPHA)
        rng = random.Random("rate-planned-on-the-t-test")

        def shares(rate: float) -> list[float]:
            return [sum(rng.random() < rate for _ in range(self.REPEATS)) / self.REPEATS for _ in range(self.CASES)]

        by_t = by_both = 0
        for _ in range(self.REPLICATES):
            control, contrast = shares(self.BASE), shares(self.BASE + delta)
            p = separation_p(control, contrast, paired=True, value_range=(0.0, 1.0))
            rejected = p is not None and p < SIGNIFICANCE_ALPHA
            interval = bounded_difference_interval(
                control, contrast, paired=True, value_range=(0.0, 1.0), confidence=1 - SIGNIFICANCE_ALPHA
            )
            by_t += rejected
            by_both += rejected and interval is not None and interval[0] > 0.0

        assert 0.70 <= by_t / self.REPLICATES <= 0.88, f"the t-test alone found Δ={delta:.3f} {by_t} times"
        assert by_both / self.REPLICATES < 0.5, f"t-test and bounded interval found Δ={delta:.3f} {by_both} times"

    def test_a_rates_line_says_the_bounded_interval_needs_more_cases(self) -> None:
        host = _host()
        _store_history(host.storage, {"m-0": {f"case-{index}": [1.0 + index, 1.5 + index] for index in range(4)}})

        block = detectable_effects(host, SCOPE, TEMPLATE, n_cases=12, k_runs=2, n_arms=2)

        rates = {effect.name: effect.rate for effect in block.effects}
        assert rates[READING] is False
        assert [name for name, rate in rates.items() if rate] == ["goal_state:state.shop.cart.length >= 1"]
        stated = block.effects[0].model_copy(update={"name": "passed", "delta": 0.2, "cannot_estimate": None})
        lines = detectable_effect_lines(
            block.model_copy(update={"effects": [stated, stated.model_copy(update={"rate": True})]})
        )
        # The pass rate's own line leads where the earlier runs give it one (``test_rerun_size.py``); the readings follow.
        head = next(index for index, line in enumerate(lines) if line.startswith("detectable difference"))
        assert "paired t-test" in lines[head]
        assert "bounded interval" not in lines[head + 1]
        assert lines[head + 2].endswith(
            "; a rate: its bounded interval must exclude zero too, so a difference this size needs more cases"
        )
        assert "the test planned is the paired t-test alone" in lines[-1]


class TestTheComponentsAreRecovered:
    def test_from_runs_with_known_components(self) -> None:
        """A large seeded history recovers each component within four of its own standard errors."""
        rng = random.Random("components")
        design = ClusteredDesign(n_cases=200, repeats=3, between_case_sd=1.0, repeat_sd=0.5)
        control, contrast = draw_paired_arms(rng, design, correlation=0.5)

        components = variance_components([control, contrast])
        paired = paired_case_variance([(control, contrast)], 0.25 if components is None else components.within_case)

        assert components is not None and paired is not None
        within_se = 0.25 * math.sqrt(2 / components.within_df)
        assert components.within_case == pytest.approx(0.25, abs=4 * within_se)
        # Between: the case means' variance (1 + 0.25/3) over 199 df, less a near-exact noise share.
        assert components.between_case == pytest.approx(1.0, abs=4 * (1.0 + 0.25 / 3) * math.sqrt(2 / 398))
        # Two arms at ρ = 0.5 disagree about a case by 2 · 1² · (1 − 0.5) = 1.
        assert paired[0] == pytest.approx(1.0, abs=4 * (1.0 + 2 * 0.25 / 3) * math.sqrt(2 / 199))

    def test_fewer_than_two_repeated_cases_estimate_nothing(self) -> None:
        assert variance_components([[[1.0], [2.0], [3.0, 3.5]]]) is None
        assert variance_components([[[1.0, 1.2], [2.0, 2.4]]]) is not None


def _store_history(
    storage: EvalStorage,
    runs: dict[str, dict[str, list[float]]],
    *,
    template_id: str = TEMPLATE,
    scope: str = SCOPE,
    payload: int = 0,
) -> None:
    """Save one run per model, each case's repeats carrying ``READING`` at the given values, and ``payload`` characters
    of a kind's verbatim payload each when it is more than none."""
    for model, by_case in runs.items():
        run = make_eval_run(
            id=f"run-{model}",
            scope_id=scope,
            template_id=template_id,
            candidate_model=model,
            status="completed",
            k_runs=max(len(values) for values in by_case.values()),
            test_case_ids=sorted(by_case),
        )
        storage.save_eval_run(run)
        for case, values in by_case.items():
            for repeat, value in enumerate(values, start=1):
                storage.save_eval_result(
                    make_eval_result(
                        id=f"{model}-{case}-{repeat}",
                        eval_run_id=run.id,
                        scope_id=scope,
                        model=model,
                        test_case_id=case,
                        k_iteration=repeat,
                        host_measures={READING: value},
                        kind_payload={"events": f"{model}-{case}-{repeat}:" + "x" * payload} if payload else None,
                    )
                )


def _host() -> EvalHost:
    return replace(ops_fixture().host.eval_host, storage=EvalStorage(InMemoryDocumentStore()))


def _reading(block: DetectableEffects) -> DetectableEffect:
    (effect,) = [effect for effect in block.effects if effect.name == READING]
    return effect


class TestTheEstimateReadsEarlierRuns:
    #: The truth the history is drawn around: case levels SD 1, repeats SD 0.5, two arms agreeing at ρ = 0.5.
    DESIGN = ClusteredDesign(n_cases=60, repeats=3, between_case_sd=1.0, repeat_sd=0.5)

    def _history(self, host: EvalHost, *, paired: bool) -> None:
        control, contrast = draw_paired_arms(random.Random("history"), self.DESIGN, correlation=0.5)
        cases = [f"case-{index:02d}" for index in range(self.DESIGN.n_cases)]
        runs = {"model-a": dict(zip(cases, control))}
        if paired:
            runs["model-b"] = dict(zip(cases, contrast))
        _store_history(host.storage, runs)

    @pytest.mark.parametrize(
        ("paired", "basis", "true_variance"),
        [(True, "paired_runs", 2 * 1.0 * 0.5), (False, "unrelated_case_effects", 2 * 1.0)],
    )
    def test_the_stated_difference_holds_its_power_under_the_truth(
        self, paired: bool, basis: str, true_variance: float
    ) -> None:
        """The figure is planned from estimates, so it is checked against the truth the history was drawn from:
        at 60 earlier cases the variance it planned from is within about a fifth of the truth, so the power the
        stated Δ really has lies within 0.70-0.88 (the band the estimate's own error allows; this seed's is
        printed in any failure)."""
        host = _host()
        self._history(host, paired=paired)

        block = detectable_effects(host, SCOPE, TEMPLATE, n_cases=12, k_runs=2, n_arms=2)

        effect = _reading(block)
        assert effect.basis == basis and effect.delta is not None
        assert effect.run_ids == (["run-model-a", "run-model-b"] if paired else ["run-model-a"])
        true_sd = math.sqrt(true_variance + 2 * 0.25 / 2)
        power = reference_power(12, effect.delta / true_sd, block.per_comparison_alpha)
        assert 0.70 <= power <= 0.88, f"Δ={effect.delta:.3f} has power {power:.3f} under the truth"

    def test_a_template_with_no_earlier_run_cannot_estimate(self) -> None:
        host = _host()
        _store_history(host.storage, {"model-a": {"c1": [1.0, 2.0], "c2": [3.0, 3.0]}}, template_id="another")

        block = detectable_effects(host, SCOPE, TEMPLATE, n_cases=10, k_runs=3, n_arms=2)

        assert block.effects == [] and block.run_ids == []
        assert block.cannot_estimate is not None and "no earlier run of template 'tpl-power'" in block.cannot_estimate

    def test_earlier_runs_with_no_repeated_case_cannot_estimate_the_reading(self) -> None:
        host = _host()
        _store_history(host.storage, {"model-a": {f"c{index}": [float(index)] for index in range(6)}})

        effect = _reading(detectable_effects(host, SCOPE, TEMPLATE, n_cases=10, k_runs=3, n_arms=2))

        assert effect.delta is None and effect.basis is None
        assert (
            effect.cannot_estimate is not None
            and "fewer than two earlier cases were repeated" in effect.cannot_estimate
        )

    def test_one_planned_case_cannot_be_tested(self) -> None:
        host = _host()
        self._history(host, paired=False)

        block = detectable_effects(host, SCOPE, TEMPLATE, n_cases=1, k_runs=3, n_arms=2)

        assert block.cannot_estimate == "a paired test needs two cases per arm; the launch plans 1"


#: What the block adds to its assumptions where the earlier runs it pools were read under different definitions.
_DEFINITIONS_POOLED = (
    "; and its variance pools earlier runs read under different definitions of a host measure or claim cuts, or under "
    "none recorded"
)


def _over_definitions(*recorded: dict[str, str] | None, cuts: Sequence[Sequence[str]] = ()) -> DetectableEffects:
    """The block planned from one earlier run per entry, each recording that definitions map (None: none), each
    holding the host measure on two cases repeated twice; with ``cuts``, each run's results hold a claim tally, counted
    under the run's cuts (by place) taken in turn."""
    host = _host()
    for index, definitions in enumerate(recorded):
        counted = 0
        run = make_eval_run(
            id=f"run-{index}",
            scope_id=SCOPE,
            template_id=TEMPLATE,
            candidate_model=f"model-{index}",
            status="completed",
            k_runs=2,
            test_case_ids=["c1", "c2"],
            measure_definitions=definitions,
        )
        host.storage.save_eval_run(run)
        for case in run.test_case_ids:
            for repeat in (1, 2):
                host.storage.save_eval_result(
                    make_eval_result(
                        id=f"{run.id}-{case}-{repeat}",
                        eval_run_id=run.id,
                        scope_id=SCOPE,
                        model=run.candidate_model,
                        test_case_id=case,
                        k_iteration=repeat,
                        host_measures={READING: float(repeat)},
                        claim_cut=(ClaimCut(segmentation=cuts[index][counted % len(cuts[index])]) if cuts else None),
                        claim_tallies=(
                            {
                                "answer.claims": ClaimTally(
                                    criterion_fingerprint="c" * 64,
                                    documents_declared=False,
                                    units=1,
                                    units_with_false=0,
                                    session_claims=0,
                                )
                            }
                            if cuts
                            else {}
                        ),
                    )
                )
                counted += 1
    return detectable_effects(host, SCOPE, TEMPLATE, n_cases=10, k_runs=2, n_arms=2)


def test_the_block_says_its_variance_pools_definitions_only_where_the_runs_it_read_were_not_all_read_under_one() -> (
    None
):
    """The planning read pools every earlier run's variance whatever definition read it: where those differ, or one
    went unrecorded beside another run, the block's assumptions say so; where every run says one thing, they do not,
    so a block over one definition reads as it always did."""
    before, after = {READING: "a" * 64}, {READING: "b" * 64}

    for alike in ((before, before), (before,), (None,)):
        assert _over_definitions(*alike).assumptions == DETECTABLE_EFFECT_ASSUMPTIONS, alike
    for apart in ((before, after), (before, None), (None, None)):
        assert _over_definitions(*apart).assumptions == DETECTABLE_EFFECT_ASSUMPTIONS + _DEFINITIONS_POOLED, apart


def test_the_block_says_its_variance_pools_claim_cuts_where_the_runs_it_read_were_counted_under_two() -> None:
    """A claim cut is part of the definitions the planning read pools (#1439): two runs recording one definitions map
    whose cells were counted under two cuts are pooled across definitions, and under one cut they are not. A
    run whose later results alone were counted under another cut is read whole, never by its first result."""
    defined = {READING: "a" * 64}
    assert _over_definitions(defined, defined, cuts=(("v1",), ("v1",))).assumptions == DETECTABLE_EFFECT_ASSUMPTIONS
    assert (
        _over_definitions(defined, defined, cuts=(("v1",), ("v1", "v2"))).assumptions
        == DETECTABLE_EFFECT_ASSUMPTIONS + _DEFINITIONS_POOLED
    )


def test_a_lost_cell_read_first_never_hides_a_live_tally_from_the_planning_read() -> None:
    """A lost cell reads beside its siblings (``claim_definitions``), so the planning read keeps it apart from a tallied
    one: a run holding a stored-web tally, a live tally and a lost cell, the lost cell read first, reads as mixed beside
    a sibling run graded over stored searches alone; with stored-web tallies only, it reads as that sibling does."""
    graded = "c" * 64

    def planned(*cells: str) -> DetectableEffects:
        host = _host()
        for name, run_cells in (("run-0", cells), ("run-1", ("stored",) * 4)):
            run = make_eval_run(
                id=name,
                scope_id=SCOPE,
                template_id=TEMPLATE,
                candidate_model=f"model-{name}",
                status="completed",
                k_runs=2,
                test_case_ids=["c1", "c2"],
                measure_definitions={READING: "a" * 64},
            )
            host.storage.save_eval_run(run)
            for index, cell in enumerate(run_cells):
                tally = ClaimTally(
                    criterion_fingerprint=graded,
                    documents_declared=False,
                    units=1,
                    units_with_false=0,
                    session_claims=0,
                    web_stored=cell == "stored",
                )
                host.storage.save_eval_result(
                    make_eval_result(
                        id=f"{run.id}-{index}",
                        eval_run_id=run.id,
                        scope_id=SCOPE,
                        model=run.candidate_model,
                        test_case_id=f"c{index % 2 + 1}",
                        k_iteration=index // 2 + 1,
                        host_measures={READING: float(index)},
                        claim_tallies={} if cell == "lost" else {"answer.claims": tally},
                        claim_failures={"answer.claims": "unresolved_over_ceiling"} if cell == "lost" else {},
                        claim_fingerprints={"answer.claims": graded},
                        claim_cut=ClaimCut(segmentation="v1"),
                    )
                )
        return detectable_effects(host, SCOPE, TEMPLATE, n_cases=10, k_runs=2, n_arms=2)

    assert planned("lost", "stored", "live", "live").assumptions == DETECTABLE_EFFECT_ASSUMPTIONS + _DEFINITIONS_POOLED
    assert planned("lost", "stored", "stored", "stored").assumptions == DETECTABLE_EFFECT_ASSUMPTIONS


def test_the_launch_estimate_prints_one_line_per_reading() -> None:
    """Through the operation: earlier runs of the toy template give each reading its line."""
    fixture = ops_fixture()
    _store_history(
        fixture.host.eval_host.storage,
        {"m-0": {f"case-{index}": [1.0 + index, 1.5 + index, 0.8 + index] for index in range(4)}},
        template_id=toyhost_template().id,
        scope=TOYHOST_SCOPE,
    )
    arguments = LaunchArguments(
        template_id=toyhost_template().id, subject_id=TOYHOST_SUBJECT.subject_id, models=["m-1", "m-2"], k_runs=2
    )

    estimate = asyncio.run(launch_estimate(fixture.host, arguments, TOYHOST_SCOPE))

    block = estimate.detectable_effect
    assert block is not None and block.run_ids == ["run-m-0"] and block.k_runs == 2
    assert [effect.name for effect in block.effects if effect.delta is not None] == [READING]
    text = estimate_text(estimate)
    assert f"Holm over {block.family_size} comparison(s)" in text
    for effect in block.effects:
        if effect.delta is not None:
            assert f"- {effect.name}: with {block.n_cases} cases and 2 repeats this campaign can detect Δ ≥ " in text
        else:
            assert f"- {effect.name}: cannot estimate: {effect.cannot_estimate}" in text
    assert "assumes: the planned arms run the same cases" in text


class TestThePlanningReadIsHeldToTheReadBudget:
    """Every earlier run's results are read, and the planning fold keeps each one's values until every run is read, so
    past its budget (``PLANNING_READ_BUDGET``) the block is refused before any result is read. Two runs of 6 cases × 2:
    24 results by their matrices.

    The store calls pinned here are the engine path's (the store's narrowed reads hidden, :class:`EngineOnlyStore`):
    the planning read is one read of the runs' readings in the store's own order across them, which on that path reads
    every run's keys in one call, then the results by id a page at a time."""

    def _host(self) -> tuple[BatchRecordingStore, EvalHost]:
        store = BatchRecordingStore()
        host = replace(ops_fixture().host.eval_host, storage=EvalStorage(EngineOnlyStore(store)))
        by_case = {f"c{index}": [float(index), float(index) + 0.5] for index in range(6)}
        _store_history(host.storage, {"model-a": by_case, "model-b": by_case})
        store.clear()
        return store, host

    def test_one_result_past_the_budget_is_refused_reading_no_result(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store, host = self._host()
        monkeypatch.setattr(reads, "PLANNING_READ_BUDGET", 23)

        with pytest.raises(ValidationFailedError) as refused:
            detectable_effects(host, SCOPE, TEMPLATE, n_cases=6, k_runs=2, n_arms=2)

        assert refused.value.details == {"runs": 2, "results_estimated": 24, "result_budget": 23}
        assert refused.value.remedy.startswith("archive the template's earlier runs the plan need not read")
        assert store.typed_reads == [] and store.id_reads == [], "refused before any result was read"

    def test_at_the_budget_it_plans_as_before(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store, host = self._host()
        monkeypatch.setattr(reads, "PLANNING_READ_BUDGET", 24)

        block = detectable_effects(host, SCOPE, TEMPLATE, n_cases=6, k_runs=2, n_arms=2)

        assert block.run_ids == ["run-model-a", "run-model-b"] and _reading(block)
        assert all(keys_only for _, keys_only, _ in store.typed_reads), "no run was read whole"
        assert sum(store.id_reads) == 24

    def test_every_runs_results_are_one_read_of_readings(self) -> None:
        store, host = self._host()

        detectable_effects(host, SCOPE, TEMPLATE, n_cases=6, k_runs=2, n_arms=2)

        # On the engine path a read of readings in the store's order reads every run's keys in one call, then a page
        # of results by id.
        key_reads = [named for named, keys_only, _ in store.typed_reads if keys_only]
        assert [sorted(named) for named in key_reads] == [["run-model-a", "run-model-b"]], "every run's keys, once"
        assert store.id_reads == [24], "one page of results by id"

    def test_every_runs_keys_are_one_read(self) -> None:
        store, host = self._host()
        # Runs whose matrices promise far more results than they hold: their keys are one read, of every run named.
        for name, cases in (("wide-1", 2_000), ("wide-2", 2_000), ("wide-3", 2_000), ("past-the-bound", 6_000)):
            run = make_eval_run(
                id=f"run-{name}",
                scope_id=SCOPE,
                template_id=TEMPLATE,
                candidate_model=name,
                status="completed",
                k_runs=1,
                test_case_ids=[f"c{index}" for index in range(cases)],
            )
            host.storage.save_eval_run(run)
            for case in ("c0", "c1"):
                host.storage.save_eval_result(
                    make_eval_result(
                        id=f"{name}-{case}",
                        eval_run_id=run.id,
                        scope_id=SCOPE,
                        model=name,
                        test_case_id=case,
                        k_iteration=1,
                        host_measures={READING: 1.0},
                    )
                )
        estimate = {
            run.id: len(run.test_case_ids) * run.k_runs
            for run in host.storage.query_eval_runs(SCOPE)
            if run.template_id == TEMPLATE
        }
        store.clear()

        block = detectable_effects(host, SCOPE, TEMPLATE, n_cases=6, k_runs=2, n_arms=2)

        key_reads = [named for named, keys_only, _ in store.typed_reads if keys_only]
        assert len(key_reads) == 1, key_reads
        assert sorted(run for named in key_reads for run in named) == sorted(estimate), "every run's keys read once"
        assert sorted(block.run_ids) == sorted(estimate)

    def test_a_read_returning_more_than_its_runs_promised_past_the_budget_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, host = self._host()
        # Two cells past what run-model-a's matrix promises: 24 by the matrices, 26 stored.
        for extra in (3, 4):
            host.storage.save_eval_result(
                make_eval_result(
                    id=f"model-a-c0-{extra}",
                    eval_run_id="run-model-a",
                    scope_id=SCOPE,
                    model="model-a",
                    test_case_id="c0",
                    k_iteration=extra,
                    host_measures={READING: 1.0},
                )
            )
        monkeypatch.setattr(reads, "PLANNING_READ_BUDGET", 25)

        with pytest.raises(ValidationFailedError) as refused:
            detectable_effects(host, SCOPE, TEMPLATE, n_cases=6, k_runs=2, n_arms=2)

        assert refused.value.details == {
            "runs": 2,
            "results_estimated": 24,
            "result_budget": 25,
            "results_returned": 26,
        }
        # Counted as the read is walked, so the refusal comes once it is, a page of results at a time.
        assert store.id_reads == [26], "one page read, then refused"


class TestALaunchEstimatePastTheBudgetIsPricedAndSaysWhyItCannotPlan:
    """The price does not depend on the planning block, so a planning read past the budget is the block's disclosure,
    never a refusal of the estimate: the toy template's earlier runs hold 24 results by their matrices."""

    def _fixture(self) -> tuple[BatchRecordingStore, Any, LaunchArguments]:
        store = BatchRecordingStore()
        fixture = ops_fixture(store=store)
        by_case = {f"case-{index}": [1.0 + index, 1.5 + index] for index in range(6)}
        _store_history(
            fixture.host.eval_host.storage,
            {"m-0": by_case, "m-9": by_case},
            template_id=toyhost_template().id,
            scope=TOYHOST_SCOPE,
        )
        arguments = LaunchArguments(
            template_id=toyhost_template().id, subject_id=TOYHOST_SUBJECT.subject_id, models=["m-1", "m-2"], k_runs=2
        )
        return store, fixture, arguments

    def test_over_the_budget_it_is_priced_and_its_planning_block_says_why_reading_no_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, fixture, arguments = self._fixture()
        corpus = sum(
            len(run.test_case_ids) * run.k_runs
            for run in fixture.host.eval_host.storage.query_eval_runs(TOYHOST_SCOPE)
            if run.template_id == toyhost_template().id and not run.archived
        )
        within = asyncio.run(launch_estimate(fixture.host, arguments, TOYHOST_SCOPE))
        assert within.detectable_effect is not None and within.detectable_effect.run_ids, "it plans within the budget"
        monkeypatch.setattr(reads, "PLANNING_READ_BUDGET", corpus - 1)
        store.clear()

        estimate = asyncio.run(launch_estimate(fixture.host, arguments, TOYHOST_SCOPE))

        assert estimate.arms and estimate.arms == within.arms, "priced as within the budget"
        assert estimate.total_predicted_usd == within.total_predicted_usd
        assert estimate.would_launch == within.would_launch
        block = estimate.detectable_effect
        assert block is not None and block.effects == [] and block.run_ids == []
        assert block.cannot_estimate is not None
        assert f"hold about {corpus} results by their matrices, past the read tier's budget of {corpus - 1}" in (
            block.cannot_estimate
        )
        assert "archive the template's earlier runs the plan need not read" in block.cannot_estimate
        assert f"- cannot estimate: {block.cannot_estimate}" in estimate_text(estimate)
        assert store.row_reads() == [], "no result of the template's earlier runs was read"

    def test_a_direct_call_still_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, fixture, _ = self._fixture()
        monkeypatch.setattr(reads, "PLANNING_READ_BUDGET", 1)

        with pytest.raises(ValidationFailedError, match="detectable_effects would aggregate about"):
            detectable_effects(
                fixture.host.eval_host, TOYHOST_SCOPE, toyhost_template().id, n_cases=6, k_runs=2, n_arms=2
            )


def _peak(read: Callable[[], object]) -> int:
    """The peak memory ``read`` allocates above what was held before it, in bytes."""
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        read()
        return tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()


class TestThePlanningReadHoldsAPageNotTheHistory:
    """The planning block reads every result of every earlier run of the template: in a live history, dozens of runs
    of hundreds of results, each carrying tens of kilobytes verbatim. Read whole, they were all held at once (a 2 GB
    pod was killed twice on 2026-10-30 by launch estimates). Walked a page at a time, each result read down to its
    values before the next page, a history four times as long adds only those values: far less per result than one
    result weighs."""

    #: The characters of verbatim payload each stored result carries.
    PAYLOAD = 16_000

    def _runs(self, first: int, last: int) -> dict[str, dict[str, list[float]]]:
        return {
            f"model-{index:02d}": {f"c{case}": [case + index / 10, case + 0.5, case + 0.25] for case in range(10)}
            for index in range(first, last)
        }

    def test_four_times_the_history_adds_its_values_not_its_results(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The read pages by the reading seam's page (``READINGS_PAGE``, a thousand results), which this history would
        # fit in whole; a page of one run's results makes the history twelve pages, as a live history is many.
        monkeypatch.setattr(storage_module, "READINGS_PAGE", 30)
        host = _host()
        _store_history(host.storage, self._runs(0, 3), payload=self.PAYLOAD)

        def plan() -> DetectableEffects:
            return detectable_effects(host, SCOPE, TEMPLATE, n_cases=10, k_runs=3, n_arms=2)

        plan()
        short = _peak(plan)
        _store_history(host.storage, self._runs(3, 12), payload=self.PAYLOAD)
        block = plan()
        long = _peak(plan)

        assert len(block.run_ids) == 12 and _reading(block)
        added = 9 * 10 * 3
        # Held whole, each added result costs at least its payload; read down to its values, a small fraction of it.
        assert (long - short) / added < self.PAYLOAD / 4, (short, long)


class TestTheCrossRunRulesHoldAcrossPages:
    """The planning read keeps each result's values and applies what reads across runs once every run is read, so a
    rule decided by a later run reaches a result read pages earlier. Each result is its own page here."""

    @pytest.fixture(autouse=True)
    def _a_result_a_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(comparisons, "RUN_RESULTS_PAGE", 1)

    def _result(self, run: str, case: str, k: int, **fields: Any) -> EvalResult:
        return make_eval_result(
            id=f"{run}-{case}-{k}",
            eval_run_id=f"run-{run}",
            scope_id=SCOPE,
            model=run,
            test_case_id=case,
            k_iteration=k,
            **fields,
        )

    def test_a_miss_a_run_grading_otherwise_and_a_boundary_are_read_as_the_whole_history_reads_them(self) -> None:
        host = _host()
        refused = {"candidate_error": "refused", "host_measures": {}}
        boundary_tone = RubricScore(
            dim="conversation.tone", score=3, scale="ordinal", axis="boundary", judge_temperature=0.0
        )
        history = {
            # Read first: its failure on c1 is a miss only because run b, read last, classifies c1.
            # Its one page also scores conversation.tone as a boundary: a guardrail, however many capability scores of
            # it are read after.
            "c": [self._result("c", "c1", 1, **refused, rubric_scores=[boundary_tone])],
            # Classifies c0; its failure there is a miss.
            "a": [
                self._result("a", "c0", 1, host_measures={"match": True}),
                self._result("a", "c0", 2, host_measures={"match": True}),
                self._result("a", "c0", 3, **refused),
            ],
            # Classifies c1, but answers c0 without a verdict on its last page: it grades otherwise, so its failure on
            # c1 is no miss.
            "b": [
                self._result("b", "c1", 1, host_measures={"match": True}),
                self._result("b", "c1", 2, **refused),
                self._result("b", "c0", 1, host_measures={}),
            ],
        }
        runs = []
        for model, results in history.items():
            run = make_eval_run(
                id=f"run-{model}",
                scope_id=SCOPE,
                template_id=TEMPLATE,
                candidate_model=model,
                status="completed",
                k_runs=3,
                test_case_ids=["c0", "c1"],
            )
            host.storage.save_eval_run(run)
            runs.append(run)
            for result in results:
                host.storage.save_eval_result(result)
        # One walk, run by run in the runs' order, as the planning read hands its readings out.
        walked = (result for run in runs for result in history[run.candidate_model])

        readings = {reading.name: reading for reading in planning_readings(runs, walked, profile=host.profile)}

        assert readings["accuracy"].repeats == {
            "run-c": {"c1": [0.0]},
            "run-a": {"c0": [1.0, 1.0, 0.0]},
            "run-b": {"c1": [1.0]},
        }
        assert "conversation.tone" not in readings, "scored once as a boundary, on the first page read: a guardrail"


class TestARepeatsValueIsItsResultsSummaryMean:
    """A repeat's value in the planning read is its one result's mean of each measure, exactly as a summary states it:
    the read takes each mean without building the summary, so its arithmetic is held here to a summary built over the
    same result, a run of that one result in an assembled bundle (``run_summaries``). On the production-shaped corpus,
    whose results carry per-role usage rows (several observations of one measure in one result) beside scalars."""

    def test_on_the_production_shaped_corpus(self) -> None:
        corpus = hot_path_corpus(cases_per_run=2)
        storage, scope = corpus.host.storage, corpus.scope_id
        runs: list[EvalRun] = []
        results: dict[str, list[EvalResult]] = {}
        for run in storage.query_eval_runs(scope):
            for result in storage.query_eval_results_by_run(run.id, scope):
                # A failure is read as a miss across runs, and a faulted result is out of a scored summary: neither
                # is the arithmetic this pins.
                if harness_faulted(result) or candidate_failure_cause(result) is not None:
                    continue
                one = run.model_copy(
                    update={"id": f"{run.id}-{result.id}", "test_case_ids": [result.test_case_id], "k_runs": 1}
                )
                runs.append(one)
                results[one.id] = [result.model_copy(update={"eval_run_id": one.id})]
        campaign = make_campaign(
            scope_id=scope,
            subject_id=corpus.campaign.subject_id,
            template_id=corpus.template_ids[0],
            run_ids=[run.id for run in runs],
        )
        bundle = assemble_context_bundle(campaign, storage=ToyhostStorage(runs, results), profile=corpus.host.profile)
        stated = {
            summary.run_id: {measure.name: measure.mean for measure in summary.measures.measures}
            for summary in bundle.run_summaries
        }

        readings = planning_readings(
            runs, (result for run in runs for result in results[run.id]), profile=corpus.host.profile
        )

        compared = 0
        for reading in readings:
            if reading.reading != "measure":
                continue
            for run_id, by_case in reading.repeats.items():
                ((value,),) = by_case.values()
                assert value == stated[run_id][reading.name], (reading.name, run_id)
                compared += 1
        assert compared > len(runs), "more than one measure compared per result"
