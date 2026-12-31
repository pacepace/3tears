"""A finished run as a short summary: how it ended, how its cells came out, and each measure's mean.

What an eval's result carries for each arm (:class:`~threetears.evals.quick.result.Result`), what the CLI prints after a launch and what the
``run_get`` action reads. It is read from the store, never from the job that ran, so a summary of a run finished in another process
says the same thing as one made the moment it ended.

Every count is over the run's stored results, and each result is classified once by
:func:`~threetears.evals.kernel.result_condition.classify_result`: scored normally, failed by the candidate, or
excluded as a fault of the rig. A measure's mean is over the results that carry it, and its ``n``
says how many did, so a mean over two results of five is never mistaken for one over five.

**A classifier's run is read as one.** A kind that classifies lands ``match`` and ``confusion_cell``,
core measures no host declares, and the summary reads them wherever a result carries them: ``match``
as a measure whose mean is the share of answers that matched, and the ``confusion_cell`` counts as the
confusion matrix and each label's precision, recall and F1, counted by
:func:`~threetears.evals.analysis.confusion.label_statistics` as the analysis bundle counts them.

**A cost or latency measure is read over the turns the candidate took**
(:func:`~threetears.evals.kernel.result_condition.delivered_a_turn`), as every analysis surface reads it
(:func:`~threetears.evals.kernel.metrics.summary_population`): a call the model refused or errored on
carries a round trip and an empty spend, and averaged in they read as a fast, free run. What was left out
is counted beside the mean — the failures that took no turn apart from the results excluded as a fault of
the rig — and a run none of whose results took a turn says ``no successful results`` instead of a number.

**A judged run's rubric is read too.** Each dimension a judge scored is summarised over the results that
carry its score, beside how many the judge could not tell on, and the judge's spend is the sum of the
results' ``judge`` usage rows — unknown, never zero, when any judge call went unpriced. Each unit dimension
(``EvalTemplate.unit_rubric``) is read beside them, as the rate the report's rows carry
(:func:`~threetears.evals.kernel.unit_rubric.projected_unit_dim_readings`), with the units it was read over and the
results it could not be read on (:class:`UnitDimensionSummary`). So is the
template's intent, which the judge reads beside every answer: an unjudged run's is read by nothing that
grades it, so its summary leaves it out.

**So is what every role spent.** Each role a result's usage rows name — the candidate, the judge, a simulator,
an inner agent the candidate called, a paid external API — is summed on its own line (:class:`RoleSpend`), unknown
rather than zero when any of its calls went unpriced, with an external API's own units (search credits, quota
units) beside it per provider, and the results' blended cost below as the total. A line per role rather than a
line for the candidate and one for a judge: a run whose inner agent spent most of its money printed the
other two and hid it, and a judge campaign — every trial bills the ``judge`` role — printed no spend at all. A run
whose results reported nothing carries none of it.

**So are its goal-state checks.** Each check the results carry is counted as every per-check rate counts
it (:func:`~threetears.evals.kernel.result_condition.counted_goal_verdicts`): passed as it evaluated, failed on every
check of a result the candidate failed, and in no count for a result excluded as a fault of the rig.

**So is each kind of case.** When any case of the run declares a stratum (``EvalTestCase.stratum``), every
measure is read again over each stratum's results alone (:class:`StratumSummary`), the cases declaring none
their own stratum, and a stratum of fewer than ``STRATUM_MIN_CASES`` cases is said to be too few to read alone.
A run none of whose cases declares one carries no strata and reads as before.

**Its words are served with it.** Every line :meth:`EvalSummary.render` prints is a field of the summary's JSON
(each a ``computed_field``): the run's line, its results line, why it stopped, its spend cap, each measure's
state and line, the confusion and per-label lines, each stratum's lines, the intent, each judged dimension, each unit
dimension, the self-judging warning,
each role's spend and the total, and each goal check (each error is ``errors`` itself, printed as written) —
and ``text``, all of it as one string.
So a browser shows the words this package wrote, and ``render`` is those fields joined, never a second spelling.
A summary read back from its JSON re-derives them and discards what the document said.
"""

from __future__ import annotations

import math

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, PrivateAttr, computed_field, model_validator

from threetears.evals.analysis.agreement import InterJudgeDimension, InterJudgeTally
from threetears.evals.analysis.confusion import ConfusionCount, LabelStatistics, confusion_matrix, label_statistics
from threetears.evals.analysis.run_ending import RunEnding, stopped_short
from threetears.evals.kernel.numbers import UNPRICED
from threetears.evals.analysis.reporting import (
    ModelIdentityTally,
    RequestSettingsReading,
    RequestSettingsTally,
    SelfJudgingTally,
    UnconfirmedModelIdentity,
    model_identity_disclosure,
    request_settings_disclosure,
    self_judging_text,
)
from threetears.evals.analysis.stats import INTERVAL_LEVEL
from threetears.evals.analysis.report.figures import NO_SUCCESSFUL_RESULTS
from threetears.evals.analysis.quantities import display_scale
from threetears.evals.kernel import NotFoundError, CONFUSION_CELL_MEASURE, JUDGE_KIND, MATCH_MEASURE, ResultOutcome
from threetears.evals.kernel.result_condition import JUDGE_CANNOT_TELL_OUTCOME
from threetears.evals.kernel.result_condition import classify_result
from threetears.evals.kernel.result_condition import counted_goal_verdicts
from threetears.evals.kernel.result_condition import delivered_a_turn
from threetears.evals.schema import (
    COST_CAP_ORIGINS,
    USAGE_ROLES,
    CostCapOrigin,
    EvalResult,
    EvalRun,
    GoalCheckProof,
    RubricScale,
    UsageRole,
)
from threetears.evals.schema.base import without_computed_field_echo
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.host.sweepables import UNCAPPED_SPEND
from threetears.evals.schema.models import (
    CHECK_REFUSED_UNDER_CURRENT_GRAMMAR,
    ArmSchedule,
    BudgetStop,
    HoldRefusal,
    UnitScore,
    goal_check_proofs_as_read,
    stale_goal_check_proofs,
    unit_dim_reading_names,
)
from threetears.evals.kernel.metrics import MetricDescriptor, describe_measure, goal_check_of, summary_population
from threetears.evals.kernel.host.bars import DEFAULT_PASS_THRESHOLD
from threetears.evals.analysis.bundle.schema import TrialState
from threetears.evals.analysis.style import check_held
from threetears.evals.kernel.scoring import FailedCheck, PassStandard, trial_verdict
from threetears.evals.kernel.surface import STRATUM_MIN_CASES
from threetears.evals.kernel.template_content import template_edited_since
from threetears.evals.kernel.text_block import one_line
from threetears.evals.kernel.unit_rubric import UNIT_LOST_OUTCOME, projected_unit_dim_readings
from threetears.evals.analysis.report.words import judged_heading, stratum_name, stratum_names
from threetears.evals.analysis.report.aspect.common import NO_STRATUM
from threetears.evals.analysis.report.aspect.method import CHECK_PROOF_WORDS, NOT_SHOWN_TO_MEASURE
from threetears.evals.analysis.report.aspect.readings import TOO_FEW_CASES
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.kernel.remedies import FIND_RUN
from threetears.evals.kernel.run_pages import RUN_RESULTS_PAGE, iter_run_results


def dollars_text(amount: float | None) -> str:
    """Spend as a person reads it, by the one money rule (:func:`~threetears.evals.kernel.numbers.spell_dollars`): cents
    under $100, whole dollars from it, so a sentence and the table beside it read one amount alike. The stored value is
    never rounded. Public because two surfaces print spend, a run's summary and the agent-facing rendering of its
    results, and one rule for both is what keeps one amount from reading two ways.

    A cheap model's call costs a few hundred-thousandths of a dollar: such an amount reads ``under $0.01``, which says
    something was spent. An amount that is not there, a cost no client could price, is :data:`UNPRICED`, never ``$0``,
    which would say the spend was measured and was nothing.

    :param amount: Dollars, as stored; ``None`` when the amount went unpriced.
    :return: The amount: ``$0`` for zero, ``$0.50``, ``$7,560``, ``-$1,235``, ``under $0.01``; :data:`UNPRICED` for
        ``None``.
    """
    if amount is None:
        return UNPRICED
    # A host's own line has no page, so the amount takes its form from a surface's forms of its own.
    return PageForms.off_page().money_total(amount).text


def _plural(count: int, noun: str) -> str:
    """``count`` and ``noun``, with the noun's plural ``s`` unless it is one."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def budget_stop_line(stops: Sequence[BudgetStop]) -> str:
    """The one line a run stopped by a per-run ceiling is reported with, written from the stop records.

    Every figure is read off the records, which were taken from the counters, so no number on the line is
    parsed from or rounded through prose. Money reads as ``$`` (:func:`dollars_text`) and the metered calls as
    counts, through the one number rule (:func:`~threetears.evals.kernel.numbers.format_number`). A run both ceilings stopped at one boundary reads both, in the order given, and says the
    cells that never started once, since a boundary has one, and then the cells that ran but were not judged, when
    the cost cap set any aside (as the cap refused their judging, where the refusal it records was for something it
    could not price rather than too little left), and last the first hold the cap refused, a cell's rubric dims or a
    claim criterion, and why: with what it had left for it where the cap was short of it, so an operator can size the
    cap from it. For example::

        stopped by its metered-call ceiling: 40 of 40 at the stop, 47 once 3 running cells finished (+7); 12 cells not started
        stopped by its cost cap: $1.80 of $2.67 at the stop, $2.10 once 3 running cells finished (-$0.57); 0 cells not started; 2 cells not judged, as the cap had too little left for their judging; the cap first refused a cell's rubric dims, which asked it to hold $0.95, the most it could cost, with $0.87 of the cap left for it

    :param stops: The run's ``budget_stops``, at least one.
    :return: One sentence, without indentation.
    :raises ValueError: ``stops`` is empty.
    """
    if not stops:
        raise ValueError("a stop line is written from at least one stop record")
    forms = PageForms.off_page()

    def money(value: float | None) -> str:
        return UNPRICED if value is None else forms.money_limit(value).text

    def calls(value: float | None) -> str:
        return forms.lone(value).text

    segments: list[str] = []
    for position, stop in enumerate(stops):
        show: Callable[[float | None], str]
        if stop.currency == "cost_usd":
            what, show = "its cost cap", money
        else:
            what, show = "its metered-call ceiling", calls
        settled = (
            f"{show(stop.landed_final)} once {_plural(stop.cells_in_flight, 'running cell')} finished "
            f"({'+' if stop.overshoot >= 0 else '-'}{show(abs(stop.overshoot))})"
            if stop.cells_in_flight
            else "no cell was running"
        )
        unpriced = (
            f"{_plural(stop.unpriced_results, 'result')} spent what could not be priced, with "
            if stop.unpriced_results
            else ""
        )
        segment = f"{unpriced}{show(stop.landed_at_stop)} of {show(stop.ceiling)} at the stop, {settled}"
        segments.append(f"stopped by {what}: {segment}" if position == 0 else f"by {what}: {segment}")
    not_started = max(stop.cells_not_started for stop in stops)
    line = f"{'; '.join(segments)}; {_plural(not_started, 'cell')} not started"
    not_judged = sum(stop.cells_not_judged for stop in stops)
    refused = next((stop.refusal for stop in stops if stop.refusal is not None), None)
    if not_judged:
        # The reason follows the refusal's cause: an unpriced one refused the judging with room left, or none counted.
        why = (
            "as the cap refused their judging"
            if refused is not None and refused.cause != "short"
            else "as the cap had too little left for their judging"
        )
        line += f"; {_plural(not_judged, 'cell')} not judged, {why}"
    if refused is not None:
        line += f"; {_refused_hold(refused, money)}"
    return line


def _refused_hold(refusal: HoldRefusal, money: Callable[[float | None], str]) -> str:
    """The clause of a stop line that states the first hold the cost cap refused and why, so an operator can size the
    cap from it.

    :param refusal: The cost cap's record of it.
    :param money: How the line writes an amount.
    :return: The clause, opening ``the cap first refused``.
    """
    subject = "a cell's rubric dims" if refusal.criterion is None else f"claim criterion {refusal.criterion}"
    if refusal.cause == "short":
        return (
            f"the cap first refused {subject}, which asked it to hold {money(refusal.hold)}, the most it could cost, "
            f"with {money(refusal.left)} of the cap left for it"
        )
    asked = (
        f"the cap first refused {subject}, which could not be priced"
        if refusal.hold is None
        else f"the cap first refused {subject}, which asked it to hold {money(refusal.hold)}"
    )
    if refusal.cause == "unpriced_phase":
        sent = "a call or bill of it could not be priced" if refusal.hold is not None else "sent one call at a time"
        return f"{asked}; {sent}, it was refused once the run's spend reached the cap"
    if refusal.cause == "unpriced_running":
        return f"{asked}, while the running cells' spend could not be priced, so the cap could count nothing beside it"
    return f"{asked}, after a recorded result spent what could not be priced, which refuses every hold"


#: How one measure came out over a run, as the summary states it: ``measured`` (a mean), ``not_a_number`` (it is
#: carried, as words, and never averaged), ``in_confusion_matrix`` (a classifier's cells, counted in the matrix),
#: ``no_successful_results`` (every result carrying it took no turn), ``all_excluded`` (every result carrying it
#: was excluded as a fault of the rig) or ``not_carried`` (no result carries it).
MeasureState = Literal[
    "measured", "not_a_number", "in_confusion_matrix", "no_successful_results", "all_excluded", "not_carried"
]


class MeasureLine(BaseModel):
    """One measure's state over a run, and the line :meth:`EvalSummary.render` prints for it.

    :ivar name: The measure.
    :ivar state: How it came out (:data:`MeasureState`).
    :ivar text: The line, without indentation.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    state: MeasureState
    text: str


#: Said beside a guardrail's level in one run's summary, which has no control to decide it against.
_GUARDRAIL_ALONE = "a guardrail: held, breached or undecided is decided only against a control, in a comparison"


class RunMeasureSummary(BaseModel):
    """One measure over a run's results.

    :ivar name: The measure, as the host declares it.
    :ivar n: How many results carry it.
    :ivar mean: Their mean — a boolean measure's is its rate; ``None`` when none does, or for a text
        measure, whose words are listed by the analysis bundle and never averaged.
    :ivar minimum: The lowest value; ``None`` when none does.
    :ivar maximum: The highest value; ``None`` when none does.
    :ivar n_no_turn: How many results carrying it were left out of ``n`` and the mean because the candidate's
        model refused or errored and took no turn. Only a cost or latency measure leaves any out; 0 for
        every other.
    :ivar n_faulted: How many results carrying it were left out of ``n`` and the mean as a fault of the rig. Only
        a cost or latency measure leaves any out; 0 for every other.
    :ivar n_ungraded: How many results carry none because the test setup lost them (a grader raised, a judge's call
        failed) before one was read, so ``n`` is said beside them and never reads as every result.
    :ivar guardrail: Whether the host declares it a guardrail, something no arm may get worse on. A run alone has no
        control to hold it against, so its level here is no verdict: held, breached or undecided is decided
        only against a control, in a comparison.
    :ivar unit: The unit the host declares its values in; empty when it declares none. Its line states the mean, the
        minimum and the maximum on one ruler chosen over the three, as a report states a measure on one ruler.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    n: int
    mean: float | None
    minimum: float | None
    maximum: float | None
    n_no_turn: int = 0
    n_faulted: int = 0
    n_ungraded: int = 0
    guardrail: bool = False
    unit: str = ""


class GoalCheckSummary(BaseModel):
    """One goal-state check over a run's results.

    :ivar check: The check, as the template states it.
    :ivar passed: How many results it counts as passed.
    :ivar n: How many results count for it: every result carrying it but those excluded as a fault of the rig.
    :ivar proof: Whether the check was shown, when the run launched, to tell its outcomes apart
        (``EvalRun.goal_check_proofs``); ``None`` for a run that recorded none, which reads as unproven.
        Only ``proven`` reads as measuring the behaviour: an unproven or refuted check's pass rate may be
        what a candidate that did nothing would score, and :meth:`render` says so beside it.
    :ivar did_nothing_passed: Of ``did_nothing_cases``, how many cases a candidate that did nothing passes — the
        check graded against each case's untouched starting state with no calls made. Set where each case's
        seed is in hand (an eval's world with state); ``None`` elsewhere.
    :ivar did_nothing_cases: The cases that baseline was graded over; ``None`` with it.
    :ivar stale_proof: The run recorded the check ``proven`` under an older proof rule
        (:func:`~threetears.evals.schema.models.goal_check_proofs_as_read`), so ``proof`` reads
        ``unproven`` and the check needs re-proving by a new launch.
    :ivar refused: Why the grammar refused the check when the run launched, for a check a template stored before
        the rule still carried; ``None`` otherwise. Such a check is graded on none of the run's results,
        which are not rig faults for it: ``excluded`` counts them.
    :ivar excluded: The results a refused check was not graded on — every result of the run; 0 otherwise.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    check: str
    passed: int
    n: int
    proof: GoalCheckProof | None = None
    did_nothing_passed: int | None = None
    did_nothing_cases: int | None = None
    stale_proof: bool = False
    refused: str | None = None
    excluded: int = 0

    @property
    def proven(self) -> bool:
        """Whether the pass rate measures the behaviour: shown at launch to beat doing nothing."""
        return self.proof == "proven"

    def line(self) -> str:
        """The check as :meth:`EvalSummary.render` prints it: its pass count, and, unless proven, why it is not one.

        :return: One line, without indentation.
        """
        if self.refused is not None:
            return (
                f"goal check {self.check}: {CHECK_REFUSED_UNDER_CURRENT_GRAMMAR} ({self.refused}); graded on none "
                f"of the {self.excluded} result(s) — rewrite the check and launch again"
            )
        head = f"goal check {self.check}: passed {self.passed}/{self.n}"
        baseline = None
        if self.did_nothing_passed is not None and self.did_nothing_cases:
            baseline = f"a candidate that did nothing passes it in {self.did_nothing_passed} of {self.did_nothing_cases} case(s)"
        if self.proven:
            return head if baseline is None else f"{head} ({baseline})"
        # The page's words for a check not shown to beat doing nothing, and what follows from it; then what this run
        # measured a candidate that did nothing to pass, which only a launch knows.
        reason = {
            "refuted": CHECK_PROOF_WORDS["refuted"],
            "unproven": (
                "unproven: its proof was recorded under an earlier proof rule and needs re-proving by a new launch"
                if self.stale_proof
                else CHECK_PROOF_WORDS["unproven"]
            ),
            None: "unproven: this run recorded no proof that it can tell acting from doing nothing",
        }[self.proof]
        measured = None
        if self.did_nothing_passed is not None and self.did_nothing_cases:
            measured = f"at launch one passed it in {self.did_nothing_passed} of {self.did_nothing_cases} case(s)"
        return f"{head} — {reason}; {NOT_SHOWN_TO_MEASURE}" + ("" if measured is None else f"; {measured}")


class DimensionSummary(BaseModel):
    """One judged rubric dimension over a run's results.

    :ivar name: The dimension, as the template's rubric names it.
    :ivar scale: How it was answered: ``ordinal`` (1 to 5) or ``pass_fail`` (1 pass, 0 fail); ``None`` when
        no result carries a score to say.
    :ivar n: How many results carry a score on it.
    :ivar mean: Their mean; ``None`` when none does.
    :ivar minimum: The lowest score; ``None`` when none does.
    :ivar maximum: The highest score; ``None`` when none does.
    :ivar cannot_tell: How many results the judge answered it could not score on it — not failures, and in no mean.
    :ivar n_ungraded: How many results carry no score on it because the test setup lost them (the judge's call failed),
        so ``n`` is said beside them and never reads as every result.
    :ivar second_judges: How far each second judge asked about this run agreed with its judge on this dimension
        (:func:`~threetears.evals.analysis.inter_judge_agreement`): n, exact agreement and kappa, beside the score
        it qualifies. Empty when no second judge was asked — agreement between judges is then unmeasured.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    scale: RubricScale | None
    n: int
    mean: float | None
    minimum: float | None
    maximum: float | None
    cannot_tell: int
    n_ungraded: int = 0
    second_judges: list[InterJudgeDimension] = []


class UnitDimensionSummary(BaseModel):
    """One unit dimension over a run's results: how often a result's units pass, each unit judged on its own.

    Each result is read as the report's rows read it
    (:func:`~threetears.evals.kernel.unit_rubric.projected_unit_dim_readings`): the share of its scored units that pass.
    A result excluded as a fault of the rig is in none of the counts, and one whose output holds no unit has no rate.

    :ivar name: The dimension, as the template's unit rubric names it.
    :ivar n: How many results carry a rate.
    :ivar n_units: How many units those results' rates were read over.
    :ivar rate: The mean of the results' rates, each result counting once whatever its units; ``None`` when none carries
        one.
    :ivar lost: How many results lost their rate to a unit's failed call.
    :ivar cannot_tell: How many results the judge could tell on none of the units of.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    n: int
    n_units: int
    rate: float | None
    lost: int
    cannot_tell: int


#: How one result came out, as :func:`~threetears.evals.kernel.result_condition.classify_result` classifies it: graded normally,
#: failed by the candidate (it counts against the candidate), or excluded as a fault of the rig (it counts for nothing);
#: or, of a result graded normally, ``not_judged``: the run's cost cap set its judging aside, so its
#: measures and checks count and its judged readings leave it out (``EvalResult.judging_set_aside``).
CaseOutcome = Literal["scored", "not_judged", "failed", "excluded"]

#: Each case outcome as a case line prints it.
_OUTCOME_WORDS: dict[CaseOutcome, str] = {
    "scored": "scored",
    "not_judged": "not judged",
    "failed": "failed",
    "excluded": "excluded",
}


def _set_aside_by_the_cap(whose: str) -> str:
    """The one wording of a judging the cost cap set aside, for the results line and the case line: it names no cause,
    since the stop line gives the cause the cap's record holds (too little left, or a result it could not price)."""
    return f"the cost cap set {whose} judging aside"


#: What a case the cost cap set aside unjudged says about itself, where a case that failed or was excluded gives its
#: error: why nothing scored it, and what judges it.
NOT_JUDGED_LINE = (
    f"not judged: {_set_aside_by_the_cap('its')}; re-judge it (regrade with apply), or launch again with a higher cap"
)

_CASE_OUTCOMES: dict[ResultOutcome, CaseOutcome] = {
    ResultOutcome.OK: "scored",
    ResultOutcome.CANDIDATE_FAIL: "failed",
    ResultOutcome.INFRA_EXCLUDE: "excluded",
}


class JudgeGrade(BaseModel):
    """One rubric dimension's score on one answer, or a unit dimension's on one unit of it, with the judge's reason.

    :ivar dimension: The dimension, as the rubric names it.
    :ivar scale: ``ordinal`` (1 to 5) or ``pass_fail`` (1 pass, 0 fail).
    :ivar score: The score.
    :ivar reasoning: What the judge said about the answer, or the unit, when it scored it.
    :ivar unit: The unit scored, by its index in the answer's cut (``Segment.unit``, from 0); ``None`` (left out) on a
        dimension judged once per answer.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    dimension: str
    scale: RubricScale
    score: int
    reasoning: str
    unit: int | None = Field(default=None, exclude_if=lambda value: value is None)


def _units_by_dimension(result: EvalResult, said: Callable[[UnitScore], str | None]) -> dict[str, dict[int, str]]:
    """What ``said`` reads off each unit of each unit dimension, by dimension then unit, where it reads anything."""
    read = {
        dim: {unit.unit: words for unit in held.units if (words := said(unit)) is not None}
        for dim, held in result.unit_scores.items()
    }
    return {dim: units for dim, units in read.items() if units}


def _check_missed(
    check: FailedCheck, catalog: Mapping[str, MetricDescriptor], *, answer: JsonValue, expected: str | None
) -> str:
    """One check a trial failed, as a miss reads it: a goal check by its expression, a label by the answer it got
    against the one expected, and any other check as its pass rule words it at the value that failed it."""
    if check.measure == MATCH_MEASURE:
        return f"answered {_shown_value(answer)}, expected {_shown_value(expected)}"
    if goal_check_of(check.measure) is not None:
        return f"goal check {check.expression} failed"
    return check_held(check.measure, catalog[check.measure], failed=True)


def _judged_missed(grade: JudgeGrade, threshold: int) -> str:
    """One judged dimension under the bar, as a miss reads it: a pass/fail one failed, a 1–5 one scored under the
    level the pass rule asks, each with the judge's reason on one line."""
    reason = " ".join(grade.reasoning.split())
    # Named as every surface names a judged dimension (``answer grounded (judged)``), never by its stored id.
    named = judged_heading(grade.dimension)
    if grade.scale == "pass_fail":
        return f"the judge failed it on {named}: {reason}"
    return f"the judge scored {named} {grade.score} of 5, under the bar of {threshold}: {reason}"


class CaseResult(BaseModel):
    """One case's answer on one repeat, every grade it got, and why it failed or was excluded.

    What :meth:`EvalSummary.results` and :meth:`EvalSummary.misses` return, one per result, so a run's answers
    can be read after it ends without the store it ran in.

    :ivar case: The case's name: its own ``id`` when the case carries one, else its place in the list given, from 1
        (``"1"`` is the first, the first line of a cases file), the number the report page calls it by. The summary's
        :attr:`EvalSummary.errors` name cases the same way.
    :ivar case_id: The stored test case's id, which the page's Trials table orders its trials by.
    :ivar input: The case, as given.
    :ivar expected: A classifier's expected label for the case; ``None`` when the run classified nothing.
    :ivar stratum: The kind of case it is, as its stored test case declares it (``EvalTestCase.stratum``); ``None``
        when it declares none.
    :ivar repeat: Which repeat of the case this is, from 1 to ``k``.
    :ivar outcome: ``scored``, ``failed`` (the candidate's failure, counted against it) or ``excluded`` (a fault
        of the rig — a scorer that raised, a judge that failed — counted for nothing).
    :ivar answer: The candidate's answer as returned (its ``repr`` when JSON could not hold it); ``None`` when it
        gave none.
    :ivar fields_present: Whether the answer held each field the graders read off it, by field, as its grading found it
        (an answer stored as its ``repr`` no longer shows which it held); ``None``, and left out, where no field was
        graded or the result was recorded before gradings kept it.
    :ivar scores: Each grade the result carries, by measure: every scorer's value, and a classifier's ``match``
        and ``confusion_cell``.
    :ivar judged: Each rubric dimension the judge scored, with its reason, then each unit a unit dimension's judge
        scored, naming its unit; empty for an unjudged run.
    :ivar judge_cannot_tell: Each dimension the judge said it could not score, with its reason. Not a failure.
    :ivar units_cannot_tell: For each unit dimension, each unit its judge said it could not score, with its reason. Left
        out when there is none.
    :ivar units_failed: For each unit dimension, each unit whose judge call gave no answer, with why; the result then
        carries no rate on it. Left out when there is none.
    :ivar goal_checks: Each goal-state check, by its expression, and whether the end state passed it.
    :ivar errors: Why the result failed or was excluded, as the run recorded it, or why the cost cap left it unjudged
        (:data:`NOT_JUDGED_LINE`); empty for a scored result.
    :ivar missed_because: Why the result is a miss, one line per reason; empty when it is not one. A miss is a
        trial its pass rule failed (``state`` is ``failed``), and the reasons are what failed it: the candidate's own
        failure alone where it failed, else each check it failed as pass^k and the page read them
        (:func:`~threetears.evals.kernel.scoring.failed_checks`: a goal check, a label that is not the expected one, a
        check the host declares, worded by :func:`~threetears.evals.analysis.style.check_held` at the value that
        failed it), and each judged dimension under the bar. A scorer that is no check is never a reason, whatever
        its value, and a lost trial is never a miss: it says nothing about the candidate.
    :ivar cost_usd: What the result spent, as reported and priced; ``None`` when any of it went unpriced.
    :ivar state: How the trial ended as the report's page reads it
        (:func:`~threetears.evals.kernel.scoring.trial_verdict`): ``passed`` when every check the template
        declares passed, ``failed``, or ``lost`` to the test setup. A case passes, on the console's first line as
        on the page, when it has a repeat not lost and none failed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    case: str
    case_id: str
    input: JsonValue
    expected: str | None = None
    stratum: str | None = None
    repeat: int
    outcome: CaseOutcome
    answer: JsonValue = None
    fields_present: dict[str, bool] | None = Field(default=None, exclude_if=lambda held: held is None)
    scores: dict[str, bool | float | str] = {}
    judged: list[JudgeGrade] = []
    judge_cannot_tell: dict[str, str] = {}
    units_cannot_tell: dict[str, dict[int, str]] = Field(default={}, exclude_if=lambda held: not held)
    units_failed: dict[str, dict[int, str]] = Field(default={}, exclude_if=lambda held: not held)
    goal_checks: dict[str, bool] = {}
    errors: list[str] = []
    missed_because: list[str] = []
    cost_usd: float | None = None
    state: TrialState
    #: The stratum's name among the strata of the summary that handed the result out (:meth:`EvalSummary.results`),
    #: where two of its ids would print alike and so each prints as its id; None prints the stratum by its own name.
    _stratum_printed: str | None = PrivateAttr(default=None)

    @property
    def missed(self) -> bool:
        """Whether the result is a miss (:attr:`missed_because` says why)."""
        return bool(self.missed_because)

    @classmethod
    def of(
        cls,
        result: EvalResult,
        *,
        case: str,
        given: JsonValue,
        expected: str | None,
        answer: JsonValue,
        stratum: str | None = None,
        catalog: Mapping[str, MetricDescriptor] | None = None,
        rubric_threshold: int = DEFAULT_PASS_THRESHOLD,
        fields_present: dict[str, bool] | None = None,
    ) -> CaseResult:
        """One stored result, read as a case result.

        :param result: The stored result.
        :param case: The case's name.
        :param given: The case, as given.
        :param expected: A classifier's expected label, or ``None``.
        :param answer: The candidate's answer, as its kind stored it.
        :param stratum: The stratum the case declares, or ``None``.
        :param catalog: Each measure the result carries, described as the host declares it, which says which are checks;
            the state and the misses are read through it exactly as the page reads its trials.
        :param rubric_threshold: The 1–5 level a judged dimension must reach, as the page's trials read it.
        :param fields_present: Whether the answer held each graded field, as its kind recorded it, or ``None``.
        :return: The case result, its state and its miss reasons by the page's own reading of a trial
            (:attr:`missed_because`).
        """
        outcome = _CASE_OUTCOMES[classify_result(result)]
        if outcome == "scored" and result.judging_set_aside:
            outcome = "not_judged"
        errors = (
            []
            if outcome == "scored"
            else [NOT_JUDGED_LINE]
            if outcome == "not_judged"
            else [
                error
                for error in (
                    result.runner_error,
                    None if result.judge_error is None else f"judge: {result.judge_error}",
                )
                if error
            ]
        )
        judged = [
            JudgeGrade(dimension=score.dim, scale=score.scale, score=score.score, reasoning=score.reasoning)
            for score in result.rubric_scores
        ]
        unit_grades = [
            JudgeGrade(
                dimension=dim,
                scale=unit.score.scale,
                score=unit.score.score,
                reasoning=unit.score.reasoning,
                unit=unit.unit,
            )
            for dim, held in result.unit_scores.items()
            for unit in held.units
            if unit.score is not None
        ]
        goal_checks = {check.expression: check.passed for check in result.goal_state_outcomes}
        described = catalog or {}
        verdict = trial_verdict(result, PassStandard(threshold=rubric_threshold, catalog=described))
        missed: list[str] = []
        if verdict.state == "failed" and verdict.cause not in ("check", "judged"):
            # The candidate's own failure: what its checks and its judge read off a failed turn says nothing more.
            missed.extend(f"failed: {error}" for error in errors or ["the candidate failed"])
        elif verdict.state == "failed":
            missed.extend(
                _check_missed(check, described, answer=answer, expected=expected) for check in verdict.failed_checks
            )
            missed.extend(
                _judged_missed(grade, rubric_threshold) for grade in judged if grade.dimension in verdict.below_bar
            )
        return cls(
            case=case,
            case_id=result.test_case_id,
            input=given,
            expected=expected,
            stratum=stratum,
            repeat=result.k_iteration,
            outcome=outcome,
            answer=answer,
            fields_present=fields_present,
            scores=dict(result.host_measures),
            judged=[*judged, *unit_grades],
            judge_cannot_tell=dict(result.judge_cannot_tell),
            units_cannot_tell=_units_by_dimension(result, lambda unit: unit.cannot_tell),
            units_failed=_units_by_dimension(result, lambda unit: unit.error),
            goal_checks=goal_checks,
            errors=errors,
            missed_because=missed,
            cost_usd=result.cost_usd,
            state=verdict.state,
        )

    def render(self) -> str:
        """The result as a few lines of text: the case, the answer, the grades, and why it missed or failed.

        :return: The text, without a trailing newline.
        """
        # The stratum by the name every surface prints for it, among its summary's strata where a summary handed it
        # out; :attr:`stratum` keeps its id.
        kind = "" if self.stratum is None else f"{self._stratum_printed or stratum_name(self.stratum)}, "
        head = (
            f"case {self.case} ({kind}repeat {self.repeat}, {_OUTCOME_WORDS[self.outcome]}): "
            f"answered {_shown_value(self.answer)}"
        )
        if self.expected is not None:
            head += f", expected {_shown_value(self.expected)}"
        lines = [head]
        forms = PageForms.off_page()
        grades = [
            f"{name} {value if isinstance(value, str | bool) else forms.lone(value, measure=name).text}"
            for name, value in self.scores.items()
            if name != CONFUSION_CELL_MEASURE
        ]
        if grades:
            lines.append(f"  grades: {', '.join(grades)}")
        lines.extend(
            # one line: the reasoning's words, rejoined by single spaces, hold no line break
            f"  judged {grade.dimension}{'' if grade.unit is None else f' on unit {grade.unit}'}: {grade.score} — "
            f"{' '.join(grade.reasoning.split())}"
            for grade in self.judged
        )
        lines.extend(
            # one line: the reason's words, rejoined by single spaces, hold no line break
            f"  judged {dimension}: could not tell — {' '.join(reason.split())}"
            for dimension, reason in self.judge_cannot_tell.items()
        )
        lines.extend(
            # one line: the reason's words, rejoined by single spaces, hold no line break
            f"  judged {dimension} on unit {unit}: {said} — {' '.join(reason.split())}"
            for said, held in (("could not tell", self.units_cannot_tell), ("no answer", self.units_failed))
            for dimension, units in held.items()
            for unit, reason in units.items()
        )
        lines.extend(
            f"  goal check {check}: {'passed' if passed else 'failed'}" for check, passed in self.goal_checks.items()
        )
        lines.extend(f"  error: {one_line(error)}" for error in self.errors)
        lines.extend(f"  missed: {one_line(reason)}" for reason in self.missed_because)
        return "\n".join(lines)


class ProviderUnits(BaseModel):
    """What an external API metered over a run, in its own unit, for one provider.

    :ivar provider: Who was called, as the host names it; ``None`` where the caller could not say.
    :ivar unit: The provider's unit (``credits``, ``quota_units``).
    :ivar units: How many the results' rows report, summed within this provider and unit only — two providers'
        units are never added together.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str | None
    unit: str
    units: int


#: Why a model-metered role's call carries no dollars: its client priced nothing for it (a local model, a client that
#: prices nothing) — the one way such a row comes to hold none.
MODEL_CALL_UNPRICED = "its client reported no price for them"

#: Why an external call carries no dollars in a run that declared external rates: neither a charge its provider
#: reported nor a rate the run declared for its provider and unit priced it (a call the candidate's own tools made is
#: counted as volume and never priced).
EXTERNAL_CALL_UNPRICED = "neither a charge their provider reported nor a rate the run declared priced them"

#: Why an external call carries no dollars in a run that declared no external rate, whose total sums none.
EXTERNAL_NOT_COUNTED = "the run declared no external rate, so its total sums no external dollars"

#: What a role whose calls all went unanswered spent (RoleSpend.answers_nothing): nothing, over no answered call, so it
#: neither prices nor unprices its line and the run's total (owner, 2026-10-27).
_NO_ANSWERED_CALL = "no spend, over no answered call"

#: Why a call of a role this build does not know carries no dollars: a newer build recorded the role, and only it
#: knows how the role is priced.
UNKNOWN_ROLE_UNPRICED = "the build that recorded this role knows how it is priced, and this one does not"


class RoleSpend(BaseModel):
    """What one role spent over a run, summed from its results' usage rows.

    **Priced and unpriced are stated side by side, never folded.** A role some of whose calls went unpriced spent the
    priced calls' dollars AND something nobody can put a number on, so it states both: its priced dollars and a count
    of its unpriced calls, with why they are unpriced. A role read as wholly unknown the moment one call went
    unpriced dropped dollars the run's total still counted, so its lines no longer added up to it.

    **A role this build does not know is its own line, under its own name.** A newer minor can add a usage role
    (an open vocabulary); its rows are summed here like any other role's, after the roles this build knows, and its
    line says the role is one this build does not know — never folded into a known role, and never read as
    ``external``, whose metering is a fact of that role alone. Whether a role is known is a fact about the build
    reading the line, not about the line, so :attr:`known` is a Python property of the reading build and is never
    serialised: the wire shape carries ``role`` alone, and a client in another language compares it against the
    roles *it* knows.

    :ivar role: The role (:data:`~threetears.evals.schema.UsageRole`): one of
        :data:`~threetears.evals.schema.USAGE_ROLES`, or one a newer build recorded.
    :ivar calls: How many calls its rows count.
    :ivar uncounted_rows: How many of its usage rows reported no call count. Their calls are not in ``calls``, and
        how many there were is unknown, never 0.
    :ivar cost_usd: What its priced calls cost, summed as priced when they were made; ``None`` when none was priced.
    :ivar unpriced_calls: How many of its calls carry no dollars.
    :ivar counted: Whether the run's total (each result's blended cost) sums this role. Every model-metered role is;
        the ``external`` role is only in a run that declared external rates.
    :ivar units: The ``external`` role's own metering, per provider and unit; empty for every other role.
    :ivar answers_nothing: Whether every usage row of the role held only unanswered calls
        (``RoleUsage.answers_nothing``), read off the rows, never off the sums: it spent nothing, over no answered
        call, so its line says so, and the run's total and spend-cap lines read it as no spend reported.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: UsageRole
    calls: int
    cost_usd: float | None
    unpriced_calls: int = 0
    uncounted_rows: int = 0
    counted: bool = True
    units: list[ProviderUnits] = []
    answers_nothing: bool = False

    @property
    def known(self) -> bool:
        """Whether the role is one this build knows; ``False`` for a role a newer build recorded."""
        return self.role in USAGE_ROLES

    @property
    def unpriced_because(self) -> str | None:
        """Why its unpriced calls carry no dollars, as true for its run; ``None`` when every call was priced, and when
        it answered no call (:attr:`answers_nothing`), which left nothing to price."""
        if self.answers_nothing or (not self.unpriced_calls and self.cost_usd is not None):
            return None
        if not self.known:
            return UNKNOWN_ROLE_UNPRICED
        if self.role != "external":
            return MODEL_CALL_UNPRICED
        return EXTERNAL_CALL_UNPRICED if self.counted else EXTERNAL_NOT_COUNTED

    def calls_text(self) -> str:
        """How many calls its rows count, and how many rows counted none: an uncounted row is never read as 0 calls."""
        if not self.uncounted_rows:
            return f"{self.calls} call(s)"
        rows = f"{self.uncounted_rows} usage row(s) that reported no call count"
        return f"{self.calls} call(s) and {rows}" if self.calls else rows

    def money_text(self) -> str:
        """Its dollars over its calls: the priced calls' cost (or :data:`UNPRICED`), and how many are unpriced and why;
        no spend where it answered no call (:attr:`answers_nothing`)."""
        if self.answers_nothing:
            return _NO_ANSWERED_CALL
        money = UNPRICED if self.cost_usd is None else PageForms.off_page().money_total(self.cost_usd).text
        text = f"{money} over {self.calls_text()}"
        if (because := self.unpriced_because) is None:
            return text
        if self.cost_usd is None:
            return f"{text}: {because}"
        return f"{text}, {self.unpriced_calls} of them {UNPRICED}: {because}"

    def line(self) -> str:
        """The role's spend line: its priced dollars and unpriced calls, and whether the run's total leaves it out."""
        outside = "" if self.counted or self.unpriced_because == EXTERNAL_NOT_COUNTED else "; not in the total"
        if not self.known:
            return f"{self.role} spend (a role this build does not know): {self.money_text()}{outside}"
        if self.role != "external":
            return f"{self.role} spend: {self.money_text()}{outside}"
        metered = ", ".join(
            f"{units.units} {units.unit}" + (f" ({units.provider})" if units.provider else "") for units in self.units
        )
        return f"external spend: {metered or 'no units counted'}, {self.money_text()}{outside}"


def _reported_spend(spend: Sequence[RoleSpend]) -> bool:
    """Whether some result reported spend: a role answered some call (:attr:`RoleSpend.answers_nothing`). A run none
    of whose calls were answered reported none, as a run with no usage row did, whatever roles its lines name."""
    return any(not role.answers_nothing for role in spend)


def _shown_value(value: Any) -> str:
    """A value as a result's line prints it: a string quoted, anything else as written."""
    return repr(value) if isinstance(value, str) or value is None else str(value)


class StratumSummary(BaseModel):
    """One stratum of a run: its cases' results, each measure read over them alone.

    A run's pooled mean is dominated by its commonest kind of case, so a run whose cases declare strata
    (``EvalTestCase.stratum``) is read again per stratum, by the same rules as the pooled figures.

    :ivar stratum: The stratum, as its cases declare it; ``None`` for the cases of the run that declare none.
    :ivar n_cases: Cases of the run's frozen case set in it.
    :ivar n_results: Results stored over them.
    :ivar measures: Each measure over those results alone, as :attr:`EvalSummary.measures` reads it over all of
        them — every one but ``confusion_cell``, whose counts are the run's confusion matrix.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    stratum: str | None
    n_cases: int
    n_results: int
    measures: list[RunMeasureSummary]

    @property
    def too_few(self) -> bool:
        """Whether it holds fewer cases than a stratum needs to be read on its own (:data:`STRATUM_MIN_CASES`)."""
        return self.n_cases < STRATUM_MIN_CASES


class EvalSummary(BaseModel):
    """One run, summarised.

    :ivar run_id: The run.
    :ivar scope_id: The scope it is stored in.
    :ivar template_id: The template it ran; ``None`` for an ad-hoc run of explicit cases.
    :ivar candidate_model: The arm's candidate model.
    :ivar arm: The arm's name, where a comparison named its arms apart from their model
        (an eval comparing plainly named arms, every arm at one shared model); ``None`` elsewhere, and for a
        summary read back from the store.
    :ivar status: How the run ended, as stored (``completed``, ``failed``, ``cancelled``, ...).
    :ivar k_runs: Repeats per case.
    :ivar n_cases: Cases in the run's frozen case set.
    :ivar n_results: Results stored.
    :ivar n_scored: Results scored normally.
    :ivar n_not_judged: Results the run's cost cap set aside unjudged: their measures count, their judged readings
        leave them out. Not among ``n_scored``.
    :ivar n_candidate_failed: Results the candidate failed: they count against it.
    :ivar n_excluded: Results excluded as a fault of the rig: they count for nothing.
    :ivar measures: Each measure the host declares, over the results that carry it, then ``match`` and
        ``confusion_cell`` when a result carries them and the host does not declare them.
    :ivar confusion: The confusion matrix of the results' ``confusion_cell`` values, by expected then
        predicted label; empty for a run that classified nothing.
    :ivar labels: Each label's precision, recall and F1 from the same observations, by label, each interval
        over the cases behind it (a case classified k times is one draw); empty with the matrix.
    :ivar judged: Each rubric dimension a judge scored or could not tell on, in the order first met; empty
        for an unjudged run.
    :ivar unit_dimensions: Each unit dimension the judge asked of the results' units, in the order first met; left out
        for a run that asked none.
    :ivar strata: The run read again per stratum of its cases (:class:`StratumSummary`), named strata in name order
        then the cases declaring none; empty when none of its cases declares a stratum, so an unstratified
        run reads pooled, with nothing per stratum.
    :ivar goal_checks: Each goal-state check the results carry, in the order first met; empty for a run
        with none.
    :ivar intent: The template's intent, which a judged run's judge read beside every answer; ``None`` for an
        unjudged run, and for a template edited since the run launched, whose intent is no longer the one
        the judge read.
    :ivar intent_source: Where the intent came from, as the caller that wrote the template says it
        (an eval: ``"from <runner>'s docstring"`` or a generic
        default); ``None`` for an intent stated outright, and for a summary read back from the store,
        which keeps the intent but not its source.
    :ivar second_judge_calls: How many calls second judges asked about this run made, as the out-of-run ledger records
        them under purpose ``second_judge``. Measurement cost: never in :attr:`spend` or :attr:`total_cost_usd`.
    :ivar second_judge_cost_usd: What those calls cost; ``None`` when any went unpriced, and when none was made.
    :ivar spend: What each role spent (:class:`RoleSpend`), in :data:`~threetears.evals.schema.UsageRole`'s order, for
        every role the results' usage rows name; empty for a run whose results left no usage row. A run none of whose
        calls were answered holds a line per role naming them, each :attr:`RoleSpend.answers_nothing`, and reported
        no spend: it states no total, and its spend-cap line reads as a run's with no usage row does.
    :ivar total_cost_usd: The results' cost summed (each result's blended ``cost_usd``) — what the counted roles'
        dollars add up to, external units aside; ``None`` when any result's cost is unknown (its line then states
        the counted roles' priced dollars and their unpriced calls), and for a run whose results reported no
        spend.
    :ivar errors: Each failed or excluded result's error, and each result the cost cap left unjudged, prefixed by its
        case, then the run's own. A case is named
        as the caller that summarised the run named it (an eval: its own
        ``id``, else its place from 1), else by its stored test case id.
    :ivar arm_schedule: How the run's arm shared time and provider capacity with the other arms of its launch, as the
        run records it (``EvalRun.arm_schedule``): ``interleaved``, ``sequential`` or ``concurrent``, the last
        co-loading its providers with every arm at once; ``None`` for a run that records none.
    :ivar max_cost_usd: The spend ceiling the run was held to, in US dollars; ``None`` when none bound it.
    :ivar max_cost_usd_origin: Where that ceiling came from, as the run records it: ``chosen`` (the launch named
        it), ``inherited`` (the host's default), ``uncapped`` (ceiling enforcement was off, so nothing bounded
        the run), or ``None`` for a run whose writer recorded none.
    :ivar cap_checked_on_estimates: ``True`` when that ceiling was checked against estimates (the run records it:
        ``EvalRun.cap_checked_on_estimates``), ``None`` otherwise; left out of the JSON when unset.
    :ivar judge_config_ids: For a run of a judge campaign, the judge config that asked each criterion, as the run
        records it (its ``config_ids`` overlay): a criterion it does not name was asked with the engine's built-in
        prompt. ``None``, and left out of the JSON, for every other run.
    :ivar judge_shares_candidate_model: Each model that both judged the run's answers and produced them — the
        judge's model (as requested, or as a score says it was served) matching the run's candidate model or
        a model the candidate's usage rows name — sorted; empty when they share none, or for an unjudged run.
        A model tends to rate its own output higher, so a judged score from one of these may favour the
        candidate. Compared on the ids as recorded, so an alias one side spells differently is not caught.
    :ivar unconfirmed_models: Each role — the candidate, then the judge — some of whose calls' responses named no
        model (:class:`~threetears.evals.analysis.reporting.UnconfirmedModelIdentity`): the record holds only
        the id asked for there, so which model ran is unconfirmed. Empty when every response named its model,
        and for a run that called nothing.
    :ivar request_settings: The judge's then the simulated user's request settings, as the run asked them and as
        each call reported being sent (:class:`~threetears.evals.analysis.reporting.RequestSettingsReading`,
        whose ``state`` and ``sent_display()`` are the run's derived "sent" value); each only where the role
        made a call. Never the candidate's.
    :ivar case_results: Every result, read for a person (:class:`CaseResult`), in case order then repeat; ``None``
        when the run was summarised without its cases, as the CLI and ``run_get`` summarise one.
        :meth:`results` and :meth:`misses` read it.
    :ivar stopped_because: Why a designed stop ended the run short, as the run records it: the reason an
        operator gave for a cancel, the line written from the run's stop records when a per-run ceiling (its cost
        cap or its metered-call ceiling) stopped it (:func:`budget_stop_line`), or the reason its wall-clock
        budget gave.
        ``None`` for a run nothing stopped, for a cancel given no reason, and for an ``exhausted`` run, whose
        account or model stopped it as its :attr:`errors` say: a cost cap record such a run carries counts the cells
        the cap refused judging beside that stop (the results line counts them), and is never read as its stop. A
        stop is never one of :attr:`errors`, which are faults.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    scope_id: str
    template_id: str | None
    candidate_model: str
    arm: str | None = None
    status: str
    k_runs: int
    n_cases: int
    n_results: int
    n_scored: int
    n_not_judged: int = 0
    n_candidate_failed: int
    n_excluded: int
    measures: list[RunMeasureSummary]
    confusion: list[ConfusionCount]
    labels: list[LabelStatistics]
    judged: list[DimensionSummary] = []
    unit_dimensions: list[UnitDimensionSummary] = Field(default=[], exclude_if=lambda held: not held)
    strata: list[StratumSummary] = []
    spend: list[RoleSpend] = []
    total_cost_usd: float | None = None
    second_judge_calls: int = 0
    second_judge_cost_usd: float | None = None
    goal_checks: list[GoalCheckSummary] = []
    intent: str | None = None
    intent_source: str | None = None
    errors: list[str]
    stopped_because: str | None = None
    arm_schedule: ArmSchedule | None = None
    max_cost_usd: float | None = None
    max_cost_usd_origin: CostCapOrigin | None = None
    cap_checked_on_estimates: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    judge_config_ids: dict[str, str] | None = Field(default=None, exclude_if=lambda value: value is None)
    judge_shares_candidate_model: list[str] = []
    unconfirmed_models: list[UnconfirmedModelIdentity] = []
    request_settings: list[RequestSettingsReading] = []
    case_results: list[CaseResult] | None = None

    def results(self) -> list[CaseResult]:
        """Every result: each case's answer on each repeat, its grades, and why it failed or was excluded.

        :return: One :class:`CaseResult` per result, in case order then repeat.
        :raises ValueError: The summary carries no results — it was summarised without its cases (the CLI's and
            ``run_get``'s summaries are); read the stored results with
            :func:`~threetears.evals.run.list_results` instead.
        """
        if self.case_results is None:
            raise ValueError(
                f"this summary of run {self.run_id} carries no per-case results: it was summarised without its "
                "cases, as the CLI and run_get summarise a run; read them with threetears.evals.run.list_results"
            )
        # Each result names its stratum as the summary's stratum lines do (:func:`stratum_names`): two ids that would
        # print alike each print as their id there, so a result's line never reads one stratum where there are two.
        printed = stratum_names(stratum.stratum for stratum in self.strata if stratum.stratum is not None)
        return [
            result.model_copy(update={"_stratum_printed": printed.get(result.stratum)})
            if result.stratum is not None
            else result.model_copy()
            for result in self.case_results
        ]

    def misses(self) -> list[CaseResult]:
        """The results the candidate missed, each saying why (:attr:`CaseResult.missed_because`).

        A miss is a trial its pass rule failed, as the report's page reads it (:attr:`CaseResult.missed_because`):
        the candidate's own failure, a check it failed (a goal check, a label that is not the expected one, a check
        the host declares) or a judged dimension under the bar. An excluded result is not a miss — it says nothing
        about the candidate — so read :meth:`results` for those; the summary's :attr:`n_excluded` counts them.

        :return: The missed results, in case order then repeat.
        :raises ValueError: The summary carries no results (:meth:`results`).
        """
        return [result for result in self.results() if result.missed]

    def role_spend(self, role: UsageRole) -> RoleSpend | None:
        """What one role spent over the run, or ``None`` when its results name no row of it.

        :param role: The role.
        :return: Its :class:`RoleSpend`, or ``None``.
        """
        return next((spend for spend in self.spend if spend.role == role), None)

    @model_validator(mode="before")
    @classmethod
    def _discard_served_words(cls, data: Any) -> Any:
        """Drop the served words a summary's JSON carries: they are re-derived from the fields beside them."""
        return without_computed_field_echo(cls, data)

    @property
    def _judged_in_play(self) -> bool:
        """Whether a judge is in play — the rig a first run can meet, and whose spend a cap bounds.

        With neither a judge nor a cap in play, the rig's exclusions and the cap say nothing a newcomer can act on,
        so they print only when they do.
        """
        judge = self.role_spend("judge")
        return bool(self.judged or self.unit_dimensions) or (
            judge is not None and (judge.calls > 0 or judge.uncounted_rows > 0)
        )

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="The run's first line: its id, how it ended, the candidate (or arm), its cases and repeats."
    )
    @property
    def headline(self) -> str:
        """The run's line, as :meth:`render` opens with it."""
        who = self.candidate_model if self.arm is None else f"arm {self.arm} (model {self.candidate_model})"
        return f"run {self.run_id} {self.status}: {who} over {self.n_cases} case(s) x k={self.k_runs}"

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "How the results came out: scored, then not judged (the cost cap set their judging aside; the stop line "
            "gives why), "
            "failed by the candidate and excluded as a fault of the rig where there are some (excluded always once a "
            "judge is in play)."
        )
    )
    @property
    def results_text(self) -> str:
        """The results line, without indentation."""
        counts = [f"{self.n_scored} scored"]
        if self.n_not_judged:
            counts.append(f"{self.n_not_judged} not judged, as {_set_aside_by_the_cap('their')}")
        if self.n_candidate_failed:
            counts.append(f"{self.n_candidate_failed} failed by the candidate")
        if self.n_excluded or self._judged_in_play:
            counts.append(f"{self.n_excluded} excluded")
        return f"{self.n_results} result(s): {', '.join(counts)}"

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "Why a designed stop ended the run short (`stopped: <reason>`, or the sentence a per-run ceiling's stop "
            "record is written as, which already opens `stopped by`); null when nothing stopped it."
        )
    )
    @property
    def stopped_text(self) -> str | None:
        """The stop line, without indentation, or None."""
        if self.stopped_because is None:
            return None
        if self.stopped_because.startswith("stopped by "):
            return self.stopped_because
        return f"stopped: {self.stopped_because}"

    @property
    def ending(self) -> RunEnding:
        """How the run stood when it was summarised, as the one decision on whether a reading opens with a verdict
        reads it (:func:`~threetears.evals.analysis.run_ending.stopped_short`): its status, and why it ended in the
        run's own words. A designed stop's reason is :attr:`stopped_because`; a ``failed`` or ``exhausted`` run's is
        the error it recorded last (the run's own come after its results' in :attr:`errors`), as its holding's ending
        reason reads it. A replay miss is one: the line names the call the recording does not hold.

        :return: The ending; its reason None for a finished run, and for one whose record gives none.
        """
        reason = self.stopped_because
        if self.status in ("failed", "exhausted") and self.errors:
            reason = self.errors[-1]
        return RunEnding(run_id=self.run_id, status=self.status, reason=None if self.status == "completed" else reason)

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "The spend ceiling the run was held to, or that nothing bounded it; null when the summary prints no cap "
            "line — no cap recorded, or none of a cap, a judge or any role's spend in play."
        )
    )
    @property
    def spend_cap_text(self) -> str | None:
        """The spend-cap line, without indentation, or None."""
        if self.max_cost_usd is None and not self._judged_in_play and not _reported_spend(self.spend):
            return None
        return _spend_cap_line(PageForms.off_page(), self)

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="Each measure, in `measures` order: its state and the line printed for it."
    )
    @property
    def measure_lines(self) -> list[MeasureLine]:
        """Each measure's state and line."""
        return [self._measure_line(measure) for measure in self.measures]

    def compared_measure_lines(self, guardrail_said: Mapping[str, str]) -> list[MeasureLine]:
        """Each measure's line as a comparison prints this run: a guardrail's says what the comparison decided on it,
        never that it is decided only in one.

        :param guardrail_said: What the comparison came to on each guardrail for this run's arm, by measure name; a
            guardrail it names nothing for is printed with its level alone.
        :return: Each measure's state and line, in ``measures`` order.
        """
        return [self._measure_line(measure, guardrail_said.get(measure.name)) for measure in self.measures]

    def _measure_line(self, measure: RunMeasureSummary, guardrail_said: str | None = _GUARDRAIL_ALONE) -> MeasureLine:
        """One measure's state, and its line, a guardrail's with ``guardrail_said`` beside its level."""
        left_out = _left_out(measure)
        state: MeasureState
        if measure.n == 0 and measure.n_no_turn:
            state, said = "no_successful_results", f"{NO_SUCCESSFUL_RESULTS}{left_out}"
        elif measure.n == 0 and measure.n_faulted:
            state, said = "all_excluded", f"every result carrying it was excluded{left_out}"
        elif measure.n == 0:
            state, said = "not_carried", "no result carries it"
        elif measure.name == CONFUSION_CELL_MEASURE and self.confusion:
            state, said = "in_confusion_matrix", f"n={measure.n}, counted in the confusion matrix below"
        elif measure.mean is None:
            state, said = "not_a_number", f"n={measure.n}, not a number"
        else:
            state = "measured"
            # One ruler for the line's three figures, chosen over all of them: a mean in s beside a max in ms is two
            # rulers read as one.
            figures = [value for value in (measure.mean, measure.minimum, measure.maximum) if value is not None]
            factor, unit = display_scale(figures, measure.unit)
            forms = PageForms.off_page()

            def stated(value: float | None) -> str:
                if value is None:
                    return forms.lone(None, measure=measure.name).text
                return forms.in_unit(value * factor, unit, role="level", measure=measure.name).text

            said = (
                f"mean {stated(measure.mean)} (n={measure.n}, "
                f"min {stated(measure.minimum)}, max {stated(measure.maximum)}{left_out})"
                + (f"; {guardrail_said}" if measure.guardrail and guardrail_said else "")
            )
        return MeasureLine(name=measure.name, state=state, text=f"{measure.name}: {said}")

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="The confusion matrix, a line per cell (`expected → predicted: count`); empty with `confusion`."
    )
    @property
    def confusion_lines(self) -> list[str]:
        """Each confusion cell's line."""
        return [f"{_shown(cell.expected)} → {_shown(cell.predicted)}: {cell.count}" for cell in self.confusion]

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="Each label's precision and recall with their counts and intervals, and its F1; empty with `labels`."
    )
    @property
    def label_lines(self) -> list[str]:
        """Each label's line."""
        forms = PageForms.off_page()
        return [_label_line(forms, statistics) for statistics in self.labels]

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "Each stratum's line (its cases and results, and whether it holds too few cases to read alone), each "
            "followed by its measures' lines, indented; empty with `strata`."
        )
    )
    @property
    def stratum_lines(self) -> list[str]:
        """Each stratum's line, then its measures' lines indented beneath it."""
        lines: list[str] = []
        # Each stratum by the name every surface prints for it (``edge case``); :attr:`strata` keeps its id.
        printed = stratum_names(stratum.stratum for stratum in self.strata if stratum.stratum is not None)
        for stratum in self.strata:
            named = NO_STRATUM if stratum.stratum is None else _shown(printed[stratum.stratum])
            said = f"{named}: {stratum.n_cases} case(s), "
            said += f"{stratum.n_results} result(s)"
            if stratum.too_few:
                said += f" — {TOO_FEW_CASES} (fewer than {STRATUM_MIN_CASES})"
            lines.append(said)
            # one line: a measure's line is its declared name and its figures (_measure_line)
            lines += [f"  {self._measure_line(measure).text}" for measure in stratum.measures]
        return lines

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="The intent the judge read, with where it came from; null when the summary carries no intent."
    )
    @property
    def intent_text(self) -> str | None:
        """The intent line, without indentation, or None."""
        if self.intent is None:
            return None
        source = "" if self.intent_source is None else f" ({self.intent_source})"
        return f"intent{source}: {' '.join(self.intent.split())}"

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="For a run of a judge campaign, what asked each criterion: the judge config the run records for it, "
        "or the engine's built-in prompt; null for every other run."
    )
    @property
    def judge_prompts_text(self) -> str | None:
        """What asked each criterion of a judge campaign's run, or None."""
        if self.judge_config_ids is None:
            return None
        if not self.judge_config_ids:
            return "asked with the engine's built-in prompt on every criterion"
        configs = ", ".join(
            f"{dim} with judge config {self.judge_config_ids[dim]!r}" for dim in sorted(self.judge_config_ids)
        )
        return f"asked {configs}; any other criterion with the engine's built-in prompt"

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="Each judged dimension: its scale, mean and range, and how often the judge could not tell; then "
        "each unit dimension, saying it counts units: the share of a result's units that pass, the units read, and the "
        "results left out."
    )
    @property
    def dimension_lines(self) -> list[str]:
        """Each judged dimension's line, then each unit dimension's, which says it counts units."""
        forms = PageForms.off_page()
        return [
            *(_dimension_line(forms, dimension) for dimension in self.judged),
            *(_unit_dimension_line(forms, dimension) for dimension in self.unit_dimensions),
        ]

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="The warning that a judge graded answers its own model produced; null when none did."
    )
    @property
    def self_judging_warning(self) -> str | None:
        """The self-judging line, or None."""
        if not self.judge_shares_candidate_model:
            return None
        return self_judging_text(self.judge_shares_candidate_model, "the candidate")

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "That the record cannot say which model answered some of the candidate's calls or the judge's scores — "
            "their responses named none, so only the id asked for is recorded; null when every response named one."
        )
    )
    @property
    def model_identity_warning(self) -> str | None:
        """The unconfirmed-model line (:func:`~threetears.evals.analysis.reporting.model_identity_disclosure`), or None."""
        return model_identity_disclosure(self.unconfirmed_models)

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "That the judge's or the simulated user's calls were not shown to be sent as asked — sent other settings, "
            "sent more than one way, sent without enforcement, or not reported; null when every call was reported "
            "sent, enforced, as asked."
        )
    )
    @property
    def request_settings_warning(self) -> str | None:
        """The request-settings line (:func:`~threetears.evals.analysis.reporting.request_settings_disclosure`), or
        None."""
        return request_settings_disclosure(self.request_settings)

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "Each role's spend line, in `spend` order: what it cost, or why that is unknown, over how many calls — an "
            "external API's units per provider beside it. Empty for a run whose results reported no spend."
        )
    )
    @property
    def spend_lines(self) -> list[str]:
        """Each role's spend line (:meth:`RoleSpend.line`)."""
        return [spend.line() for spend in self.spend]

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description=(
            "The results' total cost — what the role lines add up to — or that it is unknown and why; null for a "
            "run whose results reported no spend."
        )
    )
    @property
    def total_spend_text(self) -> str | None:
        """The total-spend line, without indentation, or None."""
        if not _reported_spend(self.spend):
            # No role line states a call answered: nothing was spent, as with no line at all, so no total is stated.
            return None
        forms = PageForms.off_page()
        if self.total_cost_usd is not None:
            return f"total spend: {forms.money_total(self.total_cost_usd).text}, the results' cost"
        # Unknown in full: what the counted roles' priced calls cost, which their lines add up to, and how many of
        # their calls are unpriced — never a bare "unknown" that drops the dollars the lines state.
        counted = [spend for spend in self.spend if spend.counted]
        priced = [spend.cost_usd for spend in counted if spend.cost_usd is not None]
        unpriced = sum(spend.unpriced_calls for spend in counted)
        stated = f"{forms.money_total(math.fsum(priced)).text} over the priced calls" if priced else "no call priced"
        return f"total spend: unknown in full: {stated}, plus {unpriced} call(s) {UNPRICED}"

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="Each goal check's pass count and, unless proven, why it is not a measurement."
    )
    @property
    def goal_check_lines(self) -> list[str]:
        """Each goal check's line (:meth:`GoalCheckSummary.line`)."""
        return [goal.line() for goal in self.goal_checks]

    @computed_field(  # type: ignore[prop-decorator]  # pydantic's documented form; mypy cannot type a decorator above @property
        description="The whole summary as `render()` prints it for a terminal: every line above, indented."
    )
    @property
    def text(self) -> str:
        """:meth:`render`'s text."""
        return self.render()

    def render(self) -> str:
        """The summary as a few lines of text for a terminal: the served lines, in order, indented.

        A run that did not complete (failed, cancelled, cost-capped, still running) prints its readings under a line
        saying they cover only the results recorded before it stopped.

        The results line counts the failures and the rig's exclusions only when there are some, or a judge is in
        play; the spend-cap line prints only when a cap bounded the run, a judge ran, or any role reported
        spend — a first run of a free function is not handed the vocabulary of a rig it does not have.

        :return: The text, without a trailing newline.
        """
        lines = [self.headline, f"  {self.results_text}"]  # one line: the results line is counts
        # an operator's reason for a cancel is their own words, and can run over lines
        lines += [f"  {one_line(line)}" for line in (self.stopped_text, self.spend_cap_text) if line is not None]
        if self.judge_prompts_text is not None:
            lines.append(f"  {one_line(self.judge_prompts_text)}")
        # a run that did not finish read only the cells it finished: the lines below say so, once, in the one wording
        if (short := stopped_short([self.ending])) is not None:
            covers = short.covers(self.n_results)
            lines.append(f"  {covers[0].upper()}{covers[1:]}")
        # one line: a measure's line is its declared name and its figures (_measure_line)
        lines += [f"  {measure.text}" for measure in self.measure_lines if measure.state != "not_carried"]
        if self.confusion:
            lines.append("  confusion (expected → predicted):")
            # a predicted label is whatever the candidate answered: _shown quotes one holding a line break
            lines += [f"    {one_line(line)}" for line in self.confusion_lines]
            lines.append("  per label:")
            lines += [f"    {one_line(line)}" for line in self.label_lines]
        if self.strata:
            lines.append("  by stratum:")
            # one line: a stratum's line names it through _shown, and its measures' lines are indented under it
            lines += [f"    {line}" for line in self.stratum_lines]
        if self.intent_text is not None:
            lines.append(f"  {self.intent_text}")  # one line: intent_text rejoins the intent's words by single spaces
        lines += [f"  {one_line(line)}" for line in self.dimension_lines]
        if self.self_judging_warning is not None:
            lines.append(f"  {self.self_judging_warning}")
        if self.model_identity_warning is not None:
            lines.append(f"  {self.model_identity_warning}")
        if self.request_settings_warning is not None:
            lines.append(f"  {self.request_settings_warning}")
        lines += [f"  {one_line(line)}" for line in self.spend_lines]
        if self.total_spend_text is not None:
            lines.append(f"  {self.total_spend_text}")  # one line: the total is dollars and call counts
        # a goal check refused names the grammar's reason, which can run over lines
        lines += [f"  {one_line(line)}" for line in self.goal_check_lines]
        if (omitted := self.uncarried_text) is not None:
            lines.append(f"  {omitted}")
        lines += [f"  error: {one_line(error)}" for error in self.error_lines]
        return "\n".join(lines)

    @property
    def error_lines(self) -> list[str]:
        """:attr:`errors` as the printed summary lists them: a reason that results of several cases were excluded for
        alike (a grader that raises on every answer) is one line with its count, ``6 x the grader right raised
        KeyError: 'x'``, where its first stood; every other error is a line naming its case, printed once however many
        of the case's repeats met it. Without the summary's case results (:attr:`case_results`) nothing says which are
        alike, and each error is its own line."""
        # Each excluded result's errors by the words :attr:`errors` lists them in, so no line is taken apart to group it.
        alike = {
            f"case {result.case}: {error}": error
            for result in self.case_results or ()
            if result.outcome == "excluded"
            for error in result.errors
        }
        cases = Counter(alike.values())
        counted = Counter(alike[line] for line in self.errors if line in alike)
        lines: list[str] = []
        for line in self.errors:
            said = line
            if (reason := alike.get(line)) is not None:
                said = f"{counted[reason]} x {reason}" if cases[reason] > 1 else line
                if said in lines:
                    continue
            lines.append(said)
        return lines

    @property
    def uncarried_text(self) -> str | None:
        """One line counting the measures no result carries, which the printed summary leaves out; None for none."""
        names = [measure.name for measure in self.measure_lines if measure.state == "not_carried"]
        if not names:
            return None
        return f"not shown, carried by no result: {len(names)} measure{'' if len(names) == 1 else 's'} ({', '.join(names)})"


def _spend_cap_line(forms: PageForms, summary: EvalSummary) -> str | None:
    """The spend ceiling the run was held to, or that it had none; nothing for a run that recorded neither.

    A cap counts the spend results report, so a capped run none of whose results reported any says that its cap
    had nothing to count. A ceiling whose origin a newer build recorded and this one does not know is stated with
    that origin by name: the number is the one the run recorded (a new origin never means "nothing bound the run",
    which would be a major), and what the origin means is the newer build's to say.
    """
    origin = summary.max_cost_usd_origin
    if origin is not None and origin not in COST_CAP_ORIGINS:
        ceiling = (
            "none recorded"
            if summary.max_cost_usd is None
            else f"{forms.money_limit(summary.max_cost_usd).text} for this run"
        )
        return f"spend cap: {ceiling} (its origin, {origin!r}, is one this build does not know)"
    if origin == "uncapped":
        return f"spend cap: {UNCAPPED_SPEND}"
    if summary.max_cost_usd is None:
        return None
    line = f"spend cap: {forms.money_limit(summary.max_cost_usd).text} for this run"
    if summary.cap_checked_on_estimates:
        line += ", checked against estimated rates"
    if not _reported_spend(summary.spend):
        line += "; it counts only spend a result reports, and no result reported any"
    return line


def _left_out(measure: RunMeasureSummary) -> str:
    """What a measure's mean does not count: the results nothing graded, then what a cost or latency measure's left
    out, each kind named for what it is; or nothing."""
    ungraded = f", {measure.n_ungraded} not graded" if measure.n_ungraded else ""
    parts = [
        *([f"{measure.n_no_turn} refused or errored with no turn taken"] if measure.n_no_turn else []),
        *([f"{measure.n_faulted} excluded as a fault of the rig"] if measure.n_faulted else []),
    ]
    return ungraded + (f", left out: {' and '.join(parts)}" if parts else "")


def _shown(label: str) -> str:
    """A label as printed: as written, or quoted when whitespace at its ends would otherwise be invisible, or when
    it holds a line break, which would put the rest of it at the margin as the next line."""
    return repr(label) if label != label.strip() or len(label.splitlines()) > 1 else label


#: The kind a classifier label's precision, recall and F1 are held under in the ledger: each is a measure of how the
#: label was read, by its statistic's name.
_LABEL = "label"


def _proportion(
    forms: PageForms, name: str, rate: float | None, hits: int, n: int, cases: int, interval: tuple[float, float] | None
) -> str:
    """A rate with its count and interval; where cases repeat, the count says over how many cases it rests on."""
    if rate is None:
        return f"{name} none (n=0)"
    shown = f"{name} {forms.lone(rate, measure=name, kind=_LABEL).text} ({hits}/{n}"
    if cases < n:
        shown += f" over {cases} case{'' if cases == 1 else 's'}"
    if interval is not None:
        level = forms.share(INTERVAL_LEVEL).text
        low, high = (forms.lone(end, measure=name, kind=_LABEL).text for end in interval)
        shown += f", {level} CI {low}-{high}"
    return shown + ")"


def _dimension_line(forms: PageForms, dimension: DimensionSummary) -> str:
    """One judged dimension's line: its scale, its mean and range, and how often the judge could not tell."""
    scale = {"ordinal": ", scored 1-5", "pass_fail": ", scored pass/fail", None: ""}[dimension.scale]
    line = f"{judged_heading(dimension.name)}{scale}: "
    if dimension.mean is None or dimension.minimum is None or dimension.maximum is None:
        line += "no result carries a score"
    else:
        line += (
            f"mean {forms.lone(dimension.mean, measure=dimension.name, kind='judged').text} (n={dimension.n}, "
            f"min {forms.lone(dimension.minimum, measure=dimension.name, kind='judged').text}, "
            f"max {forms.lone(dimension.maximum, measure=dimension.name, kind='judged').text}"
            f"{f', {dimension.n_ungraded} not graded' if dimension.n_ungraded else ''})"
        )
    if dimension.cannot_tell:
        line += f", the judge could not tell on {dimension.cannot_tell}"
    return line


def _unit_dimension_line(forms: PageForms, dimension: UnitDimensionSummary) -> str:
    """One unit dimension's line: the mean share of a result's units that pass, the results and units it is read over,
    and the results it could not be read on, each reason counted apart."""
    line = f"{judged_heading(dimension.name)}, each unit of a result scored pass/fail: "
    if dimension.rate is None:
        line += "no result carries a rate"
    else:
        line += (
            f"mean share of its units passing {forms.lone(dimension.rate, measure=dimension.name, kind='judged').text} "
            f"({_plural(dimension.n, 'result')}, {_plural(dimension.n_units, 'unit')})"
        )
    if dimension.lost:
        line += f", {_plural(dimension.lost, 'result')} lost to a unit's failed judge call"
    if dimension.cannot_tell:
        line += f", the judge could tell on no unit of {_plural(dimension.cannot_tell, 'result')}"
    return line


def _label_line(forms: PageForms, statistics: LabelStatistics) -> str:
    """One label's line: its precision and recall with their counts and intervals, and its F1."""
    precision = _proportion(
        forms,
        "precision",
        statistics.precision,
        statistics.correct,
        statistics.predicted,
        statistics.predicted_cases,
        statistics.precision_interval,
    )
    recall = _proportion(
        forms,
        "recall",
        statistics.recall,
        statistics.correct,
        statistics.expected,
        statistics.expected_cases,
        statistics.recall_interval,
    )
    f1 = "f1 none" if statistics.f1 is None else f"f1 {forms.lone(statistics.f1, measure='f1', kind=_LABEL).text}"
    return f"{_shown(statistics.label)}: {precision}, {recall}, {f1}"


def summarize_run(
    host: EvalHost, run_id: str, scope_id: str, *, case_names: Mapping[str, str] | None = None
) -> EvalSummary:
    """Summarise one stored run and its results, reading its results a page at a time.

    The results are read a page at a time (:func:`~threetears.evals.kernel.run_pages.iter_run_results`,
    :data:`~threetears.evals.kernel.run_pages.RUN_RESULTS_PAGE` at a time, by id after one pass over the run's keys),
    and each is folded into the summary's
    tallies as it is read, so a summary of a large run never holds its results whole. Every count, minimum, maximum
    and sum is kept as it streams, each sum exactly (rounded once, at the end, as ``math.fsum`` rounds), so the
    summary is the same at any page size and in any order the store hands rows back. Three readings need every value
    at once and keep one small record per value instead of the result: the label statistics (each classification
    and its case, for an interval clustered by case), the second judges' agreement (each pair of scores, for kappa
    and its interval) and the errors the summary lists — O(n) scalars, never O(n) results.

    :param host: The host whose store holds the run, and whose measures are summarised.
    :param run_id: The run.
    :param scope_id: The scope it lives in.
    :param case_names: What each case is called in the summary's errors, by stored test case id; a case it does
        not name, and every case when it is ``None``, is called by its id.
    :return: The summary.
    :raises NotFoundError: No run with that id in the scope.
    """
    run = host.storage.load_eval_run(run_id, scope_id)
    if run is None:
        raise NotFoundError("run", run_id, remedy=FIND_RUN)
    return _summary(host, run, [run], scope_id, case_names or {})


def summarize_runs(
    host: EvalHost, run_ids: Sequence[str], scope_id: str, *, case_names: Mapping[str, str] | None = None
) -> EvalSummary:
    """Summarise one arm's runs as one: a launch made in batches of its cases, each batch a run of one design.

    The runs' results are folded into one summary, as :func:`summarize_run` folds one run's:

    ==============================  =====================================================================
    field                           read as
    ==============================  =====================================================================
    cases, results, spend, errors   every run's together, cases in the order the runs were given
    status                          ``completed`` when every run's is, else the first other status met
    spend ceiling                   the runs' ceilings summed; ``None`` when any run had none
    stop reasons                    the first run's that has one; budget stops, every run's but an
                                    ``exhausted`` one's, whose cap record counts cells beside its stop
    run id, schedule, settings      the first run's
    template, model, repeats,       must agree: batches of one arm are launched alike, so runs that differ
    judge, overlays                 in any of them are refused rather than read as one arm
    ==============================  =====================================================================

    One run reads exactly as :func:`summarize_run` reads it.

    :param host: The host whose store holds the runs, and whose measures are summarised.
    :param run_ids: The runs, at least one, in the order they were launched.
    :param scope_id: The scope they live in.
    :param case_names: What each case is called in the summary's errors, by stored test case id.
    :return: The summary.
    :raises NotFoundError: No run with one of those ids in the scope.
    :raises ValueError: No run is named, or the runs differ in their template, model, repeats, judge or overlays.
    """
    if not run_ids:
        raise ValueError("summarize_runs reads at least one run")
    runs: list[EvalRun] = []
    for run_id in run_ids:
        run = host.storage.load_eval_run(run_id, scope_id)
        if run is None:
            raise NotFoundError("run", run_id, remedy=FIND_RUN)
        runs.append(run)
    first = runs[0]
    if len(runs) == 1:
        return _summary(host, first, runs, scope_id, case_names or {})
    shared = ("template_id", "candidate_model", "k_runs", "judge_model", "overlays")
    if differ := [name for name in shared if any(getattr(run, name) != getattr(first, name) for run in runs[1:])]:
        raise ValueError(
            f"runs {', '.join(run.id for run in runs)} differ in {', '.join(differ)}, so they are not batches of one "
            "arm; summarise each with summarize_run"
        )
    caps = [run.max_cost_usd for run in runs]
    stops = _ceiling_stops(runs)
    merged = first.model_copy(
        update={
            "test_case_ids": [case_id for run in runs for case_id in run.test_case_ids],
            "status": next((run.status for run in runs if run.status != "completed"), "completed"),
            "error_details": [detail for run in runs for detail in run.error_details],
            "cancellation_reason": next((run.cancellation_reason for run in runs if run.cancellation_reason), None),
            "budget_stop_reason": next((run.budget_stop_reason for run in runs if run.budget_stop_reason), None),
            "budget_stops": stops or None,
            "max_cost_usd": None if None in caps else math.fsum(cap for cap in caps if cap is not None),
        }
    )
    return _summary(host, merged, runs, scope_id, case_names or {})


def _ceiling_stops(runs: Sequence[EvalRun]) -> list[BudgetStop]:
    """The records of the per-run ceilings that stopped ``runs``, each read by its own run's status.

    An ``exhausted`` run's account or model stopped it, which its errors name; a cost cap record it carries counts the
    cells the cap refused judging beside that stop (the results line counts them), and is never a stop line's.
    """
    return [stop for run in runs if run.status != "exhausted" for stop in run.budget_stops or ()]


def _summary(
    host: EvalHost, run: EvalRun, runs: Sequence[EvalRun], scope_id: str, case_names: Mapping[str, str]
) -> EvalSummary:
    """The summary of ``runs``' results, its header read off ``run``: the one run, or the runs merged."""
    tally = _RunTally(host, run, case_names)
    for each in runs:
        for result in iter_run_results(host.storage, each, page_results=RUN_RESULTS_PAGE):
            tally.add(result)
    errors = [*tally.errors, *run.error_details]
    template = None
    if run.judge_model is not None and run.template_id is not None:
        template = host.storage.load_template(run.template_id, scope_id)
    # A second judge's spend is the out-of-run ledger's, stamped with the run — never a result's usage row.
    second_rows = [
        row
        for row in host.storage.query_out_of_run_spend(scope_id, purpose="second_judge")
        if row.run_id in {each.id for each in runs}
    ]
    second_costs = [row.cost_usd for row in second_rows]
    outcomes = tally.outcomes
    # Read from each run's own status, never the merged one: an exhausted batch's cap record is no stop.
    stops = _ceiling_stops(runs)
    return EvalSummary(
        run_id=run.id,
        scope_id=scope_id,
        template_id=run.template_id,
        candidate_model=run.candidate_model,
        status=run.status,
        k_runs=run.k_runs,
        n_cases=len(run.test_case_ids),
        n_results=tally.n_results,
        n_scored=outcomes[ResultOutcome.OK] - tally.n_not_judged,
        n_not_judged=tally.n_not_judged,
        n_candidate_failed=outcomes[ResultOutcome.CANDIDATE_FAIL],
        n_excluded=outcomes[ResultOutcome.INFRA_EXCLUDE],
        measures=tally.measures.summaries(),
        confusion=confusion_matrix(tally.cells),
        labels=label_statistics(tally.classifications),
        judged=tally.judged.dimensions(),
        unit_dimensions=tally.units.dimensions(),
        strata=tally.strata.summaries(),
        spend=tally.spend.roles(),
        total_cost_usd=tally.spend.total(),
        second_judge_calls=len(second_rows),
        second_judge_cost_usd=(
            math.fsum(cost for cost in second_costs if cost is not None)
            if second_rows and None not in second_costs
            else None
        ),
        goal_checks=tally.goal_checks(run),
        # A template edited since the launch no longer holds what the judge read.
        intent=template.intent if template is not None and not template_edited_since(template, run) else None,
        errors=errors,
        stopped_because=run.cancellation_reason or (budget_stop_line(stops) if stops else run.budget_stop_reason),
        arm_schedule=run.arm_schedule,
        max_cost_usd=run.max_cost_usd,
        max_cost_usd_origin=run.max_cost_usd_origin,
        cap_checked_on_estimates=run.cap_checked_on_estimates,
        judge_config_ids=dict(run.overlays.get("config_ids") or {}) if run.candidate_kind == JUDGE_KIND else None,
        judge_shares_candidate_model=tally.self_judging.models(),
        unconfirmed_models=tally.identities.identities(),
        request_settings=tally.settings.readings(),
    )


class _ExactSum:
    """A sum of floats kept exactly as values stream in, read rounded once, as ``math.fsum`` rounds the same values.

    The partials are Shewchuk's (the algorithm ``math.fsum`` runs over a list), so the sum needs no list of the values
    and does not depend on their order. A value that is not finite is summed apart, as plain addition sums it.
    """

    __slots__ = ("_partials", "_special")

    def __init__(self) -> None:
        self._partials: list[float] = []
        self._special = 0.0

    def add(self, value: float) -> None:
        if not math.isfinite(value):
            self._special += value
            return
        partials = self._partials
        kept = 0
        for partial in partials:
            if abs(value) < abs(partial):
                value, partial = partial, value
            high = value + partial
            low = partial - (high - value)
            if low:
                partials[kept] = low
                kept += 1
            value = high
        partials[kept:] = [value]

    def value(self) -> float:
        return self._special if self._special != 0.0 else math.fsum(self._partials)


class _Values:
    """The count, exact sum, minimum and maximum of numbers read one at a time: a mean and its range, streamed."""

    __slots__ = ("count", "maximum", "minimum", "total")

    def __init__(self) -> None:
        self.count = 0
        self.total = _ExactSum()
        self.minimum: float | None = None
        self.maximum: float | None = None

    def add(self, value: float) -> None:
        self.count += 1
        self.total.add(value)
        if self.minimum is None or value < self.minimum:
            self.minimum = value
        if self.maximum is None or value > self.maximum:
            self.maximum = value

    def mean(self) -> float | None:
        return self.total.value() / self.count if self.count else None


class _MeasureTally:
    """One measure over results read one at a time, counted as :class:`RunMeasureSummary` reports it."""

    __slots__ = ("carrying", "descriptor", "faulted", "n", "name", "no_turn", "turns_only", "ungraded", "values")

    def __init__(self, name: str, descriptor: MetricDescriptor) -> None:
        self.name = name
        self.descriptor = descriptor
        # A cost or latency reading is a turn's: a call that took none carries a round trip and an empty spend,
        # and a faulted one measured the rig. `delivered_a_turn` is the one predicate every surface reads.
        self.turns_only = summary_population(descriptor, "all_observed") == "delivered"
        self.carrying = self.n = self.no_turn = self.faulted = self.ungraded = 0
        self.values = _Values()

    def add(self, result: EvalResult, outcome: ResultOutcome, delivered: bool) -> None:
        value = self._value(result)
        if value is None:
            # A turn's cost or latency is read, not graded: what it leaves out is its own to say.
            self.ungraded += outcome is ResultOutcome.INFRA_EXCLUDE and not self.turns_only
            return
        self.carrying += 1
        if self.turns_only and not delivered:
            if outcome is ResultOutcome.CANDIDATE_FAIL:
                self.no_turn += 1
            elif outcome is ResultOutcome.INFRA_EXCLUDE:
                self.faulted += 1
            return
        self.n += 1
        # A text observation is words, never a number; a boolean counts as 1 or 0, so its mean is its rate.
        if not isinstance(value, str):
            self.values.add(float(value))

    def _value(self, result: EvalResult) -> bool | float | str | None:
        """The result's value of the measure, or None where it carries none: a host measure on its host measures, a
        reading the host derives from a claim criterion (``derived_from``) on that criterion's tally, where the claim
        reader answered it (a lost criterion, or a cell its reader could not read, carries none)."""
        criterion = self.descriptor.derived_from
        if criterion is None:
            return result.host_measures.get(self.name)
        tally = result.claim_tallies.get(criterion)
        return None if tally is None else tally.derived.get(self.name)

    def summary(self) -> RunMeasureSummary:
        return RunMeasureSummary(
            name=self.name,
            n=self.n,
            mean=self.values.mean(),
            minimum=self.values.minimum,
            maximum=self.values.maximum,
            n_no_turn=self.no_turn,
            n_faulted=self.faulted,
            n_ungraded=self.ungraded,
            guardrail=self.descriptor.guardrail,
            unit=self.descriptor.unit or "",
        )


class _MeasureTallies:
    """Each measure the host declares over the results carrying it, then ``match`` and ``confusion_cell`` where
    carried, over results read one at a time."""

    def __init__(self, host: EvalHost, *, leave_out: frozenset[str] = frozenset()) -> None:
        measures = host.profile.measures
        declared = tuple(measures.names)
        self._declared = frozenset(declared)
        self._leave_out = leave_out
        classified = tuple(name for name in (MATCH_MEASURE, CONFUSION_CELL_MEASURE) if name not in self._declared)
        self._tallies = [_MeasureTally(name, describe_measure(name, measures)) for name in (*declared, *classified)]

    def add(self, result: EvalResult, outcome: ResultOutcome, delivered: bool) -> None:
        for tally in self._tallies:
            tally.add(result, outcome, delivered)

    def summaries(self) -> list[RunMeasureSummary]:
        return [
            tally.summary()
            for tally in self._tallies
            if (tally.name in self._declared or tally.carrying) and tally.name not in self._leave_out
        ]


class _StrataTally:
    """The run read again per stratum of its cases — or nothing, when none of its cases declares one.

    The strata partition the run: the cases declaring none are their own stratum, last, so they add up to it.
    """

    def __init__(self, host: EvalHost, run: EvalRun) -> None:
        declared = {
            case.id: case.stratum for case in host.storage.load_case_strata(list(run.test_case_ids), run.scope_id)
        }
        self._strata: dict[str | None, tuple[set[str], list[int], _MeasureTallies]] = {}
        self._of_case: dict[str, str | None] = {}
        if not any(stratum is not None for stratum in declared.values()):
            return
        cases: dict[str | None, list[str]] = {}
        for case_id in run.test_case_ids:
            cases.setdefault(declared.get(case_id), []).append(case_id)
        for stratum in sorted(cases, key=lambda name: (name is None, name or "")):
            members = set(cases[stratum])
            self._strata[stratum] = (members, [0], _MeasureTallies(host, leave_out=frozenset({CONFUSION_CELL_MEASURE})))
            self._of_case.update((case_id, stratum) for case_id in members)

    def add(self, result: EvalResult, outcome: ResultOutcome, delivered: bool) -> None:
        if not self._strata or result.test_case_id not in self._of_case:
            return
        _, counted, measures = self._strata[self._of_case[result.test_case_id]]
        counted[0] += 1
        measures.add(result, outcome, delivered)

    def summaries(self) -> list[StratumSummary]:
        return [
            StratumSummary(stratum=stratum, n_cases=len(members), n_results=counted[0], measures=measures.summaries())
            for stratum, (members, counted, measures) in self._strata.items()
        ]


class _JudgedTally:
    """Each rubric dimension the results carry a judge's score or a judge's "cannot tell" on, in the order first met,
    with the second judges' agreement on it."""

    def __init__(self) -> None:
        # One entry per rubric dimension (a handful), so each map is frozen and rebuilt whole on a new dimension (or a
        # count moving); a dimension's running values are its own accumulator.
        self._scores: Mapping[str, _Values] = MappingProxyType({})
        self._scales: Mapping[str, RubricScale] = MappingProxyType({})
        self._cannot_tell: Mapping[str, int] = MappingProxyType({})
        # The results the test setup lost, and how many of them each dimension was answered on all the same.
        self._lost = 0
        self._lost_answered: Counter[str] = Counter()
        self._agreement = InterJudgeTally()

    def _values_of(self, dim: str) -> _Values:
        values = self._scores.get(dim)
        if values is None:
            values = _Values()
            self._scores = MappingProxyType({**self._scores, dim: values})
        return values

    def add(self, result: EvalResult, outcome: ResultOutcome) -> None:
        if outcome is ResultOutcome.INFRA_EXCLUDE:
            self._lost += 1
            self._lost_answered.update({*(score.dim for score in result.rubric_scores), *result.judge_cannot_tell})
        for score in result.rubric_scores:
            self._values_of(score.dim).add(float(score.score))
            if score.dim not in self._scales:
                self._scales = MappingProxyType({**self._scales, score.dim: score.scale})
        for dim in result.judge_cannot_tell:
            self._values_of(dim)
            self._cannot_tell = MappingProxyType({**self._cannot_tell, dim: self._cannot_tell.get(dim, 0) + 1})
        self._agreement.add(result)

    def dimensions(self) -> list[DimensionSummary]:
        agreement = self._agreement.agreement()
        return [
            DimensionSummary(
                name=name,
                scale=self._scales.get(name),
                n=values.count,
                mean=values.mean(),
                minimum=values.minimum,
                maximum=values.maximum,
                cannot_tell=self._cannot_tell.get(name, 0),
                n_ungraded=self._lost - self._lost_answered[name],
                second_judges=[row for row in agreement.dimensions if row.rubric_dim == name],
            )
            for name, values in self._scores.items()
        ]


class _UnitDimTally:
    """Each unit dimension the results' judge asked, in the order first met, read through the rows the report reads
    (:func:`~threetears.evals.kernel.unit_rubric.projected_unit_dim_readings`), never a second computation of the rate."""

    def __init__(self) -> None:
        # A handful of dimensions, so a frozen map rebuilt whole on a new one.
        self._held: Mapping[str, tuple[_Values, Counter[str]]] = MappingProxyType({})

    def add(self, result: EvalResult, outcome: ResultOutcome) -> None:
        for dim, scores in result.unit_scores.items():
            if dim not in self._held:
                self._held = MappingProxyType({**self._held, dim: (_Values(), Counter())})
            if outcome is ResultOutcome.INFRA_EXCLUDE:
                # The rows are null for a fault of the rig: its scores are no reading of the candidate.
                continue
            rates, counted = self._held[dim]
            for reading, value, missing in projected_unit_dim_readings(dim, scores):
                if missing is not None:
                    counted[missing] += 1
                elif value is not None and reading == dim:
                    rates.add(value)
                elif value is not None:
                    counted[reading] += int(value)

    def dimensions(self) -> list[UnitDimensionSummary]:
        return [
            UnitDimensionSummary(
                name=dim,
                n=rates.count,
                n_units=counted[unit_dim_reading_names(dim)[1]],
                rate=rates.mean(),
                lost=counted[UNIT_LOST_OUTCOME],
                cannot_tell=counted[JUDGE_CANNOT_TELL_OUTCOME],
            )
            for dim, (rates, counted) in self._held.items()
        ]


class _RoleTally:
    """One role's usage rows, summed as :class:`RoleSpend` reports them."""

    __slots__ = ("answered", "calls", "counted", "n_priced", "priced", "uncounted_rows", "unpriced_calls", "units")

    def __init__(self) -> None:
        self.calls = self.n_priced = self.unpriced_calls = self.uncounted_rows = 0
        self.priced = _ExactSum()
        self.counted = True
        # Whether some row of the role answered a call: the rows' own fact, never read back off the sums, which a row
        # that answered (an external row metering units over no counted call) can leave at zero.
        self.answered = False
        self.units: dict[tuple[str | None, str], int] = {}


class _SpendTally:
    """What each role the results' usage rows name spent, and the results' cost summed, over results read one at a
    time.

    A role's dollars are its priced rows' costs summed, and its unpriced calls are counted beside them, so a role
    partly priced states what was priced rather than reading wholly unknown: the run's total
    (:func:`~threetears.evals.kernel.usage_capture.blended_cost`, per result) sums exactly the counted roles' priced
    rows, and the role lines add up to it. Whether a role is counted is the results' own composition
    (``cost_roles``): the ``external`` role is in it only where the run declared external rates. Its units are summed
    per provider and unit, never across two. A role this build does not know is summed exactly as a known one is, on a
    line of its own: dropping it would leave the role lines short of the run's total, which counts it wherever the
    build that recorded it did.
    """

    def __init__(self) -> None:
        # One entry per usage role (a handful), so a frozen map rebuilt whole on a new role; a role's sums are its own
        # accumulator.
        self._roles: Mapping[str, _RoleTally] = MappingProxyType({})
        self._any_priced_row = False
        self._unknown_cost = False
        self._cost = _ExactSum()

    def add(self, result: EvalResult) -> None:
        for row in result.usage:
            # Every row names its role, so the pass below reads the roles this one tallied: a role whose rows hold only
            # unanswered calls has a line stating no answered call (#1238), never a lookup of a role never tallied.
            role = self._roles.get(row.role)
            if role is None:
                role = _RoleTally()
                self._roles = MappingProxyType({**self._roles, row.role: role})
            if row.answers_nothing:
                # Only unanswered calls: no spend and no answered call to count (RoleUsage.answers_nothing).
                continue
            role.answered = True
            role.calls += row.call_count or 0
            if row.call_count is None:
                role.uncounted_rows += 1
            if row.cost_usd is None:
                role.unpriced_calls += row.call_count or 0
            else:
                self._any_priced_row = True
                role.n_priced += 1
                role.priced.add(row.cost_usd)
            if row.provider_unit is not None and row.provider_units is not None:
                key = (row.provider, row.provider_unit)
                role.units[key] = role.units.get(key, 0) + row.provider_units
        for name in {row.role for row in result.usage}:
            self._roles[name].counted &= name in result.cost_roles
        if result.cost_usd is None:
            self._unknown_cost = True
        else:
            self._cost.add(result.cost_usd)

    def roles(self) -> list[RoleSpend]:
        """The roles this build knows in :data:`~threetears.evals.schema.USAGE_ROLES`' order, then each role a newer
        build recorded, by name."""
        order = [*USAGE_ROLES, *sorted(set(self._roles) - set(USAGE_ROLES))]
        return [
            RoleSpend(
                role=name,
                calls=role.calls,
                cost_usd=role.priced.value() if role.n_priced else None,
                unpriced_calls=role.unpriced_calls,
                uncounted_rows=role.uncounted_rows,
                counted=role.counted,
                answers_nothing=not role.answered,
                units=[
                    ProviderUnits(provider=provider, unit=unit, units=units)
                    for (provider, unit), units in sorted(
                        role.units.items(), key=lambda item: (item[0][0] or "", item[0][1])
                    )
                ],
            )
            for name in order
            if (role := self._roles.get(name)) is not None
        ]

    def total(self) -> float | None:
        """The results' cost summed, or ``None`` when any result's is unknown or no result's rows observed spend."""
        if not self._any_priced_row or self._unknown_cost:
            return None
        return self._cost.value()


class _RunTally:
    """Everything :func:`summarize_run` reads off a run's results, folded in one result at a time."""

    def __init__(self, host: EvalHost, run: EvalRun, names: Mapping[str, str]) -> None:
        self._names = names
        self.n_results = 0
        # The results the cost cap set aside unjudged, which the results line counts apart from those scored.
        self.n_not_judged = 0
        self.outcomes: Counter[ResultOutcome] = Counter()
        self.errors: list[str] = []
        self.measures = _MeasureTallies(host)
        self.strata = _StrataTally(host, run)
        self.cells: Counter[str] = Counter()
        # Each observation beside its case, so a label's interval counts a case classified k times as one draw.
        self.classifications: list[tuple[str, str]] = []
        self.judged = _JudgedTally()
        self.units = _UnitDimTally()
        self.spend = _SpendTally()
        # Each goal check's (passed, n): a handful of checks, so a frozen map rebuilt whole per counted verdict.
        self._verdicts: Mapping[str, tuple[int, int]] = MappingProxyType({})
        self.self_judging = SelfJudgingTally(run)
        self.identities = ModelIdentityTally([run])
        self.settings = RequestSettingsTally([run])

    def add(self, result: EvalResult) -> None:
        outcome = classify_result(result)
        delivered = delivered_a_turn(result)
        self.n_results += 1
        self.outcomes[outcome] += 1
        if outcome is ResultOutcome.OK and result.judging_set_aside:
            self.n_not_judged += 1
            self.errors.append(f"case {self._names.get(result.test_case_id, result.test_case_id)}: {NOT_JUDGED_LINE}")
        if outcome is not ResultOutcome.OK:
            case = self._names.get(result.test_case_id, result.test_case_id)
            for error in (result.runner_error, None if result.judge_error is None else f"judge: {result.judge_error}"):
                if error:
                    self.errors.append(f"case {case}: {error}")
        self.measures.add(result, outcome, delivered)
        self.strata.add(result, outcome, delivered)
        if isinstance(cell := result.host_measures.get(CONFUSION_CELL_MEASURE), str):
            self.cells[cell] += 1
            self.classifications.append((cell, result.test_case_id))
        self.judged.add(result, outcome)
        self.units.add(result, outcome)
        self.spend.add(result)
        for check, passed in counted_goal_verdicts(result) or []:
            was_passed, was_n = self._verdicts.get(check.expression, (0, 0))
            self._verdicts = MappingProxyType(
                {**self._verdicts, check.expression: (was_passed + (1 if passed else 0), was_n + 1)}
            )
        self.self_judging.add(result)
        self.identities.add(result)
        self.settings.add(result)

    def goal_checks(self, run: EvalRun) -> list[GoalCheckSummary]:
        """Each goal-state check the results carry, counted as every per-check rate counts it, in the order first met.

        Each carries the proof its run froze at launch, as read under the current proof rules
        (:func:`~threetears.evals.schema.models.goal_check_proofs_as_read`); a check the run recorded none for is
        unproven. Each check the grammar refused at launch follows, graded on no result and counted as excluded.
        """
        proofs = goal_check_proofs_as_read(run)
        stale = set(stale_goal_check_proofs(run))
        graded = [
            GoalCheckSummary(
                check=check,
                passed=passed,
                n=n,
                proof=None if proofs is None else proofs.get(check, "unproven"),
                stale_proof=check in stale,
            )
            for check, (passed, n) in self._verdicts.items()
        ]
        refused = [
            GoalCheckSummary(check=check, passed=0, n=0, proof="refuted", refused=reason, excluded=self.n_results)
            for check, reason in (run.refused_goal_checks or {}).items()
            if check not in self._verdicts
        ]
        return graded + refused


__all__ = [
    "UNPRICED",
    "CaseOutcome",
    "CaseResult",
    "DimensionSummary",
    "EvalSummary",
    "GoalCheckSummary",
    "JudgeGrade",
    "MeasureLine",
    "MeasureState",
    "ProviderUnits",
    "RoleSpend",
    "RunMeasureSummary",
    "UnitDimensionSummary",
    "dollars_text",
    "self_judging_text",
    "summarize_run",
    "summarize_runs",
]
