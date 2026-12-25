"""A claim that one arm passes more often than another stands only where no trial of unknown pass could undo it.

A trial that failed a check of its pass has failed, whatever else went unread. One that failed none and lacks one, a check
nobody recorded or a judging that could not tell or was never asked, is **unknown**: counted by no pass rate, it may have
passed or failed. An arm read less than another otherwise read better or worse for that alone: two arms of equal truth came
out "likely better" in up to two draws of five. So every claim of direction on the pass is read with each arm's unknown
trials counted against it, the better arm's failed and the other's passed, and with the reverse, and stands only where it
holds both ways: the contrast and its luck, the aspect's row, the pass floor, the gate, an arm set up twice, two arms with no
control, pass^k against a bar and one option ahead of another on it.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``bundle.comparisons``: ``_read_both_ways`` returning the reading as it came; reading the extremes the wrong way round;
  ``unknown_passes_of`` holding none for a judging a pass lacks; ``ReadingCounts.trials`` leaving the unknown out.
- ``floors.RateReading.interval_at``: reading the graded trials alone.
- ``comparison_luck.luck_read``: keeping the graded trials' luck.
- ``frontier``: the interval over the graded attempts alone; dominance read on them alone.
- ``campaign_readings``: a row or a pair of arms read without ``held_open``.
- ``page.build_campaign_report``: a headline that never says why.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace

import pytest

from packages.evals.tests.aspect_support import redeclared
from packages.evals.tests.factories import fixture_variant_key
from packages.evals.tests.pass_checks_support import (
    BRISK,
    CITED,
    FILED,
    RESOLVES,
    STEADY,
    asked_campaign,
    campaign_of,
    cited_where_filed,
    code_page,
    read_alike,
)
from packages.evals.tests.report_doc_support import converted_doc, snapshot_of
from threetears.evals.analysis import build_code_only_report, campaign_readings, gate_verdicts
from threetears.evals.analysis.bundle.deciding import Deciding
from threetears.evals.analysis.bundle.comparisons import identical_arms_family, identical_arms_readings
from threetears.evals.analysis.campaign_bundle import CampaignBundle, build_campaign_bundle
from threetears.evals.analysis.caveats import caveat_list
from threetears.evals.analysis.floors import FloorStatus
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import ChangeLuck, contrast_luck
from threetears.evals.analysis.report.parts.full_results import every_table
from threetears.evals.analysis.report_input import Contrast, ReportInput, UnknownTrials
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import BarOverride, CampaignArm, RateDrop
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.metrics import FRONTIER_RANKING_MEASURE
from threetears.evals.kernel.report_doc import ReportDoc
from threetears.evals.kernel.scoring import PassStandard, case_pass_checks
from threetears.evals.schema.models import EvalResult, EvalRun

#: A campaign whose report an analyst wrote.
_WRITTEN = "prototype5/kairo"

Trials = Callable[..., list[EvalResult]]


def _asked(trials: Trials, *declared: str) -> tuple[EvalCampaign, CampaignBundle, ReportInput, Contrast]:
    """The campaign asking whether ``brisk`` is better over ``trials``, its report input and its contrast on the pass,
    the check's own where the pass is that one check."""
    campaign, bundle = campaign_of(asked_campaign(declared, asked=True, trials=trials))
    held = report_input(bundle, counted=True)
    alone = declared[0] if len(declared) == 1 else None
    (contrast,) = (one for one in held.contrasts if one.kind == "trial" or one.measure == alone)
    return campaign, bundle, held, contrast


def _luck_decides_nothing(contrast: Contrast) -> bool:
    """Whether no luck is given, the arm reading ahead with the unknown trials counted one way and behind the other, or
    luck gives a gap like it more than one time in ten."""
    if contrast.luck is None:
        return contrast.unknown_passes is not None and contrast.unknown_passes.opposed
    return contrast.luck > 0.1


def _headline(campaign: EvalCampaign, bundle: CampaignBundle) -> str:
    return next(line for line in code_page(campaign, bundle).splitlines() if line.startswith("**Pass rate: "))


@pytest.mark.parametrize("short", [STEADY, BRISK])
@pytest.mark.parametrize(
    ("unread", "declared", "cause"),
    [
        ("check", (FILED, CITED), "pass_unread"),
        ("cannot_tell", (FILED, RESOLVES), "judge_cannot_tell"),
        ("cannot_tell", (), "judge_cannot_tell"),
        ("cost_cap", (FILED, RESOLVES), "cost_cap"),
        ("cost_cap", (), "cost_cap"),
    ],
)
def test_two_like_arms_one_read_less_are_called_neither_way(
    unread: str, declared: tuple[str, ...], cause: str, short: str
) -> None:
    """Both arms file on three cases in four, and one is not read on the rest of its pass on three trials in ten: its
    failures stay failures, so its own rate falls, and no page says it is worse or the other better."""
    trials = read_alike(160, short=short, share=0.3, seed=7, unread=unread)
    campaign, bundle, held, contrast = _asked(trials, *declared)

    row = held.scoreboard[short]
    unknown = row.lost[cause]
    assert row.lost == {cause: unknown} and row.usable == 160 - unknown and unknown > 30
    assert contrast.verdict == "not_separated"
    read = contrast_luck(held, contrast)
    assert read is not None and read.undecided and read.verdict() == "undecided"
    assert [reading.reading for reading in held.aspects[0].readings] == ["unclear"]
    said = f"{unknown} of {short}'s 160 trials were not read on every check, enough to change this"
    page = code_page(campaign, bundle)
    assert f"undecided: {said}." in _headline(campaign, bundle), "the headline says why"
    assert f"Pass rate: {said}." in page, "and so does the table of comparisons"
    tables = every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
    cells = [cell.text for table in tables for row in table.rows for cell in row.values()]
    assert any(said in cell for cell in cells), "and the appendix"


@pytest.mark.parametrize(
    ("luck", "without", "said", "reason"),
    [
        pytest.param(0.3, 0.001, "no clear difference", True, id="they_weaken_a_clear_gap"),
        pytest.param(0.6, 0.001, "undecided", True, id="they_leave_nothing_of_a_clear_gap"),
        pytest.param(0.6, 0.3, "undecided", True, id="they_leave_nothing_of_a_weak_lean"),
        pytest.param(0.3, 0.2, "no clear difference", False, id="a_weak_lean_stays_one"),
        pytest.param(0.9, 0.6, "no clear difference", False, id="there_was_no_lean"),
    ],
)
def test_unknown_trials_are_the_reason_only_where_they_take_a_lean_away(
    luck: float, without: float, said: str, reason: bool
) -> None:
    """Undecided is not "no clear difference": the trials that were read lean one way, and the others hold it open."""
    unknown = UnknownTrials(arm=48, arm_ran=160, control=0, control_ran=160, luck_without=without)
    read = ChangeLuck(luck=luck, better=False, up=False, unknown=unknown)

    assert read.verdict("brisk") == said
    assert (read.unknown_said("brisk", "steady") is not None) is reason


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("short", [STEADY, BRISK])
def test_a_draw_of_two_like_arms_is_not_called_for_the_one_read_more(short: str, seed: int) -> None:
    """Each trial drawn at three in four over 400 cases, one arm not read on whether it cited on 30%: read on the trials
    whose pass is known alone, most such draws came out "likely" or "clearly" a difference."""
    _, _, held, contrast = _asked(read_alike(400, short=short, share=0.3, seed=seed, drawn=True), FILED, CITED)

    assert contrast.verdict == "not_separated" and _luck_decides_nothing(contrast)
    assert [reading.reading for reading in held.aspects[0].readings] == ["unclear"]


@pytest.mark.parametrize("declared", [(FILED, CITED), (CITED,)])
def test_a_check_recorded_only_where_the_arm_acts_makes_no_worse_arm_better(declared: tuple[str, ...]) -> None:
    """``brisk`` files on four cases in ten and cites whenever it does; ``steady`` files on all and cites on three in
    four. Whether it cited is recorded only on a reply that filed. Losing each trial without it left ``brisk`` its passes
    alone, "clearly better" at 40% against 75%."""
    _, _, held, contrast = _asked(cited_where_filed(160, brisk=0.4, steady=0.75, seed=7), *declared)

    assert held.scoreboard[STEADY].passed == 120 and held.scoreboard[BRISK].passed == 64
    if FILED in declared:
        assert (held.scoreboard[BRISK].usable, held.scoreboard[BRISK].lost) == (160, {}), "it failed the rest"
        assert contrast.verdict == "regressed" and contrast.delta == pytest.approx(-0.35)
        assert "pass_check_unread" not in {one.kind for one in caveat_list(held)}, "no pass rate leaves a trial out"
    else:
        assert held.scoreboard[BRISK].lost == {"pass_unread": 96}, "nothing says how the rest ended"
        assert contrast.verdict == "not_separated" and contrast.luck is None and _luck_decides_nothing(contrast)
        why = "96 of brisk's 160 trials were not read on every check, enough to change this"
        assert held.aspects[0].readings[0].why == why, "read alone, those trials would have called it better"
    readings = [reading.reading for reading in held.aspects[0].readings]
    assert readings == (["worse"] if FILED in declared else ["unclear"])


@pytest.mark.parametrize("unread", ["check", "cannot_tell"])
def test_a_large_gap_with_a_few_unknown_trials_still_reads_better(unread: str) -> None:
    trials = read_alike(160, short=BRISK, share=0.05, seed=7, unread=unread, rates=(0.4, 0.75))
    declared = (FILED, CITED) if unread == "check" else (FILED, RESOLVES)
    campaign, bundle, held, contrast = _asked(trials, *declared)

    unknown = held.scoreboard[BRISK].lost
    assert sum(unknown.values()) > 3 and contrast.unknown_passes is not None
    assert contrast.verdict == "improved" and contrast.luck is not None and contrast.luck < 0.01
    assert [reading.reading for reading in held.aspects[0].readings] == ["better"]
    assert "not read on every check, enough to change this" not in _headline(campaign, bundle)


def test_a_floor_on_the_pass_is_not_held_by_the_trials_nobody_read() -> None:
    """Both arms pass alike, so on the trials read ``brisk`` is shown within ten points of ``steady``; three in ten of its
    trials are unknown, and would take it past them."""

    def read(share: float) -> FloorStatus:
        trials = read_alike(400, short=BRISK, share=share, seed=7, rates=(0.97, 0.97))
        asked = asked_campaign((FILED, CITED), asked=True, floors=[RateDrop(max_points=10)], trials=trials)
        (floor,) = campaign_of(asked)[1].readings.floors
        return floor

    held_open, whole = read(0.3), read(0)
    assert whole.status == "held" and whole.decision.unknown_passes is None
    assert held_open.status == "unclear"
    counts = held_open.decision.unknown_passes
    assert counts is not None and counts[0] == (0, 400) and counts[1][0] > 100
    why = held_open.reason("the pass rate", control=STEADY)
    assert f"{counts[1][0]} of brisk's 400 trials were not read on every check, enough to change this" in why


def test_a_gate_fails_on_a_worse_arm_and_never_on_the_trials_nobody_read() -> None:
    """``brisk`` files on three in four as ``steady`` does and is not read on three in ten: read alone its rate is lower,
    strong evidence that it is worse. An arm truly at four in ten against three in four fails the gate all the same."""

    def gated(trials: Trials) -> str:
        _, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, trials=trials))
        (aspect,) = bundle.aspects
        report = build_code_only_report(
            aspect, assembled_at="2026-12-24T00:00:00+00:00", arm_labels=bundle.readings.arm_labels()
        )
        return gate_verdicts([one for one in report.verdicts if one.reading == "trial"]).outcome

    assert gated(read_alike(400, short=BRISK, share=0.3, seed=7)) == "undecided"
    assert gated(cited_where_filed(160, brisk=0.4, steady=0.75, seed=7)) == "failed"


def test_an_arm_set_up_twice_is_not_told_from_itself_by_the_trials_nobody_read() -> None:
    asked = asked_campaign((FILED, CITED), asked=True, trials=read_alike(400, short=BRISK, share=0.3, seed=7))
    bundle = asked.bundle()
    declared = (FILED, CITED)
    first, again = (
        asked.storage.query_eval_results_by_run(id, asked.campaign.scope_id) for id in asked.campaign.aspects[0].run_ids
    )
    tested = identical_arms_readings(
        bundle.declared,
        (("v", "first"), first),
        (("v", "again"), again),
        [],
        catalog=bundle.measure_catalog,
        measures_judged=[],
        profile=asked.profile,
        standard=PassStandard(
            threshold=4,
            catalog=bundle.measure_catalog,
            pass_checks=frozenset(declared),
            case_checks=case_pass_checks([*first, *again], catalog=bundle.measure_catalog, pass_checks=declared),
        ),
        deciding=Deciding("pass_rate", asked=True),
    )
    (corrected,) = identical_arms_family([tested])
    (passed,) = (one for one in corrected if one.reading == "trial")

    assert passed.verdict == "not_separated" and passed.unknown_passes is not None


def test_two_arms_with_no_control_are_told_apart_only_where_the_unknown_trials_cannot_change_it() -> None:
    def ahead(trials: Trials) -> tuple[str | None, Contrast]:
        asked = asked_campaign((FILED, CITED), asked=True, trials=trials)
        named = [arm.model_copy(update={"role": "candidate"}) for arm in asked.campaign.arms]
        chosen = replace(asked, campaign=asked.campaign.model_copy(update={"arms": named}))
        bundle = chosen.bundle()
        arms = [
            CampaignArm(identity_version=IDENTITY_VERSION, label=arm, role="candidate", variant_key=key)
            for arm, key in sorted(((one, fixture_variant_key(one)) for one in (STEADY, BRISK)), key=lambda one: one[1])
        ]
        readings = campaign_readings(chosen.campaign, {bundle.aspect: bundle}, arms=arms)
        held = report_input(
            build_campaign_bundle(chosen.campaign, [bundle], arms=arms, readings=readings), counted=True
        )
        (pair,), (contrast,) = readings.pairs, (one for one in held.exploratory if one.kind == "trial")
        return pair.ahead_label, contrast

    label, contrast = ahead(read_alike(400, short=STEADY, share=0.3, seed=7))
    assert label is None and contrast.luck is None and contrast.unknown_passes is not None
    assert (contrast.unknown_passes.arm_ran, contrast.unknown_passes.control_ran) == (400, 400)
    label, contrast = ahead(read_alike(400, short=STEADY, share=0.02, seed=7, rates=(0.4, 0.75)))
    assert label == BRISK and contrast.luck is not None and contrast.luck < 0.01


def _bar_on_the_pass(trials: Trials, threshold: float) -> dict[str, str | None]:
    """How each arm's pass^k stands against a bar, by arm."""
    asked = asked_campaign((FILED, CITED), asked=True, trials=trials)
    bar = BarOverride(measure_id=FRONTIER_RANKING_MEASURE, threshold=threshold, direction="higher_is_better")
    (subject,) = replace(asked, campaign=redeclared(asked.campaign, design={"bars": [bar]})).bundle().frontier.subjects
    return {point.model: point.bar_decision for point in subject.points}


def test_a_bar_on_pass_k_is_met_or_missed_only_where_the_unknown_trials_cannot_change_it() -> None:
    clears = read_alike(160, short=BRISK, share=0.3, seed=7, rates=(1.0, 1.0))
    assert _bar_on_the_pass(clears, 0.9) == {STEADY: "cleared", BRISK: "undecided"}
    few = read_alike(160, short=BRISK, share=0.02, seed=7, rates=(1.0, 1.0))
    assert _bar_on_the_pass(few, 0.9) == {STEADY: "cleared", BRISK: "cleared"}
    misses = read_alike(400, short=BRISK, share=0.3, seed=7, rates=(0.75, 0.75))
    assert _bar_on_the_pass(misses, 0.72)[BRISK] == "undecided", "missed on the trials read alone"
    assert _bar_on_the_pass(misses, 0.95) == {STEADY: "missed", BRISK: "missed"}


def test_one_option_is_ahead_of_another_on_pass_k_only_where_the_unknown_trials_cannot_change_it() -> None:
    """Read on pass^k alone, no cost or time recorded."""

    def unpriced(trials: Trials) -> Trials:
        def of(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
            bare = {"cost_usd": None}
            return [trial.model_copy(update=bare) for trial in trials(run, candidate=candidate)]

        return of

    def dominated(trials: Trials) -> list[str]:
        asked = asked_campaign((FILED, CITED), asked=True, trials=unpriced(trials))
        (subject,) = asked.bundle().frontier.subjects
        return [point.model for point in subject.points if point.dominated]

    assert dominated(read_alike(400, short=BRISK, share=0.3, seed=7, rates=(0.75, 0.7))) == []
    assert dominated(read_alike(160, short=BRISK, share=0.02, seed=7, rates=(0.9, 0.4))) == [BRISK]


def test_a_written_page_says_why_beside_its_comparison() -> None:
    """A report an analyst wrote, over a campaign whose pass-rate gaps the unknown trials leave open."""
    held = json.loads(ReportInput.model_validate(snapshot_of(_WRITTEN).report_input).model_dump_json(by_alias=True))
    unknown = {"arm": 12, "arm_ran": 40, "control": 3, "control_ran": 40, "luck_without": 0.001}
    for contrast in held["contrasts"]:
        if contrast["kind"] == "trial":
            contrast |= {"luck": 1.0, "luck_range": [-0.2, 0.3], "unknown_passes": unknown}
    page = build(ReportDoc.model_validate(converted_doc(_WRITTEN)), ReportInput.model_validate(held), strict=False)

    said = (
        "Character adherence (v2): 12 of qwen3.8-flash's 40 trials and 3 of September's 40 were not read on every check"
    )
    assert said in page.model_dump_json(), "the comparison's own note, which names the test"


def test_a_campaign_with_no_unknown_trial_holds_nothing_of_it() -> None:
    trials = read_alike(40, short=BRISK, share=0, seed=7)
    campaign, bundle, held, contrast = _asked(trials, FILED, CITED)

    assert contrast.unknown_passes is None
    assert "unknown_passes" not in json.dumps(bundle.model_dump(mode="json"))
    assert "unknown_passes" not in json.dumps(held.model_dump(mode="json"))
    assert "not read on every check" not in code_page(campaign, bundle)
