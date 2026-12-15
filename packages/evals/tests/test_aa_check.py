"""The A/A check: the control run twice is read against itself as a check of the test setup, and its result says how
far the campaign's contrasts can be trusted.

A campaign holding the control, the control set up again (``replicate`` 2) and a candidate holds three cells: the two
arms' readings over the first set-ups, and the second set-up read only by the A/A check, never pooled into the control.
The check reads the two set-ups on every reading the contrasts read, paired by case, as one two-sided family
(``analysis/aa_check.py``), and each reading's result is a check of the rig:

- ``met`` only by an equivalence reading at the reading's declared margin, never without one;
- ``undecided`` where the two did not separate and equivalence is not shown;
- ``not_met`` with ``identical_arms_separated`` where they separated;
- ``insufficient`` with ``not_recorded`` for a candidate launched in another launch group, with
  ``identity_unrecorded`` where a side's identity is unrecorded, and ``not available`` with ``replayed`` where both
  sides replayed a recording.

The statistics are the family rule ``test_simulated_multiple_comparisons.py`` pins to its simulations; here the
checks the bundle publishes are pinned to that rule too, so ``test_simulated_aa_check.py`` stands for them.
"""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import pytest

from threetears.evals.analysis import AnalysisContextBundle, assemble_context_bundle
from threetears.evals.analysis.answer import shown_better
from threetears.evals.analysis.checks import Check
from threetears.evals.analysis.report_input import Contrast, ReportInput
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel import CampaignArm
from threetears.evals.kernel.host import HostProfile, MeasureRegistry
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.schema import REPLICATE, EvalResult, EvalRun
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.campaign_bundle_support import campaign_bundle
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.simulation_support import family_verdicts

CONTROL, CANDIDATE = "control-model", "candidate-model"

#: The readings the seeded campaigns carry, each with its better direction: a rate on 0 to 1, and a count.
READINGS = {"field_accuracy": True, "fields_stripped": False}
RANGES: dict[str, tuple[float, float]] = {"field_accuracy": (0.0, 1.0)}


def _profile(margin: float | None = None) -> HostProfile:
    """The toy host, field_accuracy declaring ``margin`` as its materiality threshold where one is given."""
    profile = toyhost_profile()
    if margin is None:
        return profile
    measures = tuple(
        descriptor.model_copy(update={"materiality_threshold": margin})
        if descriptor.name == "field_accuracy"
        else descriptor
        for descriptor in TOYHOST_MEASURES
    )
    return replace(profile, measures=MeasureRegistry(measures, families=profile.measures.families))


def seeded_aa_campaign(
    *,
    cases: int = 30,
    drift: float = 0.0,
    improvement: float = 0.25,
    noise: float = 1.0,
    seed: str = "aa",
    groups: tuple[str, str, str] = ("launch-1", "launch-1", "launch-1"),
    again: Mapping[str, Any] | None = None,
    every: Mapping[str, Any] | None = None,
    margin: float | None = None,
) -> tuple[AnalysisContextBundle, dict[tuple[str, str], dict[str, float]]]:
    """The control, the control set up again and a candidate, over ``cases`` cases, assembled.

    The candidate moves field_accuracy by ``improvement`` and the second set-up by ``drift``; ``noise`` scales each
    observation's own noise around its case's level. ``groups`` is each run's launch group, ``again`` the second
    set-up's other fields and ``every`` every run's.

    :return: The bundle, and each side's per-case means as written, by (side, reading).
    """
    rng = random.Random(seed)
    levels = {index: (rng.gauss(0.0, 0.08), rng.gauss(0.0, 1.0)) for index in range(cases)}
    sides = (("first", CONTROL, 1, 0.0), ("again", CONTROL, 2, drift), ("candidate", CANDIDATE, 1, improvement))
    runs: list[EvalRun] = []
    results: dict[str, list[EvalResult]] = {}
    written: dict[tuple[str, str], dict[str, float]] = {}
    for (side, model, replicate, shift), group in zip(sides, groups, strict=True):
        run = make_eval_run(
            **{
                "status": "completed",
                "candidate_model": model,
                "launch_group_id": group,
                "apparatus_settings": {REPLICATE: replicate},
                **(every or {}),
                **((again or {}) if side == "again" else {}),
            }
        )
        runs.append(run)
        members = []
        for index in range(cases):
            case = f"tc-{index:02d}"
            for repeat in (1, 2):
                accuracy = min(1.0, max(0.0, 0.6 + levels[index][0] + noise * rng.gauss(0.0, 0.05) + shift))
                stripped = 5.0 + levels[index][1] + noise * rng.gauss(0.0, 0.5)
                values = {"field_accuracy": round(accuracy, 6), "fields_stripped": round(stripped, 6)}
                for reading, value in values.items():
                    written.setdefault((side, reading), {}).setdefault(case, 0.0)
                    written[(side, reading)][case] += value / 2
                members.append(
                    make_eval_result(
                        id=f"{side}-{case}-{repeat}",
                        eval_run_id=run.id,
                        scope_id=run.scope_id,
                        model=model,
                        test_case_id=case,
                        k_iteration=repeat,
                        goal_state_outcomes=[],
                        cost_usd=None,
                        rubric_scores=[],
                        host_measures=values,
                    )
                )
        results[run.id] = members
    campaign = make_aspect_campaign(
        label="b",
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(merit_axes=["quality"]),
        question="is the candidate better?",
        asked_at=min(run.created_at for run in runs),
        control=CampaignArm(
            label="control", role="control", variant_key=fixture_variant_key(CONTROL), identity_version=IDENTITY_VERSION
        ),
        scope_id=runs[0].scope_id,
        name="the control run twice",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
    )
    bundle = assemble_context_bundle(campaign, storage=ToyhostStorage(runs, results), profile=_profile(margin))
    return bundle, written


def _on(bundle: AnalysisContextBundle, reading: str) -> list[Check]:
    return [check for check in bundle.checks if check.reading == f"measure:{reading}"]


class TestTheControlRunTwiceIsAnAACheckBesideTheQuestion:
    def test_its_second_set_up_is_read_by_the_check_and_never_pooled_into_the_control(self) -> None:
        bundle, _ = seeded_aa_campaign()

        assert sorted(cell.variant_key for cell in bundle.cells) == sorted(
            [fixture_variant_key(CONTROL), fixture_variant_key(CANDIDATE)]
        ), "the arms' readings are over the first set-ups: one cell each"
        assert {cell.n_observations for cell in bundle.cells} == {60}, "the second set-up pooled into neither"
        (family,) = bundle.multiple_comparisons.families
        (accuracy,) = [comparison for comparison in family.comparisons if comparison.name == "field_accuracy"]
        assert accuracy.contrast.variant_key == fixture_variant_key(CANDIDATE), "the candidate is the question"
        assert accuracy.verdict == "improved"
        assert {check.instrument for check in bundle.checks} == {"rig"}
        assert {check.against for check in bundle.checks} == {"identical_arms"}
        assert {check.reading for check in bundle.checks} == {f"measure:{name}" for name in READINGS}
        for check in bundle.checks:
            assert check.covers_arms == [fixture_variant_key(CANDIDATE)], "the control's covers its launch group"

    def test_the_checks_are_the_family_rule_over_the_two_set_ups_held_at_alpha(self) -> None:
        bundle, written = seeded_aa_campaign(drift=0.25, seed="rule")
        checks = sorted(bundle.checks, key=lambda check: check.reading or "")
        names = sorted(READINGS)
        expected = family_verdicts(
            [(written[("first", name)], written[("again", name)], READINGS[name]) for name in names],
            value_ranges=[RANGES.get(name) for name in names],
        )
        for check, name, rule in zip(checks, names, expected, strict=True):
            assert check.reading == f"measure:{name}"
            assert check.p_adjusted == pytest.approx(rule.p_adjusted, rel=1e-9, abs=1e-12), name
            separated = rule.verdict in ("improved", "regressed")
            assert (check.result == "not_met") == separated, name
            if check.interval is not None and rule.interval is not None:
                assert check.interval == pytest.approx(rule.interval, rel=1e-9, abs=1e-12), name
        assert _on(bundle, "field_accuracy")[0].result == "not_met", "the seeded drift reaches its branch"


class TestEachResult:
    def test_two_set_ups_that_separated_are_not_met_for_identical_arms_separated(self) -> None:
        bundle, _ = seeded_aa_campaign(drift=0.25)

        (check,) = _on(bundle, "field_accuracy")
        assert (check.result, check.reason) == ("not_met", "identical_arms_separated")
        assert check.delta is not None and check.delta > 0.2
        assert check.interval is not None and check.interval[0] > 0
        assert check.covers_arms == [fixture_variant_key(CANDIDATE)]

    def test_a_quiet_check_is_undecided_and_never_met_without_a_margin(self) -> None:
        bundle, _ = seeded_aa_campaign(cases=40, seed="quiet")

        assert {check.result for check in bundle.checks} == {"undecided"}
        assert {check.reason for check in bundle.checks} == {None}

    def test_it_is_met_only_by_an_equivalence_reading_at_a_declared_margin(self) -> None:
        # The bounded equivalence test holds its error on a coarse 0-1 rate at every n, and pays for it in cases: at
        # forty cases a ten-point margin is not yet shown, at eighty it is.
        undecided, _ = seeded_aa_campaign(cases=40, seed="quiet", noise=0.2, margin=0.1)
        assert _on(undecided, "field_accuracy")[0].result == "undecided"
        bundle, _ = seeded_aa_campaign(cases=80, seed="quiet", noise=0.2, margin=0.1)

        (accuracy,) = _on(bundle, "field_accuracy")
        assert accuracy.result == "met", "equivalent at its margin of 0.1"
        (stripped,) = _on(bundle, "fields_stripped")
        assert stripped.result == "undecided", "a reading with no declared margin is never met"

    def test_a_candidate_launched_in_another_group_is_not_covered(self) -> None:
        bundle, _ = seeded_aa_campaign(drift=0.25, groups=("launch-1", "launch-1", "launch-2"))

        assert bundle.checks, "the check is made, and says what it does not cover"
        for check in bundle.checks:
            assert (check.result, check.reason) == ("insufficient", "not_recorded")
            assert check.covers_arms == [fixture_variant_key(CANDIDATE)]
        assert _on(bundle, "field_accuracy")[0].delta is not None, "its figures are still shown one step down"

    def test_a_side_with_an_unrecorded_identity_sets_nothing_aside_and_is_never_quiet(self) -> None:
        bundle, _ = seeded_aa_campaign(drift=0.25, again={"measure_definitions": None})

        for check in bundle.checks:
            assert (check.result, check.reason, check.coordinate) == (
                "insufficient",
                "identity_unrecorded",
                "measure_definition",
            )
        (accuracy,) = _on(bundle, "field_accuracy")
        assert accuracy.delta is not None and accuracy.interval is not None, "the difference is shown, labelled"

    def test_two_replayed_set_ups_check_nothing(self) -> None:
        bundle, _ = seeded_aa_campaign(every={"cassette_mode": "replay"})

        for check in bundle.checks:
            assert check.result == "insufficient"
            assert check.state is not None and (check.state.state, check.state.reason) == ("not_available", "replayed")

    def test_a_campaign_with_no_second_set_up_holds_no_check(self) -> None:
        bundle, _ = seeded_aa_campaign(again={"apparatus_settings": {REPLICATE: 1}})

        assert bundle.checks == []
        assert {cell.n_observations for cell in bundle.cells} == {60, 120}, "two runs of one set-up pool as before"


class TestASeparatedCheckSetsTheCoveredImprovementsAside:
    """What a check of the rig does to the contrasts it covers, in the report input every reader reads."""

    def _read(self, **seeded: Any) -> ReportInput:
        bundle, _ = seeded_aa_campaign(**seeded)
        return report_input(campaign_bundle(bundle))

    def _accuracy(self, read: ReportInput) -> Contrast:
        (contrast,) = [contrast for contrast in read.contrasts if contrast.measure == "field_accuracy"]
        return contrast

    def test_an_improvement_beside_a_separated_check_is_set_aside_and_moves_no_standing(self) -> None:
        read = self._read(drift=0.25)

        contrast = self._accuracy(read)
        assert contrast.verdict == "improved", "the candidate's contrast is still read, its figures shown"
        assert contrast.aa is not None and contrast.aa.result == "not_met"
        assert contrast.state is not None
        assert (contrast.state.state, contrast.state.reason) == ("set_aside", "identical_arms_separated")
        raised = [caveat for caveat in read.caveat_list or () if caveat.reason == "identical_arms_separated"]
        assert raised and {caveat.state for caveat in raised} == {"set_aside"}
        assert not shown_better(read, contrast.arm), "a set-aside improvement moves no standing"

    def test_a_quiet_check_raises_no_caveat_and_sets_nothing_aside(self) -> None:
        read = self._read(seed="quiet-standing")

        contrast = self._accuracy(read)
        assert contrast.verdict == "improved"
        assert contrast.aa is not None and contrast.aa.result == "undecided", "the check is carried beside it"
        assert contrast.state is None
        assert not [caveat for caveat in read.caveat_list or () if caveat.reason == "identical_arms_separated"]
        assert shown_better(read, contrast.arm)

    def test_a_contrast_the_check_does_not_cover_is_never_set_aside_by_it(self) -> None:
        read = self._read(drift=0.25, groups=("launch-1", "launch-1", "launch-2"))

        contrast = self._accuracy(read)
        assert contrast.aa is not None and (contrast.aa.result, contrast.aa.reason) == ("insufficient", "not_recorded")
        assert contrast.state is None
        assert not [caveat for caveat in read.caveat_list or () if caveat.reason == "identical_arms_separated"]
