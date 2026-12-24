"""A page read under a declared pass (``AspectDesign.pass_checks``) counts one pass everywhere, and says what it is.

Contracts held here, over whole pages built from stored trials:

- **one pass count**: the scoreboard, pass^k, the reading, the contrast, how often luck gives it, and the floor of one
  page all read the same trials, so no two figures of "did it pass" on a page can disagree;
- a page says what the pass is made of, what was graded beside it and what every check would have counted, and that the
  pass was chosen after the results, where it was;
- each check outside the pass is on the page once, pooled over the tests that graded it with each weighed alike, and an arm it
  did not grade on one of them has no pooled rate;
- a page whose campaign declares no pass checks says none of it;
- a trial missing a declared check that any arm's trial of its case was read on is no pass and no failure on any reading,
  so two like arms read alike however much less one was read, and the page counts those by arm; a check two arms were
  read on unlike shares of their trials is a caveat, and one about some cases only loses nothing and is said on how many;
- the lists of what a switch would change refuse a judge's one score for the whole conversation.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from packages.evals.tests.factories import fixture_variant_key, make_eval_result
from packages.evals.tests.pass_checks_support import (
    BRISK,
    CASES,
    CITED,
    FILED,
    RESOLVES,
    STEADY,
    UNFILED,
    WARM,
    Asked,
    asked_campaign,
    cited_on,
    cited_unlike,
    read_alike,
    trials_of,
)
from packages.evals.tests.report_doc_support import converted_doc, snapshot_of
from threetears.evals.analysis import build_code_only_report, campaign_readings
from threetears.evals.analysis.campaign_bundle import CampaignBundle, build_campaign_bundle
from threetears.evals.analysis.caveats import caveat_list
from threetears.evals.analysis.comparison_luck import luck_read
from threetears.evals.analysis.floors import floor_readings
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.campaign.page import build_campaign_report
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.checks import DocVerdict, check_report_doc
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.parts.full_results import every_table
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import CampaignArm, RateDrop
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.report_doc import ReportDoc
from threetears.evals.kernel.scoring import pass_hat_k_at
from threetears.evals.schema.models import EvalResult, EvalRun

RULE = (FILED, RESOLVES)
_KAIRO = "prototype5/kairo"


def _warmer(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
    """A second test's trials: four cases, ``brisk`` warm on three of them."""
    trials = trials_of(run, candidate=False)[:4]
    if not candidate:
        return trials
    cold = [score if score.dim != WARM else score.model_copy(update={"score": 1}) for score in trials[0].rubric_scores]
    return [trials[0].model_copy(update={"rubric_scores": cold}), *trials[1:]]


def _ungraded(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
    """A second test's trials where nobody judged ``brisk``'s warmth."""
    trials = _warmer(run, candidate=False)
    if not candidate:
        return trials
    return [
        make_eval_result(
            id=trial.id,
            eval_run_id=run.id,
            scope_id=run.scope_id,
            model=trial.model,
            test_case_id=trial.test_case_id,
            goal_state_outcomes=trial.goal_state_outcomes,
            host_measures=trial.host_measures,
            rubric_scores=[score for score in trial.rubric_scores if score.dim != WARM],
            judge_model="judge-model",
        )
        for trial in trials
    ]


def _campaign(*aspects: Asked) -> tuple[EvalCampaign, CampaignBundle]:
    """The aspects as one campaign, and its bundle."""
    campaign = aspects[0].campaign.model_copy(
        update={"aspects": [aspect for one in aspects for aspect in one.campaign.aspects]}
    )
    bundles = [replace(one, campaign=one.campaign.model_copy(update={"id": campaign.id})).bundle() for one in aspects]
    steady, brisk = (
        CampaignArm(
            identity_version=IDENTITY_VERSION, label=arm, role="candidate", variant_key=fixture_variant_key(arm)
        )
        for arm in (STEADY, BRISK)
    )
    arms = [steady.model_copy(update={"role": "control"}), brisk]
    readings = campaign_readings(campaign, {bundle.aspect: bundle for bundle in bundles}, arms=arms)
    return campaign, build_campaign_bundle(campaign, bundles, arms=arms, readings=readings)


def _tables(held: ReportInput) -> dict[str, list[dict[str, str]]]:
    """Each appendix table's rows, as it prints."""
    tables = every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
    return {table.name: [{key: cell.text for key, cell in row.items()} for row in table.rows] for table in tables}


def _code_page(campaign: EvalCampaign, bundle: CampaignBundle) -> str:
    labels = bundle.readings.arm_labels()
    reports = {
        aspect.aspect: build_code_only_report(aspect, assembled_at="2026-12-24T00:00:00+00:00", arm_labels=labels)
        for aspect in bundle.aspects
    }
    return campaign_report_markdown(build_campaign_report(campaign, bundle.readings, reports))


@pytest.mark.parametrize("rule", [RULE, ()], ids=["declared", "every check"])
def test_every_reading_of_a_pass_on_a_page_counts_the_same_trials(rule: tuple[str, ...]) -> None:
    _, bundle = _campaign(asked_campaign(rule, asked=True, floors=[RateDrop(max_points=10)]))
    held = report_input(bundle, counted=True)
    (evidence,), (aspect,) = bundle.aspects, held.aspects
    boards = {arm: held.scoreboard[arm] for arm in (STEADY, BRISK)}
    counts = {arm: (row.passed, row.usable) for arm, row in boards.items()}
    assert counts == {STEADY: (CASES, CASES), BRISK: (CASES - 1, CASES) if rule else (0, CASES - 1)}

    # The reading and the floor.
    (reading,) = aspect.readings
    assert (reading.control_passed, reading.arm_passed) == tuple(f"{p} of {n}" for p, n in counts.values())
    keys = [fixture_variant_key(arm) for arm in (STEADY, BRISK)]
    (floor,) = [rate for rate in floor_readings(evidence, *keys).rates if rate.measure is None]
    assert (floor.control_passed, floor.control_n) == counts[STEADY]
    assert (floor.candidate_passed, floor.candidate_n) == counts[BRISK]
    # The contrast, and how often luck gives it: over the cases both arms have a graded trial on.
    (contrast,) = [one for one in held.contrasts if one.kind == "trial"]
    shared = [case for case in range(CASES) if rule or case != 2]
    passed = [float(bool(rule) and case != UNFILED) for case in shared]
    assert contrast.delta == pytest.approx(sum(passed) / len(shared) - 1)
    assert contrast.luck == luck_read(([1.0] * len(shared), passed), None)["luck"]
    assert reading.change == pytest.approx(100 * float(contrast.delta or 0))
    # pass^1 on the frontier.
    for subject in evidence.frontier.subjects:
        for point in subject.points:
            p, n = counts[bundle.label_of(point.variant_key)]
            assert pass_hat_k_at(point.pass_hat_k_curve, 1)["pass_hat_k"] == pytest.approx((p or 0) / (n or 1))


@pytest.mark.parametrize(
    ("checks", "read", "steady", "brisk", "said", "kinds"),
    [
        (
            (CITED,),
            {STEADY: 0, BRISK: 0},
            (0, 0, 6),
            (0, 0, 6),
            "Never read on any trial: Source cited. Trials missing a check their pass needs, which no pass rate counts: "
            "steady, 6 of 6; brisk, 6 of 6.",
            set(),
        ),
        (
            (CITED,),
            {BRISK: 0},
            (6, 6, 0),
            (0, 0, 6),
            "Read on fewer trials than it applies to: Source cited, 0 of 6 on brisk. Trials missing a check their pass "
            "needs, which no pass rate counts: brisk, 6 of 6.",
            {"pass_check_unread"},
        ),
        (
            (CITED,),
            {BRISK: 2},
            (6, 6, 0),
            (1, 2, 4),
            "Read on fewer trials than it applies to: Source cited, 2 of 6 on brisk. Trials missing a check their pass "
            "needs, which no pass rate counts: brisk, 4 of 6.",
            {"pass_check_unread", "trials_lost"},
        ),
        (
            (FILED, CITED),
            {BRISK: 0},
            (6, 6, 0),
            (0, 0, 6),
            "Read on fewer trials than it applies to: Source cited, 0 of 6 on brisk. Trials missing a check their pass "
            "needs, which no pass rate counts: brisk, 6 of 6.",
            {"pass_check_unread"},
        ),
        ((FILED, CITED), {STEADY: 0, BRISK: 0}, (6, 6, 0), (5, 6, 0), "Never read on any trial: Source cited.", set()),
    ],
    ids=["never read", "unread on one arm", "read on some trials", "one check unread on one arm", "one check never"],
)
def test_a_trial_missing_a_declared_check_is_no_pass(
    checks: tuple[str, ...],
    read: dict[str, int],
    steady: tuple[int, int, int],
    brisk: tuple[int, int, int],
    said: str,
    kinds: set[str],
) -> None:
    """Each arm's ``(passed, usable, unread)``, on every reading of its pass rate and in the page's own words."""
    campaign, bundle = _campaign(
        asked_campaign(checks, asked=True, floors=[RateDrop(max_points=10)], trials=cited_on(**read))
    )
    held = report_input(bundle, counted=True)
    (evidence,), (aspect,) = bundle.aspects, held.aspects
    arms = {STEADY: steady, BRISK: brisk}
    keys = {arm: fixture_variant_key(arm) for arm in arms}

    boards = {board.variant_key: board for board in evidence.scoreboard}
    excluded = {arm.variant_key: arm for arm in evidence.exclusions}
    curves = {point.variant_key: point for subject in evidence.frontier.subjects for point in subject.points}
    for arm, (passed, usable, unread) in arms.items():
        board, lost = boards[keys[arm]], {"pass_unread": unread} if unread else {}
        assert (board.passed, board.usable, board.lost) == (passed, usable, lost)
        assert (excluded[keys[arm]].n_usable, excluded[keys[arm]].by_cause) == (usable, lost)
        curve = curves[keys[arm]].pass_hat_k_curve
        assert (pass_hat_k_at(curve, 1)["pass_hat_k"] if curve else None) == (passed / usable if usable else None)
    (reading,) = aspect.readings
    assert (reading.control_passed, reading.arm_passed) == (f"{steady[0]} of {steady[1]}", f"{brisk[0]} of {brisk[1]}")
    (floor,) = [rate for rate in floor_readings(evidence, *keys.values()).rates if rate.measure is None]
    assert (floor.control_passed, floor.control_n, floor.control_remaining) == steady
    assert (floor.candidate_passed, floor.candidate_n, floor.candidate_remaining) == brisk
    contrasts = [one for one in held.contrasts if one.kind == "trial"]
    assert not contrasts or (brisk[1] and contrasts[0].delta == pytest.approx(brisk[0] / brisk[1] - 1))

    (row,) = _tables(held)["pass_rules"]
    page = _code_page(campaign, bundle)
    assert said in row["rule"] and said in page
    raised = {caveat.kind: caveat for caveat in caveat_list(held)}
    assert kinds <= set(raised) and not ({"pass_check_unread", "trials_lost"} - kinds) & set(raised)
    if "pass_check_unread" in kinds:
        assert raised["pass_check_unread"].arms == [BRISK] and "leave out different shares of trials" in page
    # An arm with no graded trial has no rate and no change, never one of 0 points.
    if not brisk[1]:
        assert "brisk has no graded trial" in page and "· 0 pts" not in page and "| 0 pts" not in page


def test_an_arm_barely_read_on_a_check_is_never_better_for_it() -> None:
    """``steady`` fails the check on half of forty cases; ``brisk`` was read on it once. Its other thirty-nine trials
    hold what they were read on, and counted as passes they made it better at 100% against 50%."""
    campaign, bundle = _campaign(asked_campaign((FILED, CITED), asked=True, trials=cited_unlike(40)))
    held = report_input(bundle, counted=True)

    assert (held.scoreboard[STEADY].passed, held.scoreboard[STEADY].usable) == (20, 40)
    row = held.scoreboard[BRISK]
    assert (row.passed, row.usable, row.lost) == (1, 1, {"pass_unread": 39})
    assert {contrast.verdict for contrast in held.contrasts} <= {"untested", "not_separated"}
    assert [reading.reading for reading in held.aspects[0].readings] == ["unclear"]
    raised = {caveat.kind: caveat.arms for caveat in caveat_list(held)}
    assert raised["pass_check_unread"] == raised["trials_lost"] == [BRISK]

    page = _code_page(campaign, bundle)
    assert "**Pass rate: brisk against steady unclear." in page
    assert "brisk's figures are over its graded trials: 39 of 40 were not graded" in page
    assert "Source cited, 1 of 40 on brisk" in page and "no pass rate counts: brisk, 39 of 40" in page


@pytest.mark.parametrize("short", [STEADY, BRISK])
@pytest.mark.parametrize(("cases", "share"), [(160, 1.0), (160, 0.3), (400, 0.3)])
def test_an_arm_read_less_on_a_check_reads_no_better_and_no_worse_for_it(cases: int, share: float, short: str) -> None:
    """Both arms hold their pass on three cases in four. Lost only where nothing else had failed them, the unread trials
    left ``short`` with its failures: 0 of 40 against 120 of 160 where it was never read, "clearly better"."""
    trials = read_alike(cases, short=short, share=share, seed=7)
    campaign, bundle = _campaign(asked_campaign((FILED, CITED), asked=True, trials=trials))
    held = report_input(bundle, counted=True)

    (whole,) = {STEADY, BRISK} - {short}
    unread, row = round(cases * share), held.scoreboard[short]
    assert (held.scoreboard[whole].passed, held.scoreboard[whole].usable) == (cases * 3 // 4, cases)
    assert (row.usable, row.lost, row.failed.get("check", 0)) == (
        cases - unread,
        {"pass_unread": unread},
        cases - unread - (row.passed or 0),
    )
    every = bundle.aspects[0].scoreboard[[STEADY, BRISK].index(short)].held_every_check
    assert every is not None and (every.passed, every.usable) == (row.passed or 0, row.usable)
    contrasts = [one for one in held.contrasts if one.kind == "trial"]
    assert all(one.delta == 0 and one.verdict == "not_separated" for one in contrasts) and bool(contrasts) == (
        share < 1
    )
    assert [reading.reading for reading in held.aspects[0].readings] == ["unclear"]
    headline = next(line for line in _code_page(campaign, bundle).splitlines() if line.startswith("**Pass rate: "))
    said = "is level with steady, no sign of a difference" if share < 1 else "against steady unclear."
    assert headline.startswith(f"**Pass rate: brisk {said}")


def test_a_noisy_draw_of_two_like_arms_is_not_called_for_the_one_read_more() -> None:
    """Each trial drawn at three in four, the control not read on whether it cited on 30%: this draw read ``better``."""
    trials = read_alike(160, short=STEADY, share=0.3, seed=13, drawn=True)
    _, bundle = _campaign(asked_campaign((FILED, CITED), asked=True, trials=trials))
    held = report_input(bundle, counted=True)

    assert (held.scoreboard[STEADY].passed, held.scoreboard[STEADY].usable) == (80, 112)
    assert [reading.reading for reading in held.aspects[0].readings] == ["unclear"]


def test_a_check_about_some_cases_only_loses_nothing_and_the_rule_says_on_how_many() -> None:
    campaign, bundle = _campaign(asked_campaign((FILED, CITED), asked=True, trials=cited_on(**{STEADY: 2, BRISK: 2})))
    held = report_input(bundle, counted=True)

    # brisk filed nothing on its first case and cited nothing on its second.
    assert {arm: (row.passed, row.usable, row.lost) for arm, row in held.scoreboard.items()} == {
        STEADY: (6, 6, {}),
        BRISK: (4, 6, {}),
    }
    assert not {"pass_check_unread", "trials_lost"} & {caveat.kind for caveat in caveat_list(held)}
    (row,) = _tables(held)["pass_rules"]
    said = "all of these hold. Code checks: File calls check. Must be true: Source cited, on the 2 cases that have it."
    for page in (row["rule"], _code_page(campaign, bundle)):
        assert said in page and "Read on fewer" not in page and "no pass rate counts" not in page


def test_a_page_says_what_its_pass_is_and_what_every_check_would_count() -> None:
    _, bundle = _campaign(asked_campaign(RULE, asked=True, late=True))
    (rule,) = _tables(report_input(bundle, counted=True))["pass_rules"]
    held, _, rest = rule["rule"].partition("Graded too, but never part of a pass: ")
    left, _, after = rest.partition(". ")
    assert "resolves the request" in held and "cited" not in held and "warmly" not in held
    assert left == "Source cited; Support reads warmly"
    assert after == (
        "This pass was chosen after the results. Passed with every check counted: steady, 6 of 6; brisk, 0 of 5."
    )


def test_a_pass_declared_before_the_results_is_not_called_late() -> None:
    _, bundle = _campaign(asked_campaign(RULE, asked=True))
    (rule,) = _tables(report_input(bundle, counted=True))["pass_rules"]
    assert "chosen after" not in rule["rule"] and "Passed with every check counted: steady, 6 of 6" in rule["rule"]


def test_a_check_outside_the_pass_is_on_the_page_once_with_each_test_weighed_alike() -> None:
    campaign, bundle = _campaign(
        asked_campaign(RULE, asked=True, label="arrival"),
        asked_campaign(RULE, asked=True, label="queue", trials=_warmer),
    )
    rows = _tables(report_input(bundle, counted=True))["also_graded"]
    warm = next(row for row in rows if "warmly" in row["check"])
    # One of five and three of four: 20% and 75%, averaged; the counts pooled would read 44%.
    assert warm[f"arm:{BRISK}"] == "48% (4 of 9)" and warm[f"arm:{STEADY}"] == "100% (10 of 10)"
    assert warm["aspects"] == "Arrival and Queue"
    assert len(rows) == 2, "a check is one row over every test"
    page = _code_page(campaign, bundle)
    assert page.count("48% (4 of 9)") == 1 and "Also graded" in page
    assert page.count("Graded too, but never part of a pass:") == 2, "one line an aspect"


def test_an_arm_a_check_did_not_grade_on_one_test_has_no_pooled_rate() -> None:
    _, bundle = _campaign(
        asked_campaign(RULE, asked=True, label="arrival"),
        asked_campaign(RULE, asked=True, label="queue", trials=_ungraded),
    )
    warm = next(row for row in _tables(report_input(bundle, counted=True))["also_graded"] if "warmly" in row["check"])
    assert warm[f"arm:{BRISK}"] == "1 of 5 (not graded on Queue)"


def test_an_arm_whose_results_are_kept_apart_on_a_test_is_said_so_and_never_not_graded() -> None:
    """The check graded it there: its cells hold two answering models', which make no one count."""
    campaign, bundle = _campaign(
        asked_campaign(RULE, asked=True, label="arrival"),
        asked_campaign(RULE, asked=True, label="queue", trials=_warmer),
    )
    arrival, queue = bundle.aspects
    brisk = fixture_variant_key(BRISK)
    cells = [
        cell.model_copy(update={"split_on": ["served_model"]}) if cell.variant_key == brisk else cell
        for cell in queue.cells
    ]
    split = bundle.model_copy(update={"aspects": [arrival, queue.model_copy(update={"cells": cells})]})

    (warm,) = [check for check in report_input(split, counted=True).also_graded if WARM in check.check]
    assert (warm.arms[BRISK].missing, warm.arms[BRISK].apart, warm.arms[BRISK].rate) == ([], ["queue"], None)
    row = next(row for row in _tables(report_input(split, counted=True))["also_graded"] if "warmly" in row["check"])
    assert row[f"arm:{BRISK}"] == "1 of 5 (results kept apart on Queue)" and row[f"arm:{STEADY}"] == "100% (10 of 10)"
    # An input that keeps no arm apart holds nothing of it, so it digests as it did.
    whole = report_input(bundle, counted=True).model_dump(mode="json", by_alias=True)
    assert all("apart" not in arm for check in whole["also_graded"] for arm in check["arms"].values())
    assert "results kept apart on" not in _code_page(campaign, bundle)


def test_with_no_pass_checks_declared_a_page_says_none_of_it() -> None:
    campaign, bundle = _campaign(asked_campaign(asked=True))
    held = report_input(bundle, counted=True)
    document = json.dumps(held.model_dump(mode="json", by_alias=True))
    assert not any(field in document for field in ("also_graded", "every_check", '"declared"', '"outside"'))
    said = json.dumps(_tables(held)) + _code_page(campaign, bundle)
    assert "Graded too" not in said and "every check counted" not in said and "Also graded" not in said


def test_the_pass_columns_are_headed_by_a_declared_pass_as_one() -> None:
    def head(declared: bool) -> str:
        held = json.loads(ReportInput.model_validate(snapshot_of(_KAIRO).report_input).model_dump_json(by_alias=True))
        held["aspects"][0]["pass_rule"] |= {"declared": declared}
        page = build(ReportDoc.model_validate(converted_doc(_KAIRO)), ReportInput.model_validate(held), strict=False)
        return page.model_dump_json()

    assert "Passed every check" in head(False) and "Passed the checks that count" not in head(False)
    assert "Passed the checks that count" in head(True) and "Passed every check" not in head(True)


# --- the lists of what a switch would change ----------------------------------------------------------------------


def _listed(slot: str, axis: str) -> list[DocVerdict]:
    """What the store says of the committed document with its first entry, filed under ``slot``, citing the judge's score on ``axis``."""
    held: dict[str, Any] = json.loads(json.dumps(converted_doc(_KAIRO)))
    entry = held["decision"][0]
    entry["slot"], entry["text"] = slot, f"It reads {{judged.{axis}.sept.mean}}."
    read = ReportInput.model_validate(snapshot_of(_KAIRO).report_input)
    return [one for one in check_report_doc(ReportDoc.model_validate(held), read) if "the whole" in one.fault]


@pytest.mark.parametrize("axis", ["__transcript__", "__outcome__"])
@pytest.mark.parametrize("slot", ["in_its_favour", "against_it"])
def test_a_score_of_the_whole_conversation_is_refused_from_what_a_switch_changes(slot: str, axis: str) -> None:
    (verdict,) = _listed(slot, axis)
    assert verdict.invariant == 8 and "full results" in verdict.remedy


def test_the_same_list_takes_a_judged_dimension_of_one_thing() -> None:
    assert _listed("in_its_favour", "character") == []
