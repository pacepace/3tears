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
from typing import Any

import pytest

from threetears.evals.analysis import (
    AnalysisContextBundle,
    assemble_context_bundle,
    inspect_analysis_bundle,
    inspect_campaign_bundle,
)
from threetears.evals.analysis.bundle.assemble import assemble_aspects
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.analysis.caveats import REMEDY_OF_REASON
from threetears.evals.analysis.answer import shown_better
from threetears.evals.analysis.checks import Check
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report.figure_keys import resolve
from threetears.evals.analysis.report_input import Contrast, ReportInput
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.luck import luck_p
from threetears.evals.kernel import CampaignArm, RefusedInput
from threetears.evals.kernel.campaign import EvalCampaign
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
from packages.evals.tests.campaign_moment_support import CHECK, Launch, Moment, campaign_at, profile_accepting, raised
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.simulation_support import campaign_verdicts
from packages.evals.tests.writer_host_support import doc_analysis_over

CONTROL, CANDIDATE = "control-model", "candidate-model"

#: The readings the seeded campaigns carry, each with its better direction: a rate on 0 to 1, and a count.
READINGS = {"field_accuracy": True, "fields_stripped": False}
RANGES: dict[str, tuple[float, float]] = {"field_accuracy": (0.0, 1.0)}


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
    control_again: bool = True,
    candidate_drift: float | None = None,
    again_model: str = CONTROL,
) -> tuple[AnalysisContextBundle, dict[tuple[str, str], dict[str, float]]]:
    runs, results, written, campaign = _seeded(
        cases=cases,
        drift=drift,
        improvement=improvement,
        noise=noise,
        seed=seed,
        groups=groups,
        again=again,
        every=every,
        control_again=control_again,
        candidate_drift=candidate_drift,
        again_model=again_model,
    )
    bundle = assemble_context_bundle(campaign, storage=ToyhostStorage(runs, results), profile=profile_accepting(margin))
    return bundle, written


def _seeded(
    *,
    cases: int,
    drift: float,
    improvement: float,
    noise: float,
    seed: str,
    groups: tuple[str, str, str],
    again: Mapping[str, Any] | None,
    every: Mapping[str, Any] | None,
    control_again: bool,
    candidate_drift: float | None,
    again_model: str = CONTROL,
    label: str = "b",
) -> tuple[list[EvalRun], dict[str, list[EvalResult]], dict[tuple[str, str], dict[str, float]], EvalCampaign]:
    """The control, the control set up again and a candidate, over ``cases`` cases, assembled.

    The candidate moves field_accuracy by ``improvement`` and the second set-up by ``drift``; ``noise`` scales each
    observation's own noise around its case's level. ``groups`` is the launch group of the control's first set-up, its
    second and the candidate's set-ups, ``again`` the control's second set-up's other fields and ``every`` every
    run's. ``control_again`` False leaves the control's second set-up out; ``candidate_drift`` sets the candidate up
    a second time too, moved that far again from its first. ``again_model`` is the model the second set-up runs, the
    control's unless another arm's is named.

    :return: The bundle, and each side's per-case means as written, by (side, reading).
    """
    rng = random.Random(seed)
    levels = {index: (rng.gauss(0.0, 0.08), rng.gauss(0.0, 1.0)) for index in range(cases)}
    sides = [
        ("first", CONTROL, 1, 0.0, groups[0]),
        *([("again", again_model, 2, drift, groups[1])] if control_again else []),
        ("candidate", CANDIDATE, 1, improvement, groups[2]),
        *(
            [("candidate-again", CANDIDATE, 2, improvement + candidate_drift, groups[2])]
            if candidate_drift is not None
            else []
        ),
    ]
    runs: list[EvalRun] = []
    results: dict[str, list[EvalResult]] = {}
    written: dict[tuple[str, str], dict[str, float]] = {}
    for side, model, replicate, shift, group in sides:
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
                        id=f"{label}-{side}-{case}-{repeat}",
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
        label=label,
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
    return runs, results, written, campaign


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

    def test_the_checks_are_the_rule_that_calls_arms_over_the_two_set_ups(self) -> None:
        """Owner ruling, 2026-12-24: a gap between two set-ups of one arm is called as a gap between two arms is."""
        bundle, written = seeded_aa_campaign(drift=0.25, seed="rule")
        checks = sorted(bundle.checks, key=lambda check: check.reading or "")
        names = sorted(READINGS)
        expected = campaign_verdicts(
            [(written[("first", name)], written[("again", name)], READINGS[name]) for name in names],
            value_ranges=[RANGES.get(name) for name in names],
            share=0.5,
        )
        for check, name, rule in zip(checks, names, expected, strict=True):
            assert check.reading == f"measure:{name}"
            assert check.p_adjusted == pytest.approx(rule.p_adjusted, rel=1e-9, abs=1e-12), name
            separated = rule.verdict in ("improved", "regressed")
            assert (check.result == "not_met") == separated, name
            if check.interval is not None and rule.interval is not None:
                assert check.interval == pytest.approx(rule.interval, rel=1e-9, abs=1e-12), name
        assert _on(bundle, "field_accuracy")[0].result == "not_met", "the seeded drift reaches its branch"

    def test_each_check_says_how_often_luck_alone_would_set_its_two_copies_that_far_apart(self) -> None:
        bundle, written = seeded_aa_campaign(cases=12, seed="luck")
        for name in READINGS:
            first, again = written[("first", name)], written[("again", name)]
            cases = sorted(first)
            expected = luck_p([first[case] for case in cases], [again[case] for case in cases], paired=True)
            (check,) = _on(bundle, name)
            assert check.luck == pytest.approx(expected), name
            assert check.luck is not None and 0.0 < check.luck <= 1.0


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


class TestACheckSeparatesWhereACallWouldBeMade:
    """What a check stays quiet on, it vouches for. So a gap that is called between two arms separates two set-ups of one
    (owner ruling, 2026-12-24), and one that is not called does not."""

    def _of_the_same_gap(self, up: int, **stands: Any) -> Moment:
        """The control, the control set up again and v2, both of which pass ``up`` more cases than the first."""
        again = {name: stands.pop(name) for name in ("status", "landed") if name in stands}
        return campaign_at(
            [
                Launch("production", raised(0), group="g"),
                Launch("production", raised(up), replicate=2, group="g", **again),
                Launch("v2", raised(up), group="g"),
            ],
            **stands,
        )

    def _separated(self, moment: Moment) -> bool:
        return any(check.reason == "identical_arms_separated" for check in moment.bundles["billing"].checks)

    @pytest.mark.parametrize("asked", [{}, {"asks": ["cost"]}, {"two_checks": True}, {"planned": 1}], ids=str)
    def test_the_same_gap_is_called_on_an_arm_and_on_the_set_up_alike(self, asked: dict[str, Any]) -> None:
        read = [self._of_the_same_gap(up, **asked) for up in range(4, 11)]

        called = [moment.row().reading == "better" for moment in read]
        assert [self._separated(moment) for moment in read] == called
        assert {True, False} == set(called), "the gaps reach both sides of the call"

    def test_a_reading_that_decides_nothing_states_its_figures_and_never_separates(self) -> None:
        checks = self._of_the_same_gap(12, two_checks=True).bundles["billing"].checks

        lead, decides = (
            next(check for check in checks if check.reading == name)
            for name in (f"measure:goal_state:{CHECK}", "trial:passed")
        )
        assert (decides.result, decides.reason) == ("not_met", "identical_arms_separated")
        assert (lead.result, lead.reason, lead.p_adjusted) == ("undecided", None, None)
        assert (lead.delta, lead.luck) == (decides.delta, decides.luck), "the same trials, read as a lead"

    def test_nothing_separates_past_the_looks_the_design_plans(self) -> None:
        def read(planned: int) -> Moment:
            return campaign_at(
                [
                    Launch("production", raised(0), group="g"),
                    Launch("production", raised(12), replicate=2, group="g"),
                    Launch("v2", raised(12), group="g"),
                    Launch("v2", raised(12), at=60.0),
                ],
                planned=planned,
            )

        assert self._separated(read(2))
        assert not self._separated(read(1)), "the plan of one look is spent"

    @pytest.mark.parametrize("launched", [(), (60.0,), (60.0, 120.0)], ids=len)
    def test_a_late_version_s_looks_take_nothing_from_the_check(self, launched: tuple[float, ...]) -> None:
        """The calls leave a late version's looks out, so the check that speaks for them does too."""
        moment = campaign_at(
            [
                Launch("production", raised(0), group="g"),
                Launch("production", raised(9), replicate=2, group="g"),
                Launch("v2", raised(9), group="g"),
                *(Launch("v9", raised(9), at=at) for at in launched),
            ],
            planned=1,
        )

        assert moment.row().reading == "better"
        assert self._separated(moment), "a call this gap makes is one the check warns about"

    def test_nothing_separates_while_a_set_up_has_trials_to_come(self) -> None:
        assert self._separated(self._of_the_same_gap(12))
        assert not self._separated(self._of_the_same_gap(12, status="running", landed=16))


class TestASecondSetUpWithNothingToReadAgainst:
    """A pair with no first set-up under its context is read against nothing, in one ``insufficient`` check whose
    reason says which absence it is (owner ruling 2026-12-15)."""

    def test_first_set_ups_under_another_rig_are_a_split_on_the_rig(self) -> None:
        bundle, _ = seeded_aa_campaign(again={"apparatus_settings": {REPLICATE: 2, "grader_version": "v2"}})

        (check,) = bundle.checks
        assert (check.result, check.reason, check.coordinate) == ("insufficient", "split", "rig")
        assert REMEDY_OF_REASON["split"] == "rerun_on_one_cell"

    def test_an_arm_with_no_first_set_up_is_not_recorded(self) -> None:
        bundle, _ = seeded_aa_campaign(again_model="third-model")

        (check,) = bundle.checks
        assert (check.result, check.reason, check.coordinate) == ("insufficient", "not_recorded", None)
        assert check.covers_arms == [fixture_variant_key("third-model")], "named, and spoken for by nothing"


class TestOneFamilyOverEveryAspect:
    """The control run twice on two aspects is one pair: its readings on both are corrected together, once, apart from the
    comparisons the campaign is decided on, which are one family of their own (owner ruling, 2026-12-24)."""

    def _two_aspects(self, drifts: tuple[float, float]) -> tuple[EvalCampaign, ToyhostStorage, list[Any]]:
        parts = [
            _seeded(
                cases=30,
                drift=drift,
                improvement=0.25,
                noise=1.0,
                seed=f"two-{label}",
                groups=("launch-1", "launch-1", "launch-1"),
                again=None,
                every=None,
                control_again=True,
                candidate_drift=None,
                label=label,
            )
            for label, drift in zip(("a", "b"), drifts, strict=True)
        ]
        (runs_a, results_a, written_a, campaign_a), (runs_b, results_b, written_b, campaign_b) = parts
        campaign = campaign_a.model_copy(update={"aspects": [*campaign_a.aspects, *campaign_b.aspects]})
        storage = ToyhostStorage([*runs_a, *runs_b], {**results_a, **results_b})
        return campaign, storage, [written_a, written_b]

    def test_each_aspect_s_checks_are_called_together_over_both(self) -> None:
        campaign, storage, written = self._two_aspects((0.0, 0.25))

        bundles = assemble_aspects(campaign, storage=storage, profile=toyhost_profile())

        names = sorted(READINGS)
        expected = iter(
            campaign_verdicts(
                [(held[("first", name)], held[("again", name)], READINGS[name]) for held in written for name in names],
                value_ranges=[RANGES.get(name) for _ in written for name in names],
                share=0.5,
            )
        )
        for bundle in bundles:
            for check, name in zip(sorted(bundle.checks, key=lambda c: c.reading or ""), names, strict=True):
                rule = next(expected)
                assert check.reading == f"measure:{name}"
                assert check.p_adjusted == pytest.approx(rule.p_adjusted, rel=1e-9, abs=1e-12), (bundle.aspect, name)
        assert _on(bundles[1], "field_accuracy")[0].result == "not_met", "the drifted aspect separates"

    def test_the_aspects_contrasts_are_one_family_and_one_assembled_alone_calls_nothing_and_holds_no_check(
        self,
    ) -> None:
        campaign, storage, _ = self._two_aspects((0.0, 0.25))

        together = assemble_aspects(campaign, storage=storage, profile=toyhost_profile())
        alone = [
            assemble_context_bundle(campaign, aspect=label, storage=storage, profile=toyhost_profile())
            for label in ("a", "b")
        ]

        for joined, single in zip(together, alone, strict=True):
            (family,), (own,) = joined.multiple_comparisons.families, single.multiple_comparisons.families
            assert family.family_size == 2 * len(family.comparisons), "both aspects' readings, and no check"
            assert {one.p_adjusted for one in own.comparisons} == {None}
            assert {one.interval for one in own.comparisons} == {None}
            assert {one.verdict for one in own.comparisons} == {"not_separated"}
            assert own.disclosure == (
                "This aspect was read on its own, and its campaign calls every aspect's rows together, so nothing is "
                "called here."
            )
            assert single.checks == [], "the family is the campaign's: an aspect read alone cannot hold it"
            assert joined.checks

    def test_inspecting_one_aspect_shows_its_checks_as_the_campaign_bundle_has_them(self) -> None:
        """An operator inspecting an aspect whose improvement the report set aside sees the check that set it aside
        (#1524), for the campaign as it stands and for a stored analysis' input alike."""
        campaign, corpus, _ = self._two_aspects((0.0, 0.25))
        host = toyhost_host(profile=toyhost_profile())
        for run in corpus.load_eval_runs(campaign.run_ids, campaign.scope_id):
            host.storage.save_eval_run(run)
            for result in corpus.query_eval_results_by_run(run.id, campaign.scope_id):
                host.storage.save_eval_result(result)
        host.storage.save_campaign(campaign)
        analysis, _insights = doc_analysis_over(assemble_campaign_bundle(host, campaign.id, campaign.scope_id))
        host.storage.save_analysis(analysis)

        for joined in assemble_campaign_bundle(host, campaign.id, campaign.scope_id).aspects:
            now = inspect_campaign_bundle(host, campaign.id, campaign.scope_id, aspect=joined.aspect)
            stored = inspect_analysis_bundle(host, analysis.id, campaign.scope_id, aspect=joined.aspect)
            assert joined.checks
            assert now.bundle.checks == stored.bundle.checks == joined.checks
            assert stored.reproduces_generation is True, "the checks move no fingerprint"
        with pytest.raises(RefusedInput, match="has 2 aspects"):
            inspect_campaign_bundle(host, campaign.id, campaign.scope_id)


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
        # The contrast sets its improvement aside; the check's own caveat (kind `aa_check`, #1550) states the check.
        raised = [
            caveat
            for caveat in read.caveat_list or ()
            if caveat.reason == "identical_arms_separated" and caveat.kind != "aa_check"
        ]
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

    def test_a_contrast_s_keys_read_the_check_beside_it_and_none_where_no_arm_ran_twice(self) -> None:
        read = self._read(cases=40, seed="quiet")
        contrast = self._accuracy(read)
        assert contrast.aa is not None and contrast.aa.luck is not None
        stem = f"contrast.{contrast.arm}.field_accuracy"
        assert resolve(f"{stem}.aa_delta", read).value == contrast.aa.delta
        assert resolve(f"{stem}.aa_luck", read).value == contrast.aa.luck

        once = self._read(control_again=False)
        with pytest.raises(UnstatedFigure, match="set up twice"):
            resolve(f"contrast.{self._accuracy(once).arm}.field_accuracy.aa_delta", once)

    def test_a_contrast_the_check_does_not_cover_is_never_set_aside_by_it(self) -> None:
        read = self._read(drift=0.25, groups=("launch-1", "launch-1", "launch-2"))

        contrast = self._accuracy(read)
        assert contrast.aa is not None and (contrast.aa.result, contrast.aa.reason) == ("insufficient", "not_recorded")
        assert contrast.state is None
        assert not [caveat for caveat in read.caveat_list or () if caveat.reason == "identical_arms_separated"]

    def test_a_candidate_run_twice_alone_sets_its_own_improvement_aside(self) -> None:
        read = self._read(control_again=False, candidate_drift=-0.25)

        contrast = self._accuracy(read)
        assert contrast.aa is not None and contrast.aa.covers_arms == [fixture_variant_key(CANDIDATE)]
        assert contrast.state is not None and contrast.state.reason == "identical_arms_separated"
        assert not shown_better(read, contrast.arm)

    @pytest.mark.parametrize(
        "groups",
        [("launch-1", "launch-1", "launch-1"), ("launch-1", "launch-1", "launch-2")],
        ids=["the control's check is quiet", "the control's check is in another launch group"],
    )
    def test_the_candidate_s_own_separated_check_is_not_hidden_by_the_control_s(
        self, groups: tuple[str, str, str]
    ) -> None:
        """Both arms run twice and two checks cover the candidate's contrast: the control's, quiet or not covering it
        in its launch group, and the candidate's own, separated. The separated one is the contrast's check."""
        bundle, _ = seeded_aa_campaign(drift=0.0, candidate_drift=-0.25, groups=groups, seed="both-twice")
        covering = [
            check
            for check in bundle.checks
            if check.reading == "measure:field_accuracy" and fixture_variant_key(CANDIDATE) in check.covers_arms
        ]
        assert sorted(check.result for check in covering) == sorted(
            ["not_met", "undecided" if groups[2] == "launch-1" else "insufficient"]
        ), "two checks cover the candidate"

        contrast = self._accuracy(report_input(campaign_bundle(bundle)))

        assert contrast.aa is not None and contrast.aa.reason == "identical_arms_separated"
        assert contrast.state is not None and contrast.state.reason == "identical_arms_separated"


class TestEveryRunIsCounted:
    def test_a_second_set_up_is_listed_among_the_bundle_s_runs(self) -> None:
        """Read only by the A/A check, but a member of the campaign all the same: whoever counts its runs counts it."""
        bundle, _ = seeded_aa_campaign()

        assert len(bundle.run_ids) == 3
        assert len(bundle.run_summaries) == 2, "the arms are summarised over their first set-ups"
        assert len(campaign_bundle(bundle).run_ids) == 3
