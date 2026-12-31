"""Each trial and how it ended, and each arm's census of them — the countable half of a report.

A **trial** is one case run once on one arm: one stored result. It ends in exactly one of three states, decided here
once for every reader:

- **lost** — it says nothing about the candidate: the harness faulted it, the judge could not tell on a dimension it
  needs, the judge's reply was cut off at its output cap, or a check its aspect declares its pass is made of was not
  read on it (:data:`~threetears.evals.kernel.result_condition.ExclusionCause` names which);
- **failed** — the candidate failed: its own model or budget failed it
  (:func:`~threetears.evals.kernel.result_condition.candidate_failure_cause`), a check it was graded on failed (a goal
  check, or a pass/fail scorer on the wrong side), or a judged dimension scored under the bar;
- **passed** — none of that. A trial that carried no pass criterion at all (no check, no scorer, no judge) passes
  because nothing could fail it, and the census counts those apart (:attr:`ArmScoreboard.no_criterion`).

An aspect may declare the checks its pass is made of (``AspectDesign.pass_checks``): a trial then fails, or is lost for
want of a grade, on those alone, each other check it failed is named beside it, and the arm's count with every check
held stands beside its pass count (:class:`EveryCheckCount`).

A judge that could not tell on one dimension does not lose a trial that a failed check or a sub-bar dimension has
already decided: that trial is the fail it is, as pass^k reads it. That is the census's one departure from the
bundle's ``exclusions`` (counted per arm and rig by the assembler), which count every
trial ``trial_exclusion`` leaves out of the measures needing every dimension, that one included; every other cause
(``infra``, ``truncated``) loses the same trials in both, since both read the one classification.

The census (:class:`ArmScoreboard`) is a count, never a score: it says how many trials each arm ran, lost, could
use, passed and failed. The rows (:class:`TrialRow`) carry what a reader needs to see why — the failed checks, the
judge's scores and reasons, what the case asked and the tail of what the judge was handed — each capped by
:mod:`~threetears.evals.analysis.bundle.caps`, and the rows themselves capped with the lost and failed kept first. Where
the cap leaves rows out, every case's outcomes are carried beside them, so no per-case reading is made of the rows that
happen to be held (:func:`case_outcomes`, the one reader of a case's states).
Part of the bundle assembler (:mod:`threetears.evals.analysis.bundle.assemble`).
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol

from threetears.evals.analysis.asked import cut_asked
from threetears.evals.analysis.cells import unread_arms
from threetears.evals.analysis.bundle.caps import (
    MAX_ERROR_CHARS,
    MAX_EXCERPT_CHARS,
    MAX_INPUT_CHARS,
    MAX_LABEL_INPUT_CHARS,
    MAX_REASON_CHARS,
    MAX_TRIALS,
    capped,
    capped_text,
    tail_text,
)
from threetears.evals.analysis.depth import depth_of
from threetears.evals.analysis.bundle.schema import (
    AnalysisContextBundle,
    ArmCostSources,
    ArmPricing,
    ArmScoreboard,
    UnreadPassCheck,
    CaseOutcomes,
    CostSourceSpend,
    EveryCheckCount,
    OutsideCheckCount,
    FailCause,
    JudgedMeasure,
    RoleUnanswered,
    TrialCheck,
    TrialJudgement,
    TrialRow,
    TrialState,
)
from threetears.evals.kernel.candidate_kind import QUICK_PATH_FILER, QUICK_PATH_KINDS
from threetears.evals.kernel.errors import ConflictError
from threetears.evals.kernel.metrics import (
    ACCURACY_MEASURE,
    MATCH_MEASURE,
    METRIC_DESCRIPTORS,
    RUBRIC_FAMILY,
    goal_check_measure,
    goal_check_of,
    reads_as_rate,
)
from threetears.evals.kernel.result_condition import (
    delivered_a_turn,
    runs_again,
)
from threetears.evals.kernel.scoring import (
    FailedCheck,
    PassStandard,
    TrialVerdict,
    failed_checks,
    outside_checks,
    trial_verdict,
)
from threetears.evals.kernel.usage_capture import (
    ProductionCostSource,
    SourceCost,
    count_substituted_deliveries,
    production_cost_by_source,
    production_replicating_cost,
    production_rows,
)
from threetears.evals.kernel.provider import sum_optional_tokens
from threetears.evals.schema.goal_grammar import speaks_the_goal_language
from threetears.evals.schema.models import USAGE_ROLES, rubric_dim_scale

if TYPE_CHECKING:  # runtime models — TYPE_CHECKING-only to keep the runtime import graph minimal.
    from threetears.evals.analysis.aspects import AspectDeclaration
    from threetears.evals.kernel.metrics import MetricDescriptor
    from threetears.evals.kernel.result_reading import ResultView, UsageView
    from threetears.evals.schema.models import EvalResult, EvalRun, JudgeEvidence, RubricScale, RubricScore


#: How much worse a lost or failed trial is than a passed one, for keeping trials under the cap: lost first.
_KEEP_WEIGHT: dict[TrialState, int] = {"lost": 2, "failed": 1, "passed": 0}

#: What a caller does when a kept trial's result is gone by the time it is read whole: the runs changed under the read.
_STALE_TRIALS_REMEDY = "a member run changed while the report was read; read it again"

#: A case id ending in a number, as a generated ``{template}-{index}`` id does.
_NUMBERED_ID = re.compile(r"(.*)-(\d+)")


def trial_order(
    places: Mapping[str, int | None], case_ids: Collection[str]
) -> Callable[[str, int, int], tuple[int, str, int, str, int, int]]:
    """The order the page's Trials table lists trials in and the console lists its misses: case by case, then arm,
    then repeat. Cases go by their stored place (:func:`case_places`), the number a page calls an unnamed case by.

    Where some case carries no place (a bundle assembled before places were carried, or a case no member run's list
    holds), every case goes by its id instead, so one list holds one order: an id ending in ``-<number>`` sorts by that
    number under its prefix, so a generated ``{template}-2`` precedes ``{template}-10``; any other as its text.

    :param places: Each case's place, by case id.
    :param case_ids: Every case the list holds.
    :return: The sort key of a trial: its stored test case id, its arm's place among the arms as the bundle lists
        them, and which repeat of the case it is.
    """
    placed = all(places.get(case) is not None for case in case_ids)

    def order(case_id: str, arm_position: int, repeat: int) -> tuple[int, str, int, str, int, int]:
        place = (places.get(case_id) or 0) if placed else 0
        numbered = _NUMBERED_ID.fullmatch(case_id)
        prefix, number = (case_id, -1) if numbered is None else (numbered.group(1), int(numbered.group(2)))
        return (place, prefix, number, case_id, arm_position, repeat)

    return order


def counts_every_trial(bundle: AnalysisContextBundle) -> bool:
    """Whether the bundle says how every trial of every case ended, so a per-case reading can be made: it holds every
    trial's row, or every case's outcomes beside the rows it holds. False only for a bundle past the trial cap that was
    assembled before those were carried: no page states a case's state from it."""
    return not bundle.trials_omitted or bool(bundle.case_outcomes)


def holds_every_failure(bundle: AnalysisContextBundle) -> bool:
    """Whether the bundle holds the row of every trial that failed, which alone says what failed it and shows its
    reply. The cap keeps every lost and failed trial before any that passed, so it is False only where they number more
    than :data:`~threetears.evals.analysis.bundle.caps.MAX_TRIALS`."""
    return not bundle.trials_omitted or sum(trial.state == "failed" for trial in bundle.trials) == sum(
        sum(board.failed.values()) for board in bundle.scoreboard
    )


def case_outcomes(bundle: AnalysisContextBundle) -> list[CaseOutcomes]:
    """How each case's trials ended on each arm, in the trials' order: over every trial that ran, whether the bundle
    holds its row or not, so every per-case state a page or a report's input gives is read here and never off the rows,
    which stop at :data:`~threetears.evals.analysis.bundle.caps.MAX_TRIALS`. Over the rows held alone where
    :func:`counts_every_trial` is False, which only names cases may read.

    :param bundle: The aspect's evidence.
    :return: The cases.
    """
    if bundle.case_outcomes:
        return bundle.case_outcomes
    position = {board.variant_key: index for index, board in enumerate(bundle.scoreboard)}
    cases: dict[str, CaseOutcomes] = {}
    # By repeat where a case ran twice on one arm at one repeat, as the rows are; stable, so ties keep the rows' order.
    for trial in sorted(bundle.trials, key=lambda trial: trial.repeat):
        held = cases.get(trial.case_id)
        if held is None:
            held = cases[trial.case_id] = CaseOutcomes(
                case_id=trial.case_id,
                label=trial.case_label,
                place=trial.case_place,
                stratum=trial.stratum,
                arms=[[] for _ in position],
            )
        if trial.arm in position:
            held.arms[position[trial.arm]].append((trial.state, trial.cause))
    return [cases[case] for case in dict.fromkeys(trial.case_id for trial in bundle.trials)]


def cases_ended(bundle: AnalysisContextBundle, state: TrialState, *, arm: str | None = None) -> list[str]:
    """The cases with a trial that ended in ``state``, by id, in the trials' order (:func:`case_outcomes`).

    :param bundle: The aspect's evidence.
    :param state: How the trial ended.
    :param arm: The arm that ran it, by variant key; any arm where None.
    :return: The cases, each once.
    """
    read = [index for index, board in enumerate(bundle.scoreboard) if arm is None or board.variant_key == arm]
    return [
        case.case_id
        for case in case_outcomes(bundle)
        if any(ended == state for index in read for ended, _ in case.arms[index])
    ]


#: The roles a trial's recorded errors are written under, in the order :attr:`TrialRow.error_words` lists them.
ERROR_ROLES: tuple[str, ...] = ("candidate", "test setup", "judge", "runner")

_ROLE_BREAK = re.compile("; (?=(?:" + "|".join(map(re.escape, ERROR_ROLES)) + "): )")


def first_recorded_error(error_words: str) -> tuple[str | None, str]:
    """The first error a trial's :attr:`~threetears.evals.analysis.bundle.schema.TrialRow.error_words` records: the
    role it was written under (one of :data:`ERROR_ROLES`, or None where it names none) and its own words, the errors
    after it (often the same words under another role) left out. Split only where a role opens, so an error that
    itself holds ``; `` is kept whole.

    :param error_words: The trial's recorded errors, each under its role, as a trial row joins them.
    :return: The first error's role and words.
    """
    first = _ROLE_BREAK.split(error_words, maxsplit=1)[0]
    for role in ERROR_ROLES:
        if first.startswith(f"{role}: "):
            return role, first.removeprefix(f"{role}: ")
    return None, first


#: The causes of a trial the candidate failed without answering: its model call failed, or its own code raised.
_UNANSWERED: frozenset[FailCause] = frozenset({"model_failed", "code_raised"})


def holds_a_check(bundle: AnalysisContextBundle) -> bool:
    """Whether anything the aspect grades can fail a trial, each reading by its declared kind
    (:func:`declared_kind`): a fact about what was declared, never about the values a reading took.

    The readings are those its design lists (``AspectDesign.measure_order``, its graders' measures) and those the
    catalog describes, with every judged dimension. A reading whose kind this evidence does not state is no check, and
    the aspect's verdict line says so: it is never guessed to be one. Never by the eval's kind: a measure no trial can
    fail on (a number) decides no pass, nor does a claim reading, which never enters a trial's pass. An aspect that
    declares the checks its pass is made of has one, read on a trial or not. Where this is
    False no surface states a pass rate: every trial the setup kept and the candidate answered reads as passed, so the
    rate would count nothing."""
    if declared_pass_checks(bundle.declared):
        return True
    readings = [*declared_readings(bundle), *bundle.measure_catalog]
    return any(declared_kind(bundle, name) == "check" for name in readings) or any(
        _counts(bundle, measure) for measure in bundle.judged_measures
    )


def reads_answered(bundle: AnalysisContextBundle) -> bool:
    """Whether the aspect's pass rate is read as the share of trials answered: nothing it grades can fail a trial
    (:func:`holds_a_check`), and some arm failed some trial anyway, by failing to answer (its runner raised, its model
    call failed, its turn was cut). There a trial passes exactly when its candidate answered it, so the rate compares
    the arms' answering and is named for that, never a pass rate. Where every arm answered every trial it would count
    nothing, and no surface reads it.

    :param bundle: The aspect's evidence.
    :return: Whether the aspect reads an answered share in place of a pass rate.
    """
    # An arm the cells keep apart has no one failure count, and no row reads it: only the arms read as arms decide.
    return not holds_a_check(bundle) and any(
        sum(board.failed.values()) for board in bundle.scoreboard if not unread_arms(bundle.cells, board.variant_key)
    )


def reads_a_rate(bundle: AnalysisContextBundle) -> bool:
    """Whether the aspect has a rate of trials to read at all: a pass rate where something it grades can fail a trial,
    or the share answered where an arm failed to answer one (:func:`reads_answered`)."""
    return holds_a_check(bundle) or reads_answered(bundle)


def listed_readings(order: Iterable[str], catalog: Mapping[str, MetricDescriptor]) -> list[str]:
    """The readings an aspect's design lists (``AspectDesign.measure_order``), in order, each by the one name its
    evidence has for it.

    A design lists a goal-state check by its text, as its template does, and a campaign stores it so. The evidence reads
    how often that check passed as a measure, whose name the registry mints
    (:func:`~threetears.evals.kernel.metrics.goal_check_measure`), and every comparison and verdict carries that name.
    Any other reading has one key in both. So a listed reading is matched with a comparison only once it has been
    through here: by its text, a check matches none, and the question asked of it is never decided.

    :param order: The readings, as the design lists them.
    :param catalog: What describes the evidence's measures, by name: the checks its results were graded on among them.
    :return: The readings, by the names comparisons carry.
    """
    checks = {goal_check_of(name) for name in catalog}
    return [goal_check_measure(name) if name in checks else name for name in order]


def declared_readings(bundle: AnalysisContextBundle) -> list[str]:
    """The readings the aspect's design lists, in order, by the names its evidence has for them
    (:func:`listed_readings`); none where it lists none."""
    design = bundle.declared.design if bundle.declared is not None else None
    return listed_readings(design.measure_order, bundle.measure_catalog) if design is not None else []


def declared_pass_checks(declared: AspectDeclaration | None) -> frozenset[str]:
    """The checks an aspect's design declares a pass is made of (``AspectDesign.pass_checks``); empty where it declares
    none, or no design, and a pass holds every check."""
    return frozenset(declared.design.pass_checks) if declared is not None else frozenset()


def _counts(bundle: AnalysisContextBundle, measure: JudgedMeasure) -> bool:
    """Whether a judged dimension can fail a trial: a rubric dimension on the capability axis, in the declared pass."""
    return measure.family == RUBRIC_FAMILY and measure.axis == "capability" and _in_the_pass(bundle, measure.name)


def _in_the_pass(bundle: AnalysisContextBundle, name: str) -> bool:
    """Whether the aspect's pass holds the check read as ``name``; a classifier's accuracy is its label match, read."""
    standard = PassStandard(
        threshold=bundle.frontier.rubric_threshold,
        catalog=bundle.measure_catalog,
        pass_checks=declared_pass_checks(bundle.declared),
    )
    return standard.holds(MATCH_MEASURE if name == ACCURACY_MEASURE else name)


def declared_kind(bundle: AnalysisContextBundle, name: str) -> Literal["check", "number", "unstated"]:
    """A reading's kind, as its declaration states it: a check where it can fail a trial, a number where it cannot.

    A judged dimension by its axis; a goal check, the classifier's accuracy and its label match by what they are; any
    other measure by its declared description (the host's descriptor the catalog carries, else the engine's core one),
    whether it reads as a rate (:func:`~threetears.evals.kernel.metrics.reads_as_rate`). One the aspect's declared pass
    leaves out (``AspectDesign.pass_checks``) can fail no trial. ``unstated`` where
    this evidence holds no description of it: a host measure no trial scored, whose descriptor the catalog does not
    carry.
    """
    judged = next((measure for measure in bundle.judged_measures if measure.name == name), None)
    if judged is not None:
        return "check" if _counts(bundle, judged) else "number"
    descriptor = bundle.measure_catalog.get(name) or METRIC_DESCRIPTORS.get(name)
    if name == MATCH_MEASURE or reads_as_rate("measure", name, descriptor=descriptor):
        return "check" if _in_the_pass(bundle, name) else "number"
    return "number" if descriptor is not None else "unstated"


@dataclass(frozen=True)
class PassCount:
    """One arm's pass count over every trial that ran, as the engine's census holds it: the one count a first line, a
    page's lead and a listing state, with the trials nothing graded beside it.

    The pass rate, its interval and every verdict stay over the graded trials (``usable``); this says how many ran
    beside them, so no reader states a share over the graded trials alone as if they were every trial.

    :ivar passed: Graded trials that passed.
    :ivar graded: Trials graded (the census's ``usable``).
    :ivar ran: Trials that ran.
    :ivar cases: Distinct cases that ran.
    :ivar graded_cases: Distinct cases with a graded trial.
    :ivar ungraded_cases: The cases of the trials not graded, in the trials' order.
    :ivar ungraded_cases_in_part: Whether those are only some of them: the bundle holds fewer lost trials than were
        lost, and no outcome of the rest (:func:`counts_every_trial`).
    :ivar ungraded_role: The role the first held ungraded trial's error was recorded under (``judge``, ``test setup``,
        ...); None where none is held, or it names none.
    :ivar ungraded_error: That error, in its own words; None where none is held.
    :ivar ungraded_causes: The census's causes of the trials not graded (``infra``, ``judge_truncated``, ...), the
        most common first: what is said where no trial's own error is held.
    :ivar candidate_failed: Graded trials the candidate failed by failing to answer (the runner raised, its model call
        failed): each counts against it, and no grader had an answer to read on it.
    :ivar candidate_error: The first such trial's recorded error, in its own words; None where none is held.
    """

    passed: int
    graded: int
    ran: int
    cases: int
    graded_cases: int
    ungraded_cases: tuple[str, ...]
    ungraded_role: str | None
    ungraded_error: str | None
    ungraded_causes: tuple[str, ...] = ()
    ungraded_cases_in_part: bool = False
    candidate_failed: int = 0
    candidate_error: str | None = None

    @property
    def ungraded(self) -> int:
        """Trials that ran and were not graded: lost (a grader that raised, a declined call, a check of the pass not read)."""
        return self.ran - self.graded

    @property
    def none_answered(self) -> bool:
        """Whether the candidate failed every graded trial without answering, so no grader read an answer on any."""
        return self.graded > 0 and self.candidate_failed == self.graded


def pass_count(bundle: AnalysisContextBundle, board: ArmScoreboard) -> PassCount:
    """One arm's :class:`PassCount`, read off its census (``board``) and its trials in ``bundle``.

    :param bundle: The aspect's evidence.
    :param board: The arm's scoreboard row in it.
    :return: The count.
    """
    # Lost trials are kept first where a bundle holds only some trials, so an error is held wherever one was lost.
    lost = [trial for trial in bundle.trials if trial.arm == board.variant_key and trial.state == "lost"]
    recorded = next((trial.error_words for trial in lost if trial.error_words), None)
    role, words = first_recorded_error(recorded) if recorded is not None else (None, None)
    unanswered = next(
        (
            trial.error_words
            for trial in bundle.trials
            if trial.arm == board.variant_key
            and trial.state == "failed"
            and trial.cause in _UNANSWERED
            and trial.error_words
        ),
        None,
    )
    return PassCount(
        passed=board.passed,
        graded=board.usable,
        ran=board.ran,
        cases=board.cases,
        graded_cases=board.usable_cases,
        ungraded_cases=tuple(cases_ended(bundle, "lost", arm=board.variant_key)),
        ungraded_cases_in_part=not counts_every_trial(bundle) and len(lost) < board.ran - board.usable,
        ungraded_role=role,
        ungraded_error=words,
        ungraded_causes=tuple(sorted(board.lost, key=lambda cause: (-board.lost[cause], cause))),
        candidate_failed=sum(board.failed.get(cause, 0) for cause in _UNANSWERED),
        candidate_error=first_recorded_error(unanswered)[1] if unanswered is not None else None,
    )


@dataclass(frozen=True)
class TrialReading:
    """How one trial ended: its state, why, and the checks it failed.

    :ivar no_criterion: Whether it passed with nothing to fail it.
    :ivar outside_checks: The checks it failed that its aspect's declared pass leaves out; empty where none is declared.
    :ivar every_check: How it would have ended with every check held, where its aspect declares its pass checks; None
        where none are declared, when ``state`` is that.
    :ivar outside_held: Each check that pass leaves out and whether it held it, by name, guardrails aside
        (:func:`~threetears.evals.kernel.scoring.outside_checks`).
    :ivar graded_on: What of its pass graded it, by the name each is read under, whatever each read.
    :ivar unknown: Whether it is lost only because a part of its pass went unread
        (:attr:`~threetears.evals.kernel.scoring.TrialVerdict.unknown`).
    """

    state: TrialState
    cause: str | None
    failed_checks: tuple[TrialCheck, ...] = ()
    no_criterion: bool = False
    outside_checks: tuple[TrialCheck, ...] = ()
    every_check: TrialState | None = None
    outside_held: tuple[tuple[str, bool], ...] = ()
    graded_on: tuple[str, ...] = ()
    unknown: bool = False


def _with_every_check(result: ResultView, standard: PassStandard, verdict: TrialVerdict) -> TrialState | None:
    """How a trial would have ended with every check held; None where none are declared, whose pass holds every one. One
    lost for a declared check it is missing did not hold every check: it is lost here too, unless one it was read on
    failed it."""
    if not standard.pass_checks:
        return None
    every = trial_verdict(result, replace(standard, pass_checks=frozenset())).state
    return "lost" if every == "passed" and verdict.cause == "pass_unread" else every


def read_trial(result: ResultView, standard: PassStandard) -> TrialReading:
    """How one trial ended, as :func:`~threetears.evals.kernel.scoring.trial_verdict` decides it: lost, failed or
    passed, and why, each check by its measure's key (a page names it when it is rendered, never the bundle).

    :param result: The stored result.
    :param standard: What the aspect holds a trial to.
    :return: The trial's reading.
    """
    verdict: TrialVerdict = trial_verdict(result, standard)
    outside = [check for check in failed_checks(result, standard.catalog) if not standard.holds(check.measure)]
    return TrialReading(
        state=verdict.state,
        cause=verdict.cause,
        failed_checks=_trial_checks(verdict.failed_checks),
        # Said of a passed trial alone: one its candidate failed counts against it, graded or not.
        no_criterion=verdict.state == "passed" and verdict.no_criterion,
        outside_checks=_trial_checks(outside),
        every_check=_with_every_check(result, standard, verdict),
        outside_held=tuple(outside_checks(result, standard).items()),
        graded_on=verdict.graded_on,
        unknown=verdict.unknown,
    )


def _trial_checks(checks: Iterable[FailedCheck]) -> tuple[TrialCheck, ...]:
    return tuple(TrialCheck(name=check.measure, expression=check.expression) for check in checks)


@dataclass(frozen=True)
class TrialsAndCensus:
    """What :func:`trials_and_census` reads off the results: the bundle fields it fills."""

    scoreboard: list[ArmScoreboard]
    trials: list[TrialRow]
    trials_omitted: int
    #: How every trial of every case ended, where ``trials`` leaves some out; else empty.
    case_outcomes: list[CaseOutcomes]
    #: Whether the member runs' case lists differ, so a case's place is where it first stands in their union, in run
    #: order, and no one run's list need hold it at that line (``AnalysisContextBundle.case_lists_differ``).
    case_lists_differ: bool = False


def trials_and_census(
    results: Sequence[ResultView],
    *,
    arm_order: Sequence[str],
    strata: Mapping[str, str | None],
    criteria: Mapping[str, str],
    standard: PassStandard,
    load_judge_evidence: Callable[[Sequence[str]], Mapping[str, JudgeEvidence]],
    load_results: Callable[[Sequence[str]], Sequence[EvalResult]],
    rubric_scales: Mapping[str, Mapping[str, RubricScale]],
    names: Mapping[str, str] | None = None,
    case_lists: Sequence[Sequence[str]] = (),
) -> TrialsAndCensus:
    """Every trial's row and every arm's census, over the campaign's results.

    :param results: Every result of the resolved member runs, after the bundle's own rewrites (a classifier's failure
        read as a miss), each as the readers read it: its reading or the result. How each trial ended, the census and
        which trials are kept are read off these.
    :param arm_order: The arms' variant keys in the order the bundle lists them; an arm absent here is listed after,
        by key.
    :param strata: Each test case's declared stratum, by case id.
    :param names: The name each test case's author gave it, by case id, for the cases that have one.
    :param case_lists: The member runs' frozen case lists (``EvalRun.test_case_ids``), in the bundle's run order: each
        case's place is where it first stands in them, from 1 (:func:`case_places`), carried on its rows
        (:attr:`~threetears.evals.analysis.bundle.schema.TrialRow.case_place`), and whether they differ is
        ``case_lists_differ``. Empty carries no place.
    :param criteria: Each judged dimension's rubric criterion as the judge was asked it, by dimension name.
    :param standard: What the aspect holds a trial to.
    :param load_judge_evidence: Reads what each named result's judge was handed, by result id, omitting a result with
        none. Called once, with every kept result that records a trace (``EvalResult.has_trace``), so the trials cost
        one read however many are kept; not called when none does.
    :param load_results: Reads the named results whole, by id, in one read. Called once, with the kept trials (at most
        :data:`~threetears.evals.analysis.bundle.caps.MAX_TRIALS`), whose rows show the judge's reasons and its "could
        not tell" notes, which a reading leaves out; not called when none is kept. Only those fields of a row are read
        off the whole result, and the bundle's rewrites touch none of them.
    :param rubric_scales: The scale each run's template dims were answered on (``EvalRun.rubric_scales``), by run id:
        what a dim the judge could not tell on is shown on, since that answer carries no score of its own.
    :return: The census, the kept rows and how many were left out. The losses by cause and the differential-loss flag
        are the bundle's ``exclusions`` and ``differential_exclusions``, which the assembler counts off the same
        results under the same declared pass, never counted again here.
    :raises ConflictError: A kept trial's result was no longer stored when it was read whole (409).
    """
    readings = {result.id: read_trial(result, standard) for result in results}
    position = {variant: index for index, variant in enumerate(arm_order)}
    arms = sorted({result.variant_key for result in results}, key=lambda key: (position.get(key, len(position)), key))
    by_arm = {arm: [result for result in results if result.variant_key == arm] for arm in arms}
    scoreboard = [_census(arm, by_arm[arm], readings, standard) for arm in arms]
    places = case_places(case_lists)
    order = trial_order(places, {result.test_case_id for result in results})
    ordered = sorted(
        results,
        key=lambda result: (
            order(result.test_case_id, position.get(result.variant_key, len(position)), result.k_iteration),
            result.eval_run_id,
            result.id,
        ),
    )
    kept, omitted = capped(ordered, MAX_TRIALS, weight=lambda result: _KEEP_WEIGHT[readings[result.id].state])
    traced = [result.id for result in kept if result.has_trace]
    evidence = load_judge_evidence(traced) if traced else {}
    # A case whose trials were all left out is labelled too where no transcript would label it, as a held one is.
    left_out = [result for result in ordered if not result.has_trace] if omitted else []
    labels = _case_labels([*kept, *left_out], strata, evidence, names or {})
    whole = _whole(kept, load_results)
    rows = [
        _row(
            f"T{index}",
            whole[result.id],
            readings[result.id],
            labels[result.test_case_id],
            strata,
            criteria,
            evidence.get(result.id),
            rubric_scales.get(result.eval_run_id, {}),
            places.get(result.test_case_id),
        )
        for index, result in enumerate(kept, start=1)
    ]
    return TrialsAndCensus(
        scoreboard=scoreboard,
        trials=rows,
        trials_omitted=omitted,
        case_outcomes=_outcomes(ordered, arms, readings, labels, strata, names or {}, places) if omitted else [],
        case_lists_differ=len({tuple(cases) for cases in case_lists}) > 1,
    )


def case_places(case_lists: Sequence[Sequence[str]]) -> dict[str, int]:
    """Each case's place from 1: where it first stands in ``case_lists``, the member runs' frozen case lists chained
    in the bundle's run order (created, then id), each case kept where it first appears. Where every run holds one
    list (an ``Eval``'s every arm, the usual host campaign), that is the case's line in it, the line of a cases file.
    Where the lists differ (a case added or dropped between runs, a run reordered, runs sharded), it is the order the
    campaign first launched its cases in, so no two cases share a number, and no one run's list need hold the case at
    that line (a run over cases 1 to 38 and the next over 39 to 76 numbers the second's first case 39, and a case
    dropped from a later run keeps its number). Never read off a case's id.

    :param case_lists: The member runs' ``test_case_ids``, in the bundle's run order.
    :return: Each case's place, by case id.
    """
    ordered = dict.fromkeys(case for cases in case_lists for case in cases)
    return {case: place for place, case in enumerate(ordered, start=1)}


def committed_order(seed: str, launches: Sequence[Sequence[str]]) -> list[str]:
    """The order a quick-path comparison reads its cases in, committed before any answer is seen: launch by launch, each
    launch's new cases (those no launch before it held) in a fixed pseudo-random order of their own, appended after
    every case before them. A case a launch left unfinished keeps its place; a later launch plays it again where it
    stands. The order depends on the case set and the cases alone, never on an answer, a time or an id drawn at random,
    so every reader of the store recomputes it and two runs of one comparison over one case set play it alike.

    Each launch's new cases are ordered by a digest of ``seed`` (the comparison's case set, its runs' ``template_id``)
    and the case's id, which places a case the same wherever it is first launched: the shuffle is once per case.

    :param seed: What the shuffle is keyed on: the case set's id.
    :param launches: Each launch's cases, in launch order, each list as its runs hold it.
    :return: Every case, each once, in the committed order.
    """
    order: list[str] = []
    held: set[str] = set()
    for cases in launches:
        new = [case for case in dict.fromkeys(cases) if case not in held]
        new.sort(key=lambda case: hashlib.sha256(f"{seed}\x00{case}".encode()).digest())
        order += new
        held |= set(new)
    return order


def bet_places(
    created_by: str, runs: Sequence[EvalRun], results: Sequence[ResultView], *, planned_looks: int | None
) -> dict[str, int] | None:
    """Each case's place in the longest complete prefix of a quick-path comparison's committed order, which the
    mixture bet reads its paired contrasts in; ``None`` where the campaign is not one, and every reading is as an
    engine campaign's.

    **The order is committed before any answer** (:func:`committed_order` over the runs' launches, each a launch group
    in the bundle's run order), and the quick path plays each launch's cells case by case in it. **The bet reads its
    longest complete prefix**: the cases from the first, in order, up to the first case some arm has not recorded at
    every repeat (each ``k_iteration`` 1 to the runs' ``k_runs``), counting a row that runs again
    (:func:`~threetears.evals.kernel.result_condition.runs_again`) as not recorded. A case past that point is not read,
    however much of it is recorded, until every case before it is complete.

    So every reading is a prefix of one fixed sequence, each case's value final once read, and the order was fixed
    before any answer: the bet's capital over that sequence is a supermartingale under the null, and Ville's inequality
    bounds its running maximum at EVERY prefix, so a reading taken at any time, chosen however, by someone who watched
    any cells (past the prefix included), keeps the error it states. Neither latency nor when a run stopped decides
    what is read, only how far the prefix has reached.

    A quick-path comparison is decided from stored facts only, so every reader of a stored campaign reads it alike:

    - its origin: the quick path filed it (``EvalCampaign.created_by`` is
      :data:`~threetears.evals.kernel.candidate_kind.QUICK_PATH_FILER`), so a host's campaign over the quick path's
      runs (``campaign_create``, filed as its caller) is not one;
    - every run is of a kind only the quick path launches
      (:data:`~threetears.evals.kernel.candidate_kind.QUICK_PATH_KINDS`), and it holds a result;
    - no arm recorded a cell (a case at a repeat) in two runs, a row that runs again aside, which is how the quick path
      continues one comparison: a recorded cell is never run again, so the bet is one process;
    - no plan of looks is in force (``planned_looks``), which reads α/L instead.

    :param created_by: Who filed the campaign.
    :param runs: The member runs, in the bundle's run order.
    :param results: Their results.
    :param planned_looks: The plan of looks in force, or ``None``.
    :return: Each case of the complete prefix's place, from 1, by case id, or ``None``.
    """
    if (
        planned_looks is not None
        or created_by != QUICK_PATH_FILER
        or not results
        or any(run.candidate_kind not in QUICK_PATH_KINDS for run in runs)
    ):
        return None
    held: set[tuple[str, str, int]] = set()
    repeats: dict[str, dict[str, set[int]]] = {}
    for result in results:
        if runs_again(result):
            continue
        cell = (result.variant_key, result.test_case_id, result.k_iteration)
        if cell in held:
            return None
        held.add(cell)
        repeats.setdefault(result.test_case_id, {}).setdefault(result.variant_key, set()).add(result.k_iteration)
    arms = {result.variant_key for result in results}
    every_repeat = set(range(1, max((run.k_runs for run in runs), default=1) + 1))
    launches: dict[str, list[str]] = {}
    for run in runs:
        launches.setdefault(run.launch_group_id or run.id, []).extend(run.test_case_ids)
    seed = next((run.template_id for run in runs if run.template_id is not None), "")
    places: dict[str, int] = {}
    for case in committed_order(seed, list(launches.values())):
        on_arms = repeats.get(case, {})
        if set(on_arms) != arms or any(ran != every_repeat for ran in on_arms.values()):
            break
        places[case] = len(places) + 1
    return places


class RedrawnCells(NamedTuple):
    """The cells of a comparison that recorded no answer on some row, each once, by where each stands: still to run again
    (``pending``), run again by a take-up of its run (``taken_up``), or run again by a later launch of a continued
    comparison (``continued``); each with how many of those were cut while they ran. Read by
    :func:`~threetears.evals.analysis.bundle.comparisons.redrawn_sentence`, in this order.

    :ivar pending: Cells with no answer yet, which run again when the comparison is continued or its run taken up.
    :ivar pending_cut: How many of them were cut while they ran.
    :ivar taken_up: Cells a take-up ran again, written over their rows (``EvalResult.written_over``).
    :ivar taken_up_cut: How many of them had been cut while they ran.
    :ivar continued: Cells a later launch answered, their rows with no answer kept beside.
    :ivar continued_cut: How many of them had been cut while they ran.
    """

    pending: int = 0
    pending_cut: int = 0
    taken_up: int = 0
    taken_up_cut: int = 0
    continued: int = 0
    continued_cut: int = 0

    @property
    def any(self) -> bool:
        """Whether any cell recorded no answer on some row."""
        return bool(self.pending or self.taken_up or self.continued)


def redrawn_cells(results: Sequence[ResultView]) -> RedrawnCells:
    """How many cells of ``results`` recorded no answer on some row, so they ran or run again
    (:func:`~threetears.evals.kernel.result_condition.runs_again`), and how many of those were cut while they ran (a row
    of termination ``cancelled``), each by where it stands (:class:`RedrawnCells`): a running total over every row, each
    cell counted once however many of its rows recorded nothing. A cell is an arm's case at one repeat, its arm the
    variant its rows were stamped with. A cell some row still leaves without an answer is pending. A run taken up again
    writes such a cell's new row over the old one, so the row it wrote says what it replaced
    (``EvalResult.written_over``: ``cut``, or ``unanswered``), and the cell ran again by a take-up; a cell whose row
    with no answer is kept beside an answer of a later run ran again when its comparison was continued. Rows a take-up
    wrote over before ``written_over`` existed carry nothing, so a comparison over runs taken up before it counts fewer
    cells than ran again. The one count of them, which a quick-path comparison's print and every comparison family on
    the page and in the bundle say (:func:`~threetears.evals.analysis.bundle.comparisons.redrawn_sentence`).

    :param results: Every result of the comparison's runs.
    :return: The cells, by where each stands.
    """
    rows: dict[tuple[str, str, int], list[ResultView]] = {}
    for result in results:
        rows.setdefault((result.variant_key, result.test_case_id, result.k_iteration), []).append(result)
    counts = [0] * 6
    for cell_rows in rows.values():
        unanswered = [row for row in cell_rows if runs_again(row)]
        over = [row.written_over for row in cell_rows if row.written_over is not None]
        if not unanswered and not over:
            continue
        cut = any(row.termination == "cancelled" for row in unanswered) or "cut" in over
        if len(unanswered) == len(cell_rows):
            where = 0  # no row answers it yet
        elif over:
            where = 2  # a take-up answered it, over its row
        else:
            where = 4  # a later launch answered it
        counts[where] += 1
        counts[where + 1] += cut
    return RedrawnCells(*counts)


def taken_up(created_by: str, runs: Sequence[EvalRun], results: Sequence[ResultView]) -> frozenset[str]:
    """The member runs of a quick-path comparison that did not finish and that a later launch of the comparison took up:
    every run that did not reach ``completed`` in any launch before the newest, where the bet reads the comparison
    (:func:`bet_places`, with no plan of looks; empty otherwise).

    The quick path continues a comparison by running every cell its launches never recorded, after the cells they
    recorded, which it keeps (:mod:`threetears.evals.quick.continuation`). So a launch that stopped is taken up once a
    later launch has run: that launch ran every cell it left, and whether the comparison opens with a verdict is the
    newest launch's ending alone. A launch is a launch group (``EvalRun.launch_group_id``); a run with none takes up
    nothing and is taken up by nothing.

    :param created_by: Who filed the campaign.
    :param runs: The member runs, in the bundle's run order.
    :param results: Their results.
    :return: The runs taken up, by id.
    """
    if not runs or bet_places(created_by, runs, results, planned_looks=None) is None:
        return frozenset()
    newest = runs[-1].launch_group_id
    if newest is None:
        return frozenset()
    return frozenset(
        run.id
        for run in runs
        if run.status != "completed" and run.launch_group_id is not None and run.launch_group_id != newest
    )


def _outcomes(
    ordered: Sequence[ResultView],
    arms: Sequence[str],
    readings: Mapping[str, TrialReading],
    labels: Mapping[str, str],
    strata: Mapping[str, str | None],
    names: Mapping[str, str],
    places: Mapping[str, int],
) -> list[CaseOutcomes]:
    """How every trial of every case ended, in the trials' order (``ordered``), each arm's in ``arms``' order: a state
    and a cause a trial, with what names the case. A case no held trial labels (``labels``) carries the name its author
    gave it, or none: what it asked was not read."""
    by_case: dict[str, dict[str, list[tuple[TrialState, str | None]]]] = {}
    for result in ordered:
        reading = readings[result.id]
        by_arm = by_case.setdefault(result.test_case_id, {arm: [] for arm in arms})
        by_arm[result.variant_key].append((reading.state, reading.cause))
    return [
        CaseOutcomes(
            case_id=case,
            label=labels.get(case) or names.get(case),
            place=places.get(case),
            stratum=strata.get(case),
            arms=list(by_arm.values()),
        )
        for case, by_arm in by_case.items()
    ]


def _whole(
    kept: Sequence[ResultView], load_results: Callable[[Sequence[str]], Sequence[EvalResult]]
) -> dict[str, EvalResult]:
    """The kept trials' results, whole, by id, in one read; none when no trial is kept.

    :raises ConflictError: A kept trial's result was no longer stored: its row would show no reason the judge gave, as
        though it gave none.
    """
    if not kept:
        return {}
    whole = {result.id: result for result in load_results([result.id for result in kept])}
    if missing := [result.id for result in kept if result.id not in whole]:
        raise ConflictError(
            f"the kept trials' results {missing!r} were no longer stored when read whole for their rows",
            remedy=_STALE_TRIALS_REMEDY,
        )
    return whole


def _census(
    arm: str, results: Sequence[ResultView], readings: Mapping[str, TrialReading], standard: PassStandard
) -> ArmScoreboard:
    """One arm's census over its trials, with what they cost."""
    states = [readings[result.id] for result in results]
    lost = Counter(reading.cause or "unknown" for reading in states if reading.state == "lost")
    failed = Counter(reading.cause or "unknown" for reading in states if reading.state == "failed")
    usable = [result for result, reading in zip(results, states, strict=True) if reading.state != "lost"]
    priced = [result.cost_usd for result in results if result.cost_usd is not None]
    replies = [
        cost
        for result in results
        if delivered_a_turn(result)
        and (
            cost := production_replicating_cost(
                result.usage,
                substituted_deliveries=count_substituted_deliveries(result),
                candidate_kind=result.candidate_kind,
            )
        )
        is not None
    ]
    return ArmScoreboard(
        variant_key=arm,
        ran=len(results),
        # The census orders its causes itself (most trials first), on assembly and on every read back.
        lost=dict(lost),
        usable=len(usable),
        passed=sum(1 for reading in states if reading.state == "passed"),
        failed=dict(failed),
        held_every_check=_held_every_check(states),
        outside_checks=_outside_counts(states),
        unread_pass_checks=_unread_pass_checks(results, readings, standard),
        cases=len({result.test_case_id for result in results}),
        usable_cases=len({result.test_case_id for result in usable}),
        no_criterion=sum(1 for reading in states if reading.state == "passed" and reading.no_criterion),
        test_cost_usd=sum(priced) if priced else None,
        n_cost_unpriced=len(results) - len(priced),
        reply_cost_usd=sum(replies) / len(replies) if replies else None,
        depth=depth_of(Counter(result.test_case_id for result in usable).values()),
        unanswered=_unanswered(results),
        pricing=_pricing(results),
        cost_sources=_cost_sources(results),
    )


def _held_every_check(states: Sequence[TrialReading]) -> EveryCheckCount | None:
    """An arm's count with every check held, where its aspect declares its pass checks; None where it declares none."""
    ended = [reading.every_check for reading in states if reading.every_check is not None]
    if not ended:
        return None
    return EveryCheckCount(passed=ended.count("passed"), usable=len(ended) - ended.count("lost"))


def _unread_pass_checks(
    results: Sequence[ResultView], readings: Mapping[str, TrialReading], standard: PassStandard
) -> dict[str, UnreadPassCheck]:
    """How far one arm was read on each declared pass check it was not read on at every trial its candidate answered, by
    the name each is read under; none where its candidate answered no trial the setup kept, which left nothing to read
    them on."""
    if not standard.pass_checks:
        return {}
    answered = [
        (result.test_case_id, {goal_check_of(name) or name for name in reading.graded_on})
        for result in results
        if (reading := readings[result.id]).state == "passed" or reading.cause in ("check", "judged", "pass_unread")
    ]
    ran = {result.test_case_id for result in results}
    short: dict[str, UnreadPassCheck] = {}
    for name in standard.pass_checks:
        if all(name in read for _case, read in answered):
            continue
        about = {case for case in ran if name in standard.case_checks[case]}
        held = [name in read for case, read in answered if case in about]
        goal = goal_check_measure(name)
        key = goal if goal in standard.catalog or speaks_the_goal_language(name) else name
        short[key] = UnreadPassCheck(read=sum(held), trials=len(held), cases=len(about))
    return dict(sorted(short.items()))


class _ReadOn(Protocol):
    """How far an arm was read on one check of its aspect's pass, in a bundle or a report's input."""

    @property
    def read(self) -> int: ...

    @property
    def trials(self) -> int: ...


class _PassRow(Protocol):
    """An arm's row as a scoreboard holds it, in a bundle or a report's input: how its trials came out under the pass."""

    @property
    def passed(self) -> int | None: ...

    @property
    def failed(self) -> Mapping[str, int]: ...

    @property
    def lost(self) -> Mapping[str, int]: ...

    @property
    def unread_pass_checks(self) -> Mapping[str, _ReadOn]: ...


def arms_short_of_a_check(board: Mapping[str, _PassRow]) -> list[str]:
    """The arms of one aspect read on a check its declared pass is made of over a smaller share of the trials it applies
    to than another arm was, so their pass rates leave out different shares of their trials. An arm whose every trial short
    of a check failed another lost none, and is not one.

    :param board: Each arm's scoreboard row on the aspect.
    :return: The arms, in the board's order.
    """
    shares: dict[str, dict[str, Fraction]] = {}
    for name in {name for row in board.values() for name in row.unread_pass_checks}:
        for arm, row in board.items():
            short = row.unread_pass_checks.get(name)
            if short is not None and short.trials:
                shares.setdefault(name, {})[arm] = Fraction(short.read, short.trials)
            elif short is None and (row.passed or {"check", "judged"} & set(row.failed)):
                shares.setdefault(name, {})[arm] = Fraction(1)
    return [
        arm
        for arm, row in board.items()
        if row.lost.get("pass_unread")
        and any(arm in held and held[arm] < max(held.values()) for held in shares.values())
    ]


def _outside_counts(states: Sequence[TrialReading]) -> list[OutsideCheckCount]:
    """How often an arm held each check its aspect's declared pass leaves out, by the check's name."""
    graded = Counter(name for reading in states for name, _ in reading.outside_held)
    passed = Counter(name for reading in states for name, held in reading.outside_held if held)
    return [OutsideCheckCount(name=name, passed=passed[name], graded=graded[name]) for name in sorted(graded)]


def _cost_sources(results: Sequence[ResultView]) -> ArmCostSources | None:
    """What an arm's cost per reply is made of (:func:`~threetears.evals.kernel.usage_capture.production_cost_by_source`),
    over the replies that cost is the mean over: every trial that took a turn and priced one.

    :param results: The arm's trials.
    :return: Each source's part; None where no reply was priced.
    """
    replies = [
        (result.test_case_id, split)
        for result in results
        if delivered_a_turn(result)
        and (
            split := production_cost_by_source(
                result.usage,
                substituted_deliveries=count_substituted_deliveries(result),
                candidate_kind=result.candidate_kind,
            )
        )
        is not None
    ]
    return _made_of(replies) if replies else None


def _made_of(replies: Sequence[tuple[str, Mapping[ProductionCostSource, SourceCost]]]) -> ArmCostSources:
    """What the cost of some replies is made of, each reply by its case and its cost by source."""
    by_case: dict[str, list[Mapping[ProductionCostSource, SourceCost]]] = {}
    for case, split in replies:
        by_case.setdefault(case, []).append(split)

    def spent(source: ProductionCostSource, splits: Sequence[Mapping[ProductionCostSource, SourceCost]]) -> float:
        return math.fsum(split[source].usd for split in splits) / len(splits)

    def spend(source: ProductionCostSource) -> CostSourceSpend:
        """The source over every reply; not known where it made calls and none of them was priced."""
        usd = spent(source, [split for _, split in replies])
        unpriced = sum(split[source].unpriced for _, split in replies)
        return CostSourceSpend(usd=None if unpriced and not usd else usd, unpriced=unpriced)

    return ArmCostSources(
        replies=len(replies),
        candidate=spend("candidate"),
        inner_agent=spend("inner_agent"),
        external=spend("external"),
        by_case={
            case: (spent("candidate", splits), spent("inner_agent", splits), spent("external", splits))
            for case, splits in sorted(by_case.items())
        },
    )


#: The usage role a tool the model called is metered under, in its provider's units: every other role is a model's.
_TOOL_ROLE = "external"


def _pricing(results: Sequence[ResultView]) -> ArmPricing | None:
    """How one arm's production cost was priced, off the rows of the roles a production deployment pays for
    (:func:`~threetears.evals.kernel.usage_capture.production_rows`): the price sources the priced rows name, the
    providers the model rows name (every role but ``external``), the providers the external rows name apart from them,
    and the calls counted and priced over every row, each None once a row did not count its calls.

    A tool the model called (a web-search API, metered as an ``external`` row) never reads as a provider of the model:
    its spend is the cost's and its calls are counted, but it is named as tool spend (``tool_providers``).

    A row holding only unanswered calls (:attr:`~threetears.evals.schema.models.RoleUsage.answers_nothing`)
    priced nothing and counted no answered call, so it is no row of the cost's: never one that left its calls
    uncounted, and never one whose provider went unrecorded. Every other model row names who served it or leaves it
    unrecorded, a row that reported no count included.

    :param results: The arm's trials.
    :return: The pricing; None where no trial recorded a production row of an answered call.
    """
    rows = [
        row
        for result in results
        for row in production_rows(result.usage or [], candidate_kind=result.candidate_kind)
        if not row.answers_nothing
    ]
    if not rows:
        return None
    counted = all(row.call_count is not None for row in rows)
    model_rows = [row for row in rows if row.role != _TOOL_ROLE]
    providers = sorted({name for row in model_rows if (name := _served_by(row))})
    return ArmPricing(
        sources=sorted({row.price_source for row in rows if row.cost_usd is not None and row.price_source}),
        providers=providers,
        providers_in_part=bool(providers) and any(_served_by(row) is None for row in model_rows),
        tool_providers=sorted({row.provider for row in rows if row.provider and row.role == _TOOL_ROLE}),
        calls=sum(row.call_count or 0 for row in rows) if counted else None,
        priced_calls=sum(row.call_count or 0 for row in rows if row.cost_usd is not None) if counted else None,
    )


def _served_by(row: UsageView) -> str | None:
    """Who served a model row's calls: the upstream its replies named (``served_provider``), else the provider a host
    named on the row; ``None`` = not recorded, never a guess."""
    return row.served_provider or row.provider or None


def _unanswered(results: Sequence[ResultView]) -> list[RoleUnanswered]:
    """Each role's unanswered calls over one arm's trials, for every role a usage row counted them in.

    Sums what each row counted (``RoleUsage.unanswered_retried``, ``unanswered_lost``, ``unanswered_reasons``) and
    never adds a row that counted nothing as zero: a role no row counted in is absent, and a trial whose row in a
    counting role counted nothing (any of its rows there) is ``results_uncounted``. ``calls`` sums the counting rows' answered calls (none on a row
    holding only unanswered calls), and is
    None once one of them did not count its calls, since a share over a partial denominator would overstate.

    :param results: The arm's trials.
    :return: One entry per counting role, the roles in their known order, then any other by name.
    """
    counting: dict[str, list[UsageView]] = {}
    for result in results:
        for row in result.usage or ():
            if row.unanswered_retried is not None or row.unanswered_lost is not None:
                counting.setdefault(row.role, []).append(row)
    order = {role: index for index, role in enumerate(USAGE_ROLES)}
    entries: list[RoleUnanswered] = []
    for role in sorted(counting, key=lambda name: (order.get(name, len(order)), name)):
        rows = counting[role]
        retried: int | None = None
        lost: int | None = None
        calls: int | None = 0
        reasons: Counter[str] = Counter()
        for row in rows:
            retried = sum_optional_tokens(retried, row.unanswered_retried)
            lost = sum_optional_tokens(lost, row.unanswered_lost)
            reasons.update(row.unanswered_reasons or {})
            # A row holding only unanswered calls answered none (``RoleUsage.answers_nothing``): 0 answered calls, never
            # a row that left its answered calls uncounted.
            answered = 0 if row.answers_nothing else row.call_count
            calls = None if calls is None or answered is None else calls + answered
        uncounted = sum(
            1
            for result in results
            if any(
                row.role == role and row.unanswered_retried is None and row.unanswered_lost is None
                for row in result.usage or ()
            )
        )
        unanswered = (retried or 0) + (lost or 0)
        # A share over both kinds, so a row that counted only one of them leaves the share not counted, never a zero.
        both = all(row.unanswered_retried is not None and row.unanswered_lost is not None for row in rows)
        sent = None if calls is None or not both else calls + unanswered
        entries.append(
            RoleUnanswered(
                role=role,
                retried=retried,
                lost=lost,
                reasons=dict(reasons) or None,
                calls=calls,
                share=unanswered / sent if sent else None,
                results_uncounted=uncounted,
            )
        )
    return entries


def _case_labels(
    results: Sequence[ResultView],
    strata: Mapping[str, str | None],
    evidence: Mapping[str, JudgeEvidence],
    names: Mapping[str, str],
) -> dict[str, str]:
    """Each case's label, over ``results``, the kept trials first: the name its author gave it; else its stratum, then
    the first input its first trial's transcript recorded, else its id.

    A given name is the one label a person chose, and the report names the case by it. The rest is derived rather
    than declared: a generated test case carries no human label, and the first thing it asked, as the judge was shown
    it, is evidence of what it is, where a guessed name would not be.
    """
    labels: dict[str, str] = {}
    for result in results:
        if result.test_case_id in labels:
            continue
        if (given := names.get(result.test_case_id)) is not None:
            labels[result.test_case_id] = given
            continue
        shown = evidence.get(result.id)
        asked = shown.case_material if shown is not None else ""
        words = " ".join(asked.split())
        lead = capped_text(words, MAX_LABEL_INPUT_CHARS) if words else result.test_case_id
        stratum = strata.get(result.test_case_id)
        labels[result.test_case_id] = f"{stratum}: {lead}" if stratum else lead
    return labels


def _row(
    trial_id: str,
    result: EvalResult,
    reading: TrialReading,
    label: str,
    strata: Mapping[str, str | None],
    criteria: Mapping[str, str],
    evidence: JudgeEvidence | None,
    scales: Mapping[str, RubricScale],
    place: int | None,
) -> TrialRow:
    """One trial's row, every text in it capped; a dim the judge could not tell on is shown on the scale its run
    recorded for it (:func:`~threetears.evals.schema.models.rubric_dim_scale`), never assumed."""
    scores: list[RubricScore] = [
        *result.rubric_scores,
        *(score for score in (result.transcript_score, result.outcome_score) if score is not None),
    ]
    judge = [
        TrialJudgement(
            dim=score.dim,
            criterion=criteria.get(score.dim),
            score=score.score,
            scale=score.scale,
            reason=capped_text(" ".join(score.reasoning.split()), MAX_REASON_CHARS),
        )
        for score in scores
    ]
    judge += [
        TrialJudgement(
            dim=dim,
            criterion=criteria.get(dim),
            score=None,
            scale=rubric_dim_scale(dim, scales),
            reason=capped_text("could not tell: " + " ".join(reason.split()), MAX_REASON_CHARS),
        )
        for dim, reason in sorted(result.judge_cannot_tell.items())
    ]
    errors = [
        f"{who}: {error}"
        for who, error in zip(
            ERROR_ROLES,
            (result.candidate_error, result.infra_error, result.judge_error, result.runner_error),
            strict=True,
        )
        if error
    ]
    return TrialRow(
        trial_id=trial_id,
        case_id=result.test_case_id,
        case_label=label,
        case_place=place,
        stratum=strata.get(result.test_case_id),
        arm=result.variant_key,
        repeat=result.k_iteration,
        state=reading.state,
        cause=reading.cause,
        failed_checks=list(reading.failed_checks),
        outside_checks=list(reading.outside_checks),
        judged={score.dim: score.score for score in scores},
        judge=judge,
        first_input=cut_asked(evidence.case_material, MAX_INPUT_CHARS, capped_text) if evidence is not None else "",
        excerpt=tail_text(evidence.artifact, MAX_EXCERPT_CHARS) if evidence is not None else "",
        error_words=capped_text("; ".join(errors), MAX_ERROR_CHARS) if errors and reading.state != "passed" else None,
        result_id=result.id,
    )


__all__: list[str] = []
