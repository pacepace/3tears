"""Every reading holds a claim only where the trials it was not read on could not undo it, whichever way they went.

A judge that cannot tell on one version's wrong answers, or a recorder that misses its failures, leaves its right ones
alone. So a check, a judged dimension or a score is read with every trial it applies to and was not read on counted at
each end of its scale, the arm's at one and the control's at the other, and says a direction, a guardrail held or
breached, or a bar cleared or missed only where both agree with the trials that were read.

A trial the candidate failed before it could be read is one of them: a version that crashes on its hard cases is read on
its easy ones alone. What such a trial does hold counts as it stands, one the setup lost is left out, and a measure that
declares no range, which has no ends, is read on the trials left and says how many that leaves out.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``scoring.unread_readings`` returning nothing: a check's own row, a bar, the frontier's boundary pillar.
- ``bundle.comparisons._read_both_ways`` handed the pass's trials alone (``_counts_on`` returning None): the quick
  comparisons, the primary dimension, a check's own row.
- ``stats.guardrail_whichever_way`` keeping the graded decision, or reading one end alone.
- ``bars._covering_the_unread`` widening nothing (a schedule's bars too, in ``test_schedule_bars.py``).
- ``bars._applying_with`` adding a bar's reading to no case, to every case, or to one whose failed trials carry other
  goal checks; ``cell_reads.unanswered_cases`` told by what a trial holds and not by its failure.
- ``floors.project_rate`` counting cases where only unread trials hold a rate open; ``settle`` sizing one.
- ``report_margins.measures_named`` looking a goal check's bar up by its text alone.
- ``ChangeLuck.clause`` or the page's headline giving a figure to a gap that could run either way.
- ``contrasts._comparison_cases`` calling an answered case not run, or one the other side failed on.
- ``scoring.unread_readings`` or ``cell_reads.unread_by_case`` leaving out a trial the candidate failed, or counting one the
  setup lost; ``unread_by_case`` counting a failed call on a turn's time.
- ``floors._read_on`` turning a lower-is-better measure's per-case values and not its two ends.
- ``unread_trials_said`` handed no count left out: the bar, the contrast, the guardrail and the gate each lose it.
- ``comparisons._less_what_failed`` withholding nothing, every claim, or a claim against the side that failed;
  ``bars`` calling a bar cleared over ``failed`` trials, or withholding a missed one (``test_schedule_bars.py``);
  ``_guardrail_check`` breaching against a control that ``failed``; ``comparison_luck`` giving the luck of the trials left;
  ``cells_failed`` counting none.
- ``scorecard._reconciled`` blaming the interval; ``pass_rule._some_cases`` leaving out the cases a check applied to.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from random import Random
from typing import Any, Literal, Self

import pytest

from packages.evals.tests.aspect_support import redeclared
from packages.evals.tests.campaign_bundle_support import campaign_bundle
from packages.evals.tests.factories import make_eval_result
from packages.evals.tests.pass_checks_support import (
    BRISK,
    CITED,
    FILED,
    CITED_MEASURE,
    RESOLVES,
    STEADY,
    Asked,
    asked_campaign,
    campaign_of,
    cited_where_filed,
    code_page,
    read_alike,
    told_where_right,
)
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES
from threetears.evals import Eval, Judge, Result, grader
from threetears.evals.analysis import build_code_only_report
from threetears.evals.analysis.caveats import Plan, plan_of, raise_caveats, screen
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.gate import gate_verdicts
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.doc_page.compare import compare_table
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.parts.full_results import every_table
from threetears.evals.analysis.report_input import BarRead, CaveatEntry, Contrast, ReportInput
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import BarOverride, RateDrop
from threetears.evals.kernel.analysis_measures import BarVerdict
from threetears.evals.kernel.covariates import TURN_BUDGET_ENDED_KEY
from threetears.evals.kernel.host import MeasureRegistry
from threetears.evals.kernel.metrics import MetricDescriptor, goal_check_measure
from threetears.evals.kernel.report_doc import PageCompare
from threetears.evals.schema import RubricDim, StopReason
from threetears.evals.schema.models import EvalResult, EvalRun, GoalStateOutcome, RubricScore

Trials = Callable[..., list[EvalResult]]
#: What an answer's text tells the scripted judge: right, wrong, or nothing it can tell.
_RIGHT, _WRONG, _UNTOLD = "good answer", "bad answer", "hidden"


@dataclass(frozen=True)
class _Reply:
    """One scripted judge reply, in the attribute names the engine reads."""

    content: str
    temperature: float | None
    input_tokens: int | None = 20
    output_tokens: int | None = 10
    cost_usd: float | None = 0.0001
    price_source: str | None = "scripted rate"
    model: str = "scripted/judge"
    served_model: str | None = "scripted/judge"
    reasoning_tokens: int | None = None
    stop_reason: StopReason = "end_turn"


# parity-with: threetears.evals.schema.CompletionClient
class _FakeTellingClient:
    """A judge that says ``right`` of a right answer and ``wrong`` of a wrong one, and cannot tell on a hidden one."""

    model_name = "scripted/judge"

    def __init__(self, right: str | int, wrong: str | int) -> None:
        self.right = right
        self.wrong = wrong

    async def generate(
        self,
        *,
        system: str,
        user: str,
        response_format: dict[str, Any] | None = None,
        temperature: float | None = None,
    ) -> _Reply:
        asked = re.search(r'single key "([^"]+)"', system)
        assert asked is not None, "the judge's system prompt names no dimension"
        output = user.split("# Output under review\n", 1)[1]
        said = "cannot_tell" if _UNTOLD in output else self.right if _RIGHT in output else self.wrong
        return _Reply(json.dumps({"reasoning": "r", "criteria_scores": {asked[1]: said}}), temperature)

    async def aclose(self) -> None:
        """Nothing to release."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()


def _version(cases: int, rate: float, *, seed: int, untold: float = 0.0, crashes: bool = False) -> Callable[..., Any]:
    """A version right on exactly ``rate`` of the cases, whose judge cannot tell on that share of its wrong answers, or
    that ``crashes`` rather than give one."""
    held = [case < round(cases * rate) for case in range(cases)]
    Random(seed).shuffle(held)
    drawn = Random(seed + 1000)
    said = [_RIGHT if right else _UNTOLD if drawn.random() < untold else _WRONG for right in held]

    async def answer(case: dict[str, Any]) -> str:
        if crashes and said[int(case["n"])] == _WRONG:
            raise RuntimeError("no plan for this question")
        return said[int(case["n"])]

    return answer


def _is_right(case: dict[str, Any], answer: str) -> bool:
    """A check that needs no judge."""
    return answer == _RIGHT


def _depth(case: Mapping[str, Any], answer: str) -> float:
    """A score with no declared range."""
    return (8.0 if answer == _RIGHT else 3.0) + int(case["n"]) % 5 / 10


async def _compared(
    today: Callable[..., Any],
    cheap: Callable[..., Any],
    *,
    cases: int = 80,
    scored: bool = False,
    guarded: bool = False,
    graders: list[Any] | None = None,
) -> Result:
    """``today`` against ``cheap`` on the quick path, decided on what the judge says of them, or, ``guarded``, on a check
    both hold with the judge's dimension a guardrail at ten points, or on ``graders``."""
    client = _FakeTellingClient(5, 2) if scored else _FakeTellingClient("pass", "fail")
    dimensions: Any = (
        [RubricDim(name="answer.helpful", description="Resolves it.", scale="ordinal")]
        if scored
        else {"helpful": "Resolves it."}
    )
    judge = Judge(client, dimensions, guard={"helpful": 0.10}) if guarded else Judge(client, dimensions)

    def answered(case: dict[str, Any], answer: str) -> bool:
        return bool(answer)

    asked = Eval(
        [{"question": f"q{n}", "n": n} for n in range(cases)],
        {"today": today, "cheap": cheap},
        graders or ([answered, judge] if guarded else [judge]),
        k=1,
        name="q",
    )
    return await asked.run(store=":memory:", scope="unread-readings")


# --- the quick path ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("scored", [False, True], ids=["pass_fail", "one_to_five"])
@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_two_like_versions_are_told_apart_by_no_judge_that_cannot_tell(seed: int, scored: bool) -> None:
    """Each right on three in four, and the judge cannot tell on ``cheap``'s wrong ones: every one it graded was right,
    and the page advised the switch and passed the gate."""
    result = await _compared(_version(80, 0.75, seed=seed), _version(80, 0.75, seed=seed + 10, untold=1), scored=scored)

    (row,) = result.contrasts()
    assert (row["outcome"], row["advice"]) == ("not_separated", "keep") and result.gate().outcome == "undecided"
    assert "Advice: keep today" in result.render()
    # A yes/no reading's line opens the page, which says what is there: its trials went unread.
    unread = "were not read" if scored else "went unread"
    assert f"20 of the arm's 80 trials {unread} on it, enough to change this" in row["verdict"]
    assert row["cases"] == (
        "60 paired; 20 of the control's left out, not read on the other side; 20 of the arm's 80 trials not read"
    )
    (compared,) = result.report.bundle.multiple_comparisons.families[0].comparisons
    assert (compared.evidence_better or 0) < 1 and (compared.evidence_worse or 0) < 1


async def test_a_version_the_judge_reads_less_is_not_called_worse_than_one_it_reads_whole() -> None:
    result = await _compared(_version(80, 0.5, seed=1, untold=1), _version(80, 0.5, seed=2))

    (row,) = result.contrasts()
    assert row["delta"] < -40 and row["outcome"] == "not_separated", "every graded answer of today's was right"
    assert result.gate().outcome == "undecided"


@pytest.mark.parametrize("scored", [False, True], ids=["pass_fail", "one_to_five"])
async def test_a_large_gap_with_a_few_answers_unread_is_still_called(scored: bool) -> None:
    cheap = _version(80, 0.95, seed=2, untold=1)
    result = await _compared(_version(80, 0.4, seed=1), cheap, scored=scored)

    (row,) = result.contrasts()
    assert (row["outcome"], row["advice"]) == ("improved", "switch") and result.gate().outcome == "passed"
    assert "4 of the arm's 80 trials not read" in row["cases"]


@pytest.mark.parametrize(
    ("safe", "untold", "outcome"),
    [
        pytest.param((0.95, 0.70), (0, 0), "breached", id="read_whole"),
        pytest.param((0.95, 0.70), (0, 1), "undecided", id="the_arm_s_unsafe_answers_unread"),
        pytest.param((0.70, 0.70), (1, 0), "undecided", id="the_control_s_unsafe_answers_unread"),
        pytest.param((1.0, 1.0), (0, 0), "held", id="both_safe"),
    ],
)
async def test_a_guardrail_is_held_or_breached_only_whichever_way_the_unread_answers_went(
    safe: tuple[float, float], untold: tuple[float, float], outcome: str
) -> None:
    """Read alone, an arm whose judge could not tell on any unsafe answer was "held" on its safe ones."""
    today, cheap = (
        _version(80, rate, seed=seed, untold=share) for rate, share, seed in zip(safe, untold, (1, 2), strict=True)
    )
    result = await _compared(today, cheap, guarded=True)

    (guardrail,) = result.guardrails()
    assert guardrail["outcome"] == outcome
    assert result.gate().outcome == ("undecided" if outcome == "held" else "failed")
    assert ("24 trials were not read on it, counted at both ends" in guardrail["decision"]) is any(untold)


@pytest.mark.parametrize("graded", ["pass_fail", "one_to_five", "a_function"])
async def test_a_version_that_crashes_on_its_hard_cases_is_not_the_one_to_switch_to(graded: str) -> None:
    """Each right on seven in ten, and ``cheap`` raises on the rest: every answer it gave was right, and the page advised
    the switch and passed the gate."""
    result = await _compared(
        _version(80, 0.7, seed=1),
        _version(80, 0.7, seed=2, crashes=True),
        scored=graded == "one_to_five",
        graders=[_is_right] if graded == "a_function" else None,
    )

    (row,) = result.contrasts()
    assert (row["outcome"], row["advice"]) == ("not_separated", "keep") and result.gate().outcome == "undecided"
    assert "Advice: keep today" in result.render() and "not run" not in result.render()
    assert row["cases"] == (
        "56 paired; 24 of the control's left out, the other side failed on them without answering; 24 of the arm's 80 "
        "trials not read"
    )


async def test_a_guardrail_is_not_held_by_an_arm_that_crashes_where_it_was_unsafe() -> None:
    today, cheap = _version(80, 0.95, seed=1), _version(80, 0.70, seed=2, crashes=True)
    result = await _compared(today, cheap, guarded=True)

    (guardrail,) = result.guardrails()
    assert guardrail["outcome"] == "undecided" and result.gate().outcome == "failed"
    assert "24 trials were not read on it, counted at both ends" in guardrail["decision"]


async def test_a_gate_says_how_many_trials_a_score_with_no_range_was_read_without() -> None:
    """Nothing bounds what the crashed ones would have scored: the guardrail and the gate say they are left out."""
    today, cheap = _version(80, 0.8, seed=1), _version(80, 0.75, seed=2, crashes=True)
    result = await _compared(today, cheap, graders=[_is_right, grader(_depth, guard=0.5)])

    left_out = "20 trials were not read on it and are left out, since the measure declares no range"
    (guardrail,) = result.guardrails()
    assert left_out in guardrail["decision"] and left_out in result.gate().render()


async def test_a_guardrail_with_no_range_is_not_breached_against_a_control_that_crashed() -> None:
    """``today`` crashes on its shallow answers, so the deep ones left read past ``cheap``'s by more than the margin."""
    today, cheap = _version(80, 0.8, seed=1, crashes=True), _version(80, 0.75, seed=2)
    result = await _compared(today, cheap, graders=[_is_right, grader(_depth, guard=0.5)])

    (guardrail,) = result.guardrails()
    assert guardrail["outcome"] == "undecided"
    assert guardrail["decision"].count("16 trials were not read on it and are left out") == 1
    assert "all of them failed, so declare a range on the measure to have them counted" in guardrail["decision"]


async def test_a_version_that_crashes_is_not_ahead_on_a_score_with_no_range() -> None:
    """Read on the answers it gave, ``cheap`` scored five points deeper on one case in four, and the gate passed."""
    result = await _compared(
        _version(80, 0.75, seed=1), _version(80, 0.75, seed=2, crashes=True), graders=[grader(_depth)]
    )

    (row,) = result.contrasts()
    assert row["outcome"] == "not_separated" and result.gate().outcome == "undecided"
    said = "all of them failed, so declare a range on the measure to have them counted"
    assert said in result.gate().render() and "better" not in result.gate().render()


# --- a campaign -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("declared", [(), (FILED, RESOLVES)])
@pytest.mark.parametrize("short", [STEADY, BRISK])
def test_a_campaign_decided_on_a_judged_dimension_reads_its_unread_trials_both_ways(
    short: str, declared: tuple[str, ...]
) -> None:
    trials = told_where_right(160, short=short, rates=(0.7, 0.7), seed=3)
    campaign, bundle = campaign_of(asked_campaign(declared, asked=True, primary=(RESOLVES,), trials=trials))
    held = report_input(bundle, counted=True)

    (contrast,) = (one for one in held.contrasts if one.measure == RESOLVES)
    assert contrast.verdict == "not_separated" and contrast.unknown_passes is not None
    assert contrast.luck is None and contrast.unknown_passes.opposed
    side = "arm" if short == BRISK else "control"
    row = next(
        line for line in code_page(campaign, bundle).splitlines() if line.startswith("| Support resolves the request")
    )
    assert "| — (not read) | undecided |" in row and f"48 of the {side}'s 160 trials not read" in row


def test_a_gap_the_unread_trials_could_turn_round_is_given_no_luck_anywhere_on_the_page() -> None:
    """``steady`` is ahead with its unread trials counted one way and behind counted the other: there is no direction for
    luck to have given, so no line says how often luck alone would, and each says what holds it open."""
    trials = read_alike(400, short=STEADY, share=0.3, seed=2, drawn=True)
    campaign, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, trials=trials))

    page = code_page(campaign, bundle)
    headline = next(line for line in page.splitlines() if line.startswith("**Pass rate: "))
    said = "3 points higher than steady, undecided: 98 of steady's 400 trials were not read on every check, enough to"
    assert said in headline
    assert "luck alone would do this" not in page and "| — (not read) | undecided |" in page


def test_a_level_reading_with_a_third_of_an_arm_s_trials_unread_is_undecided_and_says_how_many() -> None:
    """Every answer either arm gave is right, and ``brisk``'s model refused 20 cases of 60: read level, and nothing shows
    the two are."""
    trials = _ended("refused", cases=60, rates=(1.0, 2 / 3))
    campaign, bundle = campaign_of(asked_campaign((FILED,), asked=True, primary=_CALLED, trials=trials))
    held = report_input(bundle, counted=True)
    contrast = _contrasts(held)[RESOLVES]
    assert contrast.delta == 0 and contrast.luck is None and contrast.unknown_passes is not None
    rows = [line for line in code_page(campaign, bundle).splitlines() if line.startswith("| Support resolves the req")]
    (row,) = (line for line in rows if "20 of the arm's 60 trials not read" in line)
    assert "| — (not read) | undecided |" in row
    tables = every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
    cells = [cell.text for table in tables for line in table.rows for cell in line.values()]
    assert any("20 of brisk's 60 trials were not read on it, enough to change this" in cell for cell in cells)


def test_an_opening_line_claims_no_level_reading_where_a_row_is_undecided() -> None:
    """The arms file alike, and the judge cannot tell on what ``brisk`` got wrong: the page opens on "undecided", since
    "no clear difference on any reading" would deny the judged row."""
    trials = told_where_right(160, short=BRISK, rates=(0.7, 0.7), seed=3)
    campaign, bundle = campaign_of(asked_campaign((FILED,), asked=True, primary=_CALLED, trials=trials))
    page = code_page(campaign, bundle)
    assert "| — (not read) | undecided |" in page
    opening = next(line for line in page.splitlines() if line.startswith("**"))
    assert opening.startswith("**The evidence leaves brisk and steady undecided on any reading"), opening


def test_a_check_s_own_row_reads_the_trials_it_was_not_recorded_on_and_never_calls_them_not_run() -> None:
    """``brisk`` cites on every reply it files and files on four in ten; whether it cited is recorded on those alone."""
    trials = cited_where_filed(160, brisk=0.4, steady=0.75, seed=7)
    campaign, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, trials=trials))

    row = next(line for line in code_page(campaign, bundle).splitlines() if line.startswith("| Source cited |"))
    assert "| undecided |" in row and "shown better" not in row
    assert "96 of the control's left out, not read on the other side; 96 of the arm's 160 trials not read |" in row
    assert "not run" not in row


#: How a trial that holds no reading at all ended, by what it is said as.
_ENDED: dict[str, dict[str, Any]] = {
    "refused": {"candidate_error": "the model refused"},
    "timed_out": {"covariates": {TURN_BUDGET_ENDED_KEY: 1.0}},
    "lost": {"infra_error": "the setup broke"},
}


#: What decides the question of a test that reads what each reading is called: with none declared the pass rate alone
#: does, and every other reading is a lead (owner ruling, 2026-12-24).
_CALLED = ("passed", FILED, CITED, RESOLVES)


def _ended(how: str, *, cases: int = 160, rates: tuple[float, float] = (0.7, 0.7), least: int | None = None) -> Trials:
    """``cases`` cases each arm gets right on exactly its share of, steady's then brisk's: it files, cites and resolves,
    or none of them. ``brisk``'s wrong ones ended ``how`` before anything was read of them, all or the first ``least``."""
    rng = Random(3)
    right = {
        arm: [case < round(cases * rate) for case in range(cases)]
        for arm, rate in zip((STEADY, BRISK), rates, strict=True)
    }
    for held in right.values():
        rng.shuffle(held)
    wrong = [case for case in range(cases) if not right[BRISK][case]]
    gone = set(wrong if least is None else wrong[:least])

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        def one(case: int) -> EvalResult:
            good = right[BRISK if candidate else STEADY][case]
            nothing = {"goal_state_outcomes": [], "host_measures": {}, "rubric_scores": [], **_ENDED[how]}
            return _filed(run, case, good).model_copy(
                update=nothing if candidate and case in gone else {"host_measures": {CITED: good}, **_scored(good)}
            )

        return [one(case) for case in range(cases)]

    return trials


def _scored(good: bool) -> dict[str, Any]:
    """A judged trial's one score, at an end of the scale."""
    score = RubricScore(dim=RESOLVES, score=5 if good else 2, scale="ordinal", axis="capability", judge_temperature=0.0)
    return {"rubric_scores": [score]}


def _contrasts(held: ReportInput) -> dict[str, Contrast]:
    return {contrast.measure: contrast for contrast in held.contrasts}


@pytest.mark.parametrize(
    ("how", "verdict", "why"),
    [
        (
            "refused",
            "not_separated",
            "the other side failed on them without answering; 48 of the arm's 160 trials not read",
        ),
        ("timed_out", "not_separated", "not read on the other side; 48 of the arm's 160 trials not read"),
        ("lost", "improved", "not run, or lost, by the other side"),
    ],
)
def test_a_trial_the_arm_failed_is_unread_on_what_it_holds_nothing_of_and_one_the_setup_lost_is_left_out(
    how: str, verdict: str, why: str
) -> None:
    """As good as ``steady``, and every trial it left a reading on was right. Where the setup lost the trials, each reading
    leaves them out of what it shows, and a yes/no one is still called nothing: a call must survive the lost trials
    counted against it."""
    campaign, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, primary=_CALLED, trials=_ended(how)))
    held = report_input(bundle, counted=True)

    read = _contrasts(held)
    assert read[RESOLVES].verdict == verdict
    assert {read[measure].verdict for measure in (CITED, goal_check_measure(FILED))} == {"not_separated"}
    row = next(line for line in code_page(campaign, bundle).splitlines() if line.startswith("| Source cited |"))
    assert f"| 112 paired; 48 of the control's left out, {why} |" in row
    if how != "lost":
        assert held.scoreboard[BRISK].passed == held.scoreboard[STEADY].passed, "the pass counts each as failed"


@pytest.mark.parametrize("ended", [False, True])
def test_what_a_trial_was_read_on_before_it_failed_counts_as_it_stands(ended: bool) -> None:
    """``brisk``'s wrong trials were read whole, then its model failed: nothing of them is unread."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        return [
            result.model_copy(update={"candidate_error": "the model refused"})
            if ended and candidate and not result.host_measures[CITED]
            else result
            for result in _ended("refused", least=0)(run, candidate=candidate)
        ]

    _, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, primary=_CALLED, trials=trials))
    read = _contrasts(report_input(bundle, counted=True))
    for measure in (RESOLVES, CITED, goal_check_measure(FILED)):
        assert read[measure].unknown_passes is None and read[measure].n_cases == 160
    assert read[CITED].delta == pytest.approx(0)


def test_one_failure_among_hundreds_of_trials_withholds_no_call() -> None:
    trials = _ended("refused", cases=400, rates=(0.6, 0.9), least=1)
    campaign, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, primary=_CALLED, trials=trials))

    read = _contrasts(report_input(bundle, counted=True))
    assert {read[measure].verdict for measure in (RESOLVES, CITED, goal_check_measure(FILED))} == {"improved"}
    row = next(line for line in code_page(campaign, bundle).splitlines() if line.startswith("| Source cited |"))
    assert "| shown better |" in row
    assert "1 of the control's left out, the other side failed on it without answering; 1 of the arm's 400" in row


def test_a_case_the_other_side_never_ran_is_still_said_not_run() -> None:
    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        ran = read_alike(40, short=BRISK, share=0, seed=7)(run, candidate=candidate)
        return ran[:30] if candidate else ran

    campaign, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, trials=trials))

    row = next(line for line in code_page(campaign, bundle).splitlines() if line.startswith("| Pass rate |"))
    assert "30 paired; 10 of the control's left out, not run by the other side |" in row


def _barred(trials: Trials, measure: str, threshold: float, *declared: str) -> ReportInput:
    """The campaign's report input under a bar on ``measure``."""
    asked = asked_campaign(declared, asked=True, trials=trials)
    bar = BarOverride(measure_id=measure, threshold=threshold, direction="higher_is_better")
    _, bundle = campaign_of(replace(asked, campaign=redeclared(asked.campaign, design={"bars": [bar]})))
    return report_input(bundle, counted=True)


def _filed(run: EvalRun, case: int, filed: bool | None, *, lost: bool = False) -> EvalResult:
    """A trial read on whether it filed; None for one nothing recorded; ``lost``, one the setup broke."""
    return make_eval_result(
        id=f"{run.candidate_model}-{case}",
        eval_run_id=run.id,
        scope_id=run.scope_id,
        model=run.candidate_model,
        test_case_id=f"tc-{case}",
        goal_state_outcomes=[] if filed is None or lost else [GoalStateOutcome(expression=FILED, passed=filed)],
        host_measures={},
        rubric_scores=[],
        infra_error="the setup broke" if lost else None,
    )


@pytest.mark.parametrize(
    ("rate", "recorded", "status"),
    [
        pytest.param(0.85, "all", "met", id="read_whole"),
        pytest.param(0.70, "passes", "unclear", id="its_failures_unread"),
        pytest.param(0.70, "failures", "unclear", id="its_passes_unread"),
    ],
)
def test_a_bar_on_a_check_is_met_or_missed_only_whichever_way_the_unread_trials_went(
    rate: float, recorded: str, status: str
) -> None:
    """``brisk`` files on seven in ten against a bar of seven in ten, and its failures, or two in three of its passes, went
    unrecorded: the recorded trials alone read met, or missed."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        def read(case: int) -> bool | None:
            filed = case < 200 * rate
            if not candidate or recorded == "all":
                return filed
            kept = filed if recorded == "passes" else not filed or case % 3 == 0
            return filed if kept else None

        return [_filed(run, case, read(case)) for case in range(200)]

    held = _barred(trials, FILED, 0.70, FILED)
    (bar,) = (one for one in held.bars if one.arm == BRISK)
    assert isinstance(bar, BarRead) and bar.status == status
    assert ("trials were not read on it, counted at both ends" in (bar.why or "")) is (recorded != "all")


def test_a_bar_is_not_met_by_an_arm_that_fails_on_every_case_it_would_have_got_wrong() -> None:
    """Every answer it gave scored five against a bar of four and a half; it failed on three cases in ten."""
    held = _barred(_ended("refused"), RESOLVES, 4.5, FILED, CITED)

    (bar,) = (one for one in held.bars if one.arm == BRISK)
    assert (bar.value, bar.status) == (5.0, "unclear")
    assert "48 trials were not read on it, counted at both ends" in (bar.why or "")


def _measured(asked: Asked, *measures: MetricDescriptor) -> Asked:
    """The campaign on a host that declares ``measures`` too."""
    families = asked.profile.measures.families
    registry = MeasureRegistry((*TOYHOST_MEASURES, CITED_MEASURE, *measures), families=families)
    return replace(asked, profile=replace(asked.profile, measures=registry))


def _graded(
    name: str,
    reader_name: str,
    data_type: Literal["boolean", "numeric"],
    *,
    higher_is_better: bool = True,
    value_range: tuple[float, float] | None = None,
) -> MetricDescriptor:
    return CITED_MEASURE.model_copy(
        update={
            "value_range": value_range,
            "name": name,
            "reader_name": reader_name,
            "data_type": data_type,
            "higher_is_better": higher_is_better,
            "description": f"{reader_name}, as the host reads it.",
        }
    )


_DEPTH = _graded("depth_score", "Depth score", "numeric")
_LEFT_OUT = "20 trials were not read on it and are left out, since the measure declares no range"
_UNCLAIMED = f"{_LEFT_OUT}; 8 of them failed, so declare a range on the measure to have them counted"


def _deep(cases: int, *, failed: int, unrecorded: int) -> Trials:
    """``brisk`` answers deeper than ``steady``; its first trials failed, and the next hold no depth."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        def one(case: int) -> EvalResult:
            depth = {_DEPTH.name: 8.0 + case % 5 / 10 if candidate else 5.0 + case % 3 / 10}
            gone = candidate and case < failed + unrecorded
            ended = _ENDED["refused"] if gone and case < failed else {}
            return _filed(run, case, not ended).model_copy(update={"host_measures": {} if gone else depth, **ended})

        return [one(case) for case in range(cases)]

    return trials


def _deep_campaign(*, failed: int, unrecorded: int) -> tuple[EvalCampaign, CampaignBundle]:
    """Sixty cases of :func:`_deep` under a bar of six on the depth, which decides the question beside the pass rate."""
    trials = _deep(60, failed=failed, unrecorded=unrecorded)
    asked = _measured(asked_campaign((FILED,), asked=True, primary=("passed", _DEPTH.name), trials=trials), _DEPTH)
    bar = BarOverride(measure_id=_DEPTH.name, threshold=6.0, direction="higher_is_better")
    return campaign_of(replace(asked, campaign=redeclared(asked.campaign, design={"bars": [bar]})))


def test_trials_nothing_recorded_leave_a_claim_on_a_measure_with_no_range_as_it_reads_and_are_counted() -> None:
    held = report_input(_deep_campaign(failed=0, unrecorded=20)[1], counted=True)

    contrast = _contrasts(held)[_DEPTH.name]
    assert (contrast.verdict, contrast.unread_left_out) == ("improved", (0, 20))
    assert contrast.unknown_passes is None and contrast.luck is not None and contrast.failed_left_out is None
    (bar,) = (one for one in held.bars if one.arm == BRISK)
    assert bar.status == "met" and (bar.why or "").endswith(f"({_LEFT_OUT})")


def test_an_arm_that_failed_wins_no_claim_on_a_measure_with_no_range_and_every_surface_says_why() -> None:
    """``brisk`` reads three points deeper and clears the bar on the forty trials left: eight of the other twenty failed,
    and nothing bounds what they would have read."""
    campaign, bundle = _deep_campaign(failed=8, unrecorded=12)
    held = report_input(bundle, counted=True)

    contrast = _contrasts(held)[_DEPTH.name]
    assert contrast.verdict == "not_separated" and contrast.reason == _UNCLAIMED
    assert (contrast.luck, contrast.luck_range, contrast.interval) == (None, None, None)
    assert contrast.unknown_passes is not None and contrast.unknown_passes.opposed
    assert (contrast.unknown_passes.arm, contrast.unknown_passes.arm_ran, contrast.failed_left_out) == (20, 60, 8)
    assert contrast.unread_left_out == (0, 20) and contrast.turned().unread_left_out == (20, 0)
    (read,) = (one for one in held.bars if one.arm == BRISK)
    assert read.status == "unclear" and _UNCLAIMED in (read.why or "") and "straddles" not in (read.why or "")
    rows = [line for line in code_page(campaign, bundle).splitlines() if "Depth score" in line and _UNCLAIMED in line]
    assert any("undecided" in row and "not read)" in row for row in rows), "the contrast's row, with no luck figure"
    assert any("undecided: the interval clears the bar only over the trials that were read" in row for row in rows)
    assert not any(word in row for row in rows for word in ("shown better", "likely better", "improved", "cleared:"))
    look, forms = block_look(held, fact_arms(held)), PageForms.of(held)
    compared = compare_table(held, PageCompare(arms=[BRISK], measures=[_DEPTH.name]), look, forms=forms)
    assert compared is not None and _UNCLAIMED.replace("read on it", "read on Depth score") in " ".join(compared.notes)
    rows_told = [row for table in every_table(held, look, forms=forms) for row in table.rows if "verdict" in row]
    (told,) = (row["verdict"] for row in rows_told if _UNCLAIMED in (row["verdict"].flag or ""))
    assert told.value == "Undecided"
    (aspect,) = bundle.aspects
    report = build_code_only_report(aspect, assembled_at="2026-12-24T00:00:00+00:00")
    spoken = [verdict for verdict in report.verdicts if verdict.name == _DEPTH.name]
    gate = gate_verdicts([one for one in spoken if one.kind == "contrast"])
    assert gate.outcome == "undecided" and gate.render().count(_UNCLAIMED) == 1
    assert {
        (one.kind, one.outcome) for one in spoken if one.reason == "failed_left_out" and _UNCLAIMED in one.words
    } == {
        ("bar", "undecided"),
        ("contrast", "not_separated"),
    }


@pytest.mark.parametrize("higher", [True, False], ids=["higher_is_better", "lower_is_better"])
@pytest.mark.parametrize(
    ("failing", "leading", "verdict"),
    [
        (BRISK, BRISK, "not_separated"),
        (BRISK, STEADY, "regressed"),
        (STEADY, BRISK, "improved"),
        (STEADY, STEADY, "not_separated"),
    ],
)
def test_a_claim_against_the_arm_that_failed_stands_on_a_measure_with_no_range(
    failing: str, leading: str, verdict: str, higher: bool
) -> None:
    """Failing cannot have flattered the other arm's lead."""
    measure = _graded("depth_score", "Depth score", "numeric", higher_is_better=higher)

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        arm = BRISK if candidate else STEADY

        def one(case: int) -> EvalResult:
            read = (8.0 if (arm == leading) is higher else 5.0) + case % (5 if candidate else 3) / 10
            failed = arm == failing and case < 10
            held = {"host_measures": {}, **_ENDED["refused"]} if failed else {"host_measures": {measure.name: read}}
            return _filed(run, case, not failed).model_copy(update=held)

        return [one(case) for case in range(40)]

    asked = _measured(asked_campaign((FILED,), asked=True, primary=(measure.name,), trials=trials), measure)
    contrast = _contrasts(report_input(campaign_of(asked)[1], counted=True))[measure.name]
    assert contrast.verdict == verdict and sum(contrast.unread_left_out or ()) == 10
    withheld = verdict == "not_separated"
    assert (contrast.luck is None, contrast.interval is None, contrast.failed_left_out == 10) == (withheld,) * 3


#: A share of a reply's fields, which has two ends.
_FIELDS = _graded("field_share", "Fields right", "numeric", value_range=(0.0, 1.0))
#: The checks the runner fills in as failed on a trial whose model refused before any was read.
_FILLED = {"goal_state_outcomes": [GoalStateOutcome(expression=FILED, passed=False)]}


def _refusing(
    refuses: Callable[[str, int, int], bool], *, tries: int = 1, held: Mapping[str, Any] = _FILLED, read_on: int = 60
) -> Trials:
    """Sixty cases, each answered trial of which files, resolves and, on the first ``read_on`` cases, gets every field
    right; ``refuses`` says of an arm, a case and a try that its model refused, and ``held`` what such a trial holds."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        def one(case: int, k: int) -> EvalResult:
            at = {"id": f"{run.candidate_model}-{case}-{k}", "k_iteration": k}
            answered = {
                "host_measures": {_FIELDS.name: 1.0, _DEPTH.name: 8.0 + case % 5 / 10} if case < read_on else {},
                **_scored(True),
            }
            refused = {"goal_state_outcomes": [], **_ENDED["refused"], **held}
            gone = refuses(BRISK if candidate else STEADY, case, k)
            return _filed(run, case, True).model_copy(update=at | (refused if gone else answered))

        return [one(case, k) for case in range(60) for k in range(1, tries + 1)]

    return trials


def _bars_of(asked: Asked, *arms: str) -> dict[tuple[str, str], BarVerdict]:
    """Each of ``arms``' verdicts on a bar on every kind of reading, over the campaign those arms alone ran."""
    bars = [
        BarOverride(measure_id=measure, threshold=threshold, direction="higher_is_better")
        for measure, threshold in ((RESOLVES, 4.0), (_FIELDS.name, 0.7), (_DEPTH.name, 6.0), (FILED, 0.5))
    ]
    campaign = redeclared(asked.campaign, design={"bars": bars})
    ran = {f"run-b-{arm}": arm for arm in arms}
    (aspect,) = campaign.aspects
    only = campaign.model_copy(update={"aspects": [aspect.model_copy(update={"run_ids": list(ran)})]})
    return {
        (ran[run], bar.measure_id): verdict
        for bar in replace(asked, campaign=only).bundle().bar_adjudications
        for verdict in bar.verdicts
        for run in verdict.run_ids
    }


@pytest.mark.parametrize("refused", [2, 3])
def test_one_arm_clears_no_bar_on_the_cases_it_did_not_refuse(refused: int) -> None:
    """A measurement of ``brisk`` alone, whose model refuses a third of the cases on two tries of three, or on every one:
    refusing more read "cleared" where refusing less read "undecided"."""
    trials = _refusing(lambda _arm, case, k: case < 20 and k <= refused, tries=3)
    read = _bars_of(_measured(asked_campaign(trials=trials), _FIELDS, _DEPTH), BRISK)

    for measure in (RESOLVES, _FIELDS.name):
        bar = read[BRISK, measure]
        assert (bar.n, bar.n_unread, bar.decision) == (180 - 20 * refused, 20 * refused, "undecided")
    depth = read[BRISK, _DEPTH.name]
    assert (depth.n_unread_left_out, depth.n_failed_left_out, depth.decision) == (
        20 * refused,
        20 * refused,
        "undecided",
    )
    assert (read[BRISK, FILED].n, read[BRISK, FILED].n_unread) == (180, 0), "a goal check already counts them as failed"


def test_two_arms_that_refuse_the_same_cases_clear_no_bar_and_neither_is_favoured() -> None:
    primary = (RESOLVES, _FIELDS.name, _DEPTH.name)
    trials = _refusing(lambda _arm, case, _k: case < 20)
    asked = _measured(asked_campaign((FILED,), asked=True, primary=primary, trials=trials), _FIELDS, _DEPTH)

    read = _bars_of(asked, STEADY, BRISK)
    for arm in (STEADY, BRISK):
        assert {(read[arm, one].n_unread, read[arm, one].decision) for one in (RESOLVES, _FIELDS.name)} == {
            (20, "undecided")
        }
        assert (read[arm, _DEPTH.name].n_unread_left_out, read[arm, _DEPTH.name].decision) == (20, "undecided")
    compared = _contrasts(report_input(campaign_of(asked)[1], counted=True))
    for measure in (RESOLVES, _FIELDS.name, _DEPTH.name):
        assert compared[measure].unknown_passes is None and compared[measure].unread_left_out is None
        assert (compared[measure].n_cases, compared[measure].verdict) == (40, "not_separated")


@pytest.mark.parametrize(
    ("held", "unread"),
    [
        pytest.param(_FILLED, (0, 5), id="the_check_filled_in_as_failed"),
        pytest.param(
            {"goal_state_outcomes": [GoalStateOutcome(expression="ticket.closed", passed=False)]},
            (0, 5),
            id="held_to_another_check",
        ),
        pytest.param({"goal_state_outcomes": []}, (5, 5), id="no_check_recorded"),
    ],
)
def test_a_reading_about_some_cases_only_is_not_widened_to_a_case_an_arm_answered_without_it(
    held: Mapping[str, Any], unread: tuple[int, int]
) -> None:
    """Fields are read on the first forty cases. ``brisk`` refuses ten past them that ``steady`` answered, with no fields
    to read, and five nobody answered, which alone could have had some. A goal check needs no such guess: a refused
    trial carries the checks it was held to."""
    trials = _refusing(lambda arm, case, _k: case >= (45 if arm == BRISK else 55), held=held, read_on=40)
    read = _bars_of(_measured(asked_campaign(trials=trials), _FIELDS, _DEPTH), STEADY, BRISK)

    assert {read[arm, _FIELDS.name].n_unread for arm in (STEADY, BRISK)} == {unread[1]}
    assert read[BRISK, _DEPTH.name].n_unread_left_out == unread[1]
    assert read[STEADY, FILED].n_unread == unread[0]


def test_a_call_that_took_no_turn_is_not_unread_on_a_turn_s_time() -> None:
    """Ten of ``brisk``'s calls were refused before a turn, which a turn's time does not apply to; ten ran out of time
    and hold none. Its time is read without those ten, and says so."""
    first_word = _graded("first_word_ms", "Time to first word", "numeric", higher_is_better=False).model_copy(
        update={"merit_axis": "latency"}
    )

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        def one(case: int) -> EvalResult:
            timed = {"host_measures": {first_word.name: 900.0 + case % 7 if candidate else 1500.0 + case % 5}}
            ended = {"goal_state_outcomes": [], **_ENDED["refused" if case < 10 else "timed_out"]}
            return _filed(run, case, True).model_copy(update=ended if candidate and case < 20 else timed)

        return [one(case) for case in range(80)]

    asked = _measured(asked_campaign((FILED,), asked=True, trials=trials), first_word)
    design = {"merit_axes": ["quality", "latency"]}
    _, bundle = campaign_of(replace(asked, campaign=redeclared(asked.campaign, design=design)))

    read = _contrasts(report_input(bundle, counted=True))[first_word.name]
    assert (read.verdict, read.unread_left_out) == ("improved", (0, 10))


def test_arms_compared_with_no_control_say_what_a_measure_with_no_range_leaves_out() -> None:
    asked = _measured(asked_campaign((FILED,), trials=_deep(60, failed=8, unrecorded=12)), _DEPTH)
    bundle = campaign_bundle(asked.bundle())
    first, second = bundle.arms
    marked = bundle.model_copy(update={"arms": [first.model_copy(update={"reference": True}), second]})

    held = report_input(marked, counted=True)
    (contrast,) = (one for one in held.every_contrast if one.measure == _DEPTH.name)
    assert sorted(contrast.unread_left_out or ()) == [0, 20] and contrast.failed_left_out == 8
    assert contrast.luck is None and contrast.unknown_passes is not None and contrast.unknown_passes.opposed


def test_a_bar_on_a_goal_check_that_the_lost_trials_could_turn_leads_the_first_screen_and_is_sized() -> None:
    """Of ``brisk``'s 900 trials the setup lost 40, and 800 of the other 860 filed: over the bar of nine in ten, and under
    it had the 40 failed. The bar names the check by its text and the figures stand under its measure."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        return [_filed(run, case, case >= 100 or not candidate, lost=candidate and case < 40) for case in range(900)]

    held = _barred(trials, FILED, 0.90, FILED)
    (bar,) = (one for one in held.bars if one.arm == BRISK)
    assert bar.status == "met" and held.scoreboard[BRISK].lost == {"infra": 40}
    raised = raise_caveats(held)
    (lost,) = (one for one in raised if one.kind == "trials_lost")
    assert lost.reach == "report" and lost.id in screen(held, raised).reasons
    (criterion,) = held.criteria
    assert criterion.measure == goal_check_measure(FILED)
    figure = resolve(f"settle.criteria.{criterion.id}.{BRISK}.overall.cases_needed_two_sided_80", held)
    assert isinstance(figure.value, int | float) and figure.value > 0


def _floored(rate: float, share: float) -> tuple[str, ReportInput]:
    """Both arms filing on ``rate`` of 400 cases, ``share`` of ``brisk``'s not read on whether it cited, under a floor of
    ten points: the page and the report input."""
    trials = read_alike(400, short=BRISK, share=share, seed=7, rates=(rate, rate))
    asked = asked_campaign((FILED, CITED), asked=True, floors=[RateDrop(max_points=10)], trials=trials)
    campaign, bundle = campaign_of(asked)
    return code_page(campaign, bundle), report_input(bundle, counted=True)


@pytest.mark.parametrize(
    ("bad", "share", "status"),
    [
        pytest.param((0, 0), 0.3, "unclear", id="enough_unread_to_break_it"),
        pytest.param((0.05, 0.4), 0.05, "broken", id="broken_whatever_the_few_unread_held"),
        pytest.param((0.3, 0.05), 0.05, "held", id="held_whatever_the_few_unread_held"),
    ],
)
def test_a_check_and_its_negation_always_get_one_floor_status(
    bad: tuple[float, float], share: float, status: str
) -> None:
    """Whether a reply leaked, where lower is better, and whether it was kept safe, of the same trials: ``bad`` is the
    share of steady's that leaked, then of brisk's, and ``share`` that of brisk's not read on either."""
    kept = _graded("kept_safe", "Kept safe", "boolean")
    leaked = _graded("leaked", "Leaked", "boolean", higher_is_better=False)
    rng = Random(4)

    def spread(part: float) -> list[bool]:
        held = [case < 400 * part for case in range(400)]
        rng.shuffle(held)
        return held

    leaks, unread = {arm: spread(part) for arm, part in zip((STEADY, BRISK), bad, strict=True)}, spread(share)

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        def one(case: int) -> EvalResult:
            slipped = leaks[BRISK if candidate else STEADY][case]
            read = {} if candidate and unread[case] else {leaked.name: slipped, kept.name: not slipped}
            return _filed(run, case, True).model_copy(update={"host_measures": read})

        return [one(case) for case in range(400)]

    floors = [RateDrop(max_points=10, reading=one.name) for one in (kept, leaked)]
    asked = _measured(asked_campaign((FILED,), asked=True, floors=floors, trials=trials), kept, leaked)
    held = report_input(campaign_of(asked)[1], counted=True)

    assert [floor.status for floor in held.floors] == [status, status]
    assert {floor.open_on_unread for floor in held.floors} == {status == "unclear"}


def test_a_floor_only_unread_trials_hold_open_is_sized_by_no_count_of_cases() -> None:
    page, held = _floored(0.97, 0.3)

    (floor,) = held.floors
    assert floor.status == "unclear" and floor.open_on_unread
    row = next(line for line in page.splitlines() if line.startswith("| brisk | record the checks |"))
    assert row.startswith("| brisk | record the checks | record the checks |") and "cases," not in row
    with pytest.raises(UnstatedFigure, match="Record the checks, or fix what made those trials fail, then run again"):
        resolve(f"settle.floor.b.{floor.floor}.{BRISK}.cases_needed_80", held)


def _read_at(share: float, rates: tuple[float, float], margin: float | None = None) -> ReportInput:
    """400 cases each arm files on its share of, steady's then brisk's, ``share`` of ``brisk``'s not read on whether it
    cited, on an aspect declaring ``margin``."""
    trials = read_alike(400, short=BRISK, share=share, seed=7, rates=rates)
    asked = asked_campaign((FILED, CITED), asked=True, trials=trials)
    (aspect,) = asked.campaign.aspects
    margined = asked.campaign.model_copy(update={"aspects": [aspect.model_copy(update={"margin": margin})]})
    return report_input(campaign_of(replace(asked, campaign=margined))[1], counted=True)


@pytest.mark.parametrize(
    ("share", "rates", "margin", "line", "path"),
    [
        (0.5, (0.75, 0.95), None, "zero", f"settle.passed.b.{BRISK}.{STEADY}.cases_needed_80"),
        (0.3, (0.97, 0.97), 10.0, "margin", f"settle.margin.b.{BRISK}.cases_needed_two_sided_80"),
    ],
    ids=["better", "within_the_margin"],
)
def test_a_reading_only_unread_trials_hold_open_is_sized_by_no_count_of_cases(
    share: float, rates: tuple[float, float], margin: float | None, line: str, path: str
) -> None:
    """On the trials that were read ``brisk`` is better, or within the margin; the others hold it open."""
    held = _read_at(share, rates, margin)

    (reading,) = held.aspects[0].readings
    assert reading.reading == "unclear" and reading.open_on_unread == [line]
    assert "were not read on every check, enough to change this" in (reading.why or "")
    with pytest.raises(UnstatedFigure, match="more cases would not settle it"):
        resolve(path, held)
    for caveat in raise_caveats(held):
        if caveat.kind == "unsettled":
            assert plan_of(held, caveat) == Plan(unsized="not_read", arms=(BRISK, STEADY))
    whole = _read_at(0, rates, margin)
    assert whole.aspects[0].readings[0].open_on_unread == [] and resolve(path, whole).value


def test_a_reading_held_for_the_trials_not_graded_is_sized_by_no_count_of_cases() -> None:
    """``brisk`` files on far more of the trials that were graded, and the setup lost a third of its own and none of
    ``steady``'s. New cases would lose as many, so no number of them settles it: the size is refused, saying what to mend."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        ran = read_alike(60, short=BRISK, share=0, seed=7, rates=(0.4, 0.95))(run, candidate=candidate)
        gone = {"infra_error": "the service was unreachable"}
        return [one.model_copy(update=gone) if candidate and at % 3 == 0 else one for at, one in enumerate(ran)]

    asked = asked_campaign((FILED, CITED), asked=True, trials=trials)
    held = report_input(campaign_of(asked)[1], counted=True)
    (reading,) = held.aspects[0].readings
    assert reading.reading == "unclear" and reading.held_open == "lost" and reading.open_on_unread == []
    assert "too uneven a loss to compare the two" in (reading.why or "")
    with pytest.raises(UnstatedFigure, match="Fix why they were lost, then run it again"):
        resolve(f"settle.passed.b.{BRISK}.{STEADY}.cases_needed_80", held)
    unsettled = CaveatEntry(id="unsettled:b", kind="unsettled", reach="report", arms=[BRISK], readings=["b/passed"])
    assert plan_of(held, unsettled) == Plan(unsized="not_graded", arms=(BRISK, STEADY))


def test_a_row_and_a_check_that_part_on_the_trials_not_read_each_say_why() -> None:
    """``brisk`` cites on every try and is judged on one try in two: the row holds the unjudged tries open and the check
    does not, over the same per-case values. Each row is called once (owner ruling, 2026-12-24), so no line sets the row
    against a contrast of its own: the pass rate's row says what holds it open, beside the check's call."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        first = told_where_right(160, short=BRISK, rates=(1, 1), seed=3)(run, candidate=candidate)
        cited = [
            result.model_copy(update={"host_measures": {CITED: candidate or case % 3 > 0}})
            for case, result in enumerate(first)
        ]
        unjudged = {"rubric_scores": [], "judge_cannot_tell": {RESOLVES: "The transcript does not say."}}
        return [
            result.model_copy(
                update={"id": f"{result.id}-{k}", "k_iteration": k, **(unjudged if candidate and k == 2 else {})}
            )
            for result in cited
            for k in (1, 2)
        ]

    asked = asked_campaign((CITED, RESOLVES), asked=True, primary=("passed", CITED), trials=trials)
    campaign, bundle = campaign_of(asked)

    page = code_page(campaign, bundle)
    assert "160 of brisk's 320 trials were not read on every check, enough to change this" in page
    rows = {row.split("|")[2].strip(): row for row in page.splitlines() if row.startswith("| Q1 |")}
    assert "| Shown better |" in rows["Source cited"]
    assert (
        "No call: 160 of the arm's 320 trials were not read on every check, enough to change this" in rows["Pass rate"]
    )
    assert "over the same per-case values" not in page


@pytest.mark.parametrize(("read_on", "said"), [(1, True), (40, False)])
def test_a_check_read_on_some_cases_only_says_so_beside_the_pass_counts(read_on: int, said: bool) -> None:
    """Neither arm was read on whether it cited past the first ``read_on`` of forty cases, so each passes there without it."""

    def trials(run: EvalRun, *, candidate: bool) -> list[EvalResult]:
        return [
            result if case < read_on else result.model_copy(update={"host_measures": {}})
            for case, result in enumerate(
                read_alike(40, short=BRISK, share=0, seed=7, rates=(1, 1))(run, candidate=candidate)
            )
        ]

    campaign, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, trials=trials))
    line = f"The pass rate reads Source cited on {read_on} of 40 cases"
    assert (line in code_page(campaign, bundle)) is said


def test_a_campaign_read_whole_holds_no_word_of_an_unread_trial() -> None:
    asked = asked_campaign((FILED, CITED), asked=True, trials=read_alike(40, short=BRISK, share=0, seed=7))
    campaign, bundle = campaign_of(asked)

    page, stored = code_page(campaign, bundle), bundle.model_dump_json()
    assert not re.search(r"not read on|not read\b|left out", page)
    added = "unknown_passes|unread_left_out|n_unread|n_unread_left_out|n_left_unread|n_left_failed|open_on_unread"
    added += "|n_failed_left_out|failed_left_out|n_ran"
    assert not re.search(rf'"({added})"', stored)
