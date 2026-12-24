"""Every reading holds a claim only where the trials it was not read on could not undo it, whichever way they went.

A judge that cannot tell on one version's wrong answers, or a recorder that misses its failures, leaves its right ones
alone. So a check, a judged dimension or a score is read with every trial it applies to and was not read on counted at
each end of its scale, the arm's at one and the control's at the other, and says a direction, a guardrail held or
breached, or a bar cleared or missed only where both agree with the trials that were read.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``scoring.unread_readings`` returning nothing: a check's own row, a bar, the frontier's boundary pillar.
- ``bundle.comparisons._read_both_ways`` handed the pass's trials alone (``_counts_on`` returning None): the quick
  comparisons, the primary dimension, a check's own row.
- ``stats.guardrail_whichever_way`` keeping the graded decision, or reading one end alone.
- ``bars._covering_the_unread`` widening nothing (a schedule's bars too, in ``test_schedule_bars.py``).
- ``floors.project_rate`` counting cases where only unread trials hold a rate open; ``settle`` sizing one.
- ``report_margins.measures_named`` looking a goal check's bar up by its text alone.
- ``ChangeLuck.clause`` or the page's headline giving a figure to a gap that could run either way.
- ``contrasts._comparison_cases`` calling an answered case not run.
- ``scorecard._reconciled`` blaming the interval; ``pass_rule._some_cases`` leaving out the cases a check applied to.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from random import Random
from typing import Any, Self

import pytest

from packages.evals.tests.aspect_support import redeclared
from packages.evals.tests.factories import make_eval_result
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
    told_where_right,
)
from threetears.evals import Eval, Judge, Result
from threetears.evals.analysis.caveats import Plan, plan_of, raise_caveats, screen
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report.figure_keys import resolve
from threetears.evals.analysis.report_input import BarRead, ReportInput
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel.declaration import BarOverride, RateDrop
from threetears.evals.kernel.metrics import goal_check_measure
from threetears.evals.schema import RubricDim, StopReason
from threetears.evals.schema.models import EvalResult, EvalRun, GoalStateOutcome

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


def _version(cases: int, rate: float, *, seed: int, untold: float = 0.0) -> Callable[..., Any]:
    """A version right on exactly ``rate`` of the cases, whose judge cannot tell on that share of its wrong answers."""
    held = [case < round(cases * rate) for case in range(cases)]
    Random(seed).shuffle(held)
    drawn = Random(seed + 1000)
    said = [_RIGHT if right else _UNTOLD if drawn.random() < untold else _WRONG for right in held]

    async def answer(case: dict[str, Any]) -> str:
        return said[int(case["n"])]

    return answer


async def _compared(
    today: Callable[..., Any],
    cheap: Callable[..., Any],
    *,
    cases: int = 80,
    scored: bool = False,
    guarded: bool = False,
) -> Result:
    """``today`` against ``cheap`` on the quick path, decided on what the judge says of them, or, ``guarded``, on a check
    both hold with the judge's dimension a guardrail at ten points."""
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
        [answered, judge] if guarded else [judge],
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
    assert "20 of the arm's 80 trials were not read on it, enough to change this" in row["verdict"]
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
    luck to have given, so no line says how often luck alone would."""
    trials = read_alike(400, short=STEADY, share=0.3, seed=2, drawn=True)
    campaign, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, trials=trials))

    page = code_page(campaign, bundle)
    headline = next(line for line in page.splitlines() if line.startswith("**Pass rate: "))
    assert "3 points higher than steady, no sign of a difference. " in headline
    assert "luck alone would do this" not in page and "| — (not read) | no sign of a difference |" in page


def test_a_check_s_own_row_reads_the_trials_it_was_not_recorded_on_and_never_calls_them_not_run() -> None:
    """``brisk`` cites on every reply it files and files on four in ten; whether it cited is recorded on those alone."""
    trials = cited_where_filed(160, brisk=0.4, steady=0.75, seed=7)
    campaign, bundle = campaign_of(asked_campaign((FILED, CITED), asked=True, trials=trials))

    row = next(line for line in code_page(campaign, bundle).splitlines() if line.startswith("| Source cited |"))
    assert "| undecided |" in row and "clearly better" not in row
    assert "96 of the control's left out, not read on the other side; 96 of the arm's 160 trials not read |" in row
    assert "not run" not in row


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


def test_a_floor_only_unread_trials_hold_open_is_sized_by_no_count_of_cases() -> None:
    page, held = _floored(0.97, 0.3)

    (floor,) = held.floors
    assert floor.status == "unclear" and floor.open_on_unread
    row = next(line for line in page.splitlines() if line.startswith("| brisk | record the checks |"))
    assert row.startswith("| brisk | record the checks | record the checks |") and "cases," not in row
    with pytest.raises(UnstatedFigure, match="Record the checks, then run again"):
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


def test_a_row_and_a_check_that_part_on_the_trials_not_read_say_so() -> None:
    """``brisk`` cites on every try and is judged on one try in two: the row holds the unjudged tries open and the check
    does not, over the same per-case values. The interval's strictness is no reason for it."""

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

    campaign, bundle = campaign_of(asked_campaign((CITED, RESOLVES), asked=True, trials=trials))

    said = next(line for line in code_page(campaign, bundle).splitlines() if "over the same per-case values" in line)
    assert "brisk's row reads undecided and its contrast on Source cited reads improved" in said
    assert "160 of brisk's 320 trials were not read on every check, enough to change this" in said
    assert "bounded interval" not in said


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
    assert not re.search(r"not read on|not read\b", page)
    assert not re.search(r'"(unknown_passes|n_unread|n_left_unread|open_on_unread)"', stored)
