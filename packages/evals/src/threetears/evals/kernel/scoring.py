"""Turning eval results and cells into the numbers a run reports.

**The placement rule, stated once so a later reader can recover it: every pure function
that turns eval results into the numbers a run reports lives here — unless its declared
vocabulary belongs to one host's tool, in which case it lives with the catalogue that
declares that vocabulary.** Purity is the criterion, and the module name is narrower than
its contents on purpose: latency and cost are not scores, and renaming a module that
external requirements already reference costs more than the mismatch does. The exception
half is not a hedge — it is what puts a host tool's own rollup (a conclusion-lifecycle summary, say)
in that host's adapter rather than here, and without it
that absence reads as an oversight.

So: what a single result scored (:func:`result_composite`), what a set scored together
(:func:`compute_pass_hat_k`, :func:`compute_composite_summary`, :func:`compute_dimension_summary`),
whether the loop delivered the matrix its run promised (:func:`summarize_completeness`,
:func:`reconstruct_completeness`), and what a set of results cost and how long it took
(:func:`compute_cost_summary`, :func:`compute_latency_summary`). Every one is a pure function
over eval models — give it the same results and it gives the same answer, with no storage,
no clock and no host in reach.

They live here rather than beside the run loop that produces their inputs, and the reason is
structural rather than tidiness: they are the contract a result is READ through, by the run
package and the analysis package alike, and the matrix lets analysis import the kernel and not
run. Nothing in them names a host's subject, surface or model, so every package
that needs a composite reaches them without reaching the code that drives a candidate.

:class:`CellSummary` travels with them for the same reason and one more: it is
what :func:`summarize_completeness` counts, it is bounded by construction
(a run's retained footprint is ``O(cells)``, never ``O(cells × trace volume)``),
and every field on it is an eval model or a scalar.

Not to be confused with two neighbours that answer different questions:
:mod:`threetears.evals.kernel.metrics` describes what a measure *is* — its family, unit and
how far its meaning travels — and computes no values; :mod:`threetears.evals.analysis.stats`
holds dependency-free statistical primitives (Student-t, standard error) that
know no eval model at all.
"""

from __future__ import annotations

import dataclasses

import math
from collections.abc import Collection, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, TypedDict

from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.models import (
    AsyncDelivery,
    CellTermination,
    EvalResult,
    EvalRun,
    RubricDim,
    RunCompleteness,
)
from threetears.evals.kernel.result_condition import (
    CandidateFailureCause,
    ExclusionCause,
    ResultOutcome,
    candidate_failure_cause,
    classify_result,
    counted_goal_verdicts,
    counted_rubric_scores,
    counted_score,
    delivered_a_turn,
    trial_exclusion,
)
from threetears.evals.kernel.result_reading import LatencyView, ResultView, ScoreView
from threetears.evals.kernel.host.measures import MeasureRegistry
from threetears.evals.kernel.metrics import (
    ACCURACY_MEASURE,
    MATCH_MEASURE,
    MetricDescriptor,
    describe_reported_measure,
    goal_check_measure,
    goal_check_of,
)
from threetears.evals.kernel.identity import StateCoordinateError, resolve_context_identity
from threetears.evals.kernel.usage_capture import (
    count_substituted_deliveries,
    maybe_billed_usd,
    production_replicating_cost,
)

if TYPE_CHECKING:
    from threetears.evals.kernel.host.profile import HostProfile


@dataclass(frozen=True, slots=True)
class CellSummary:
    """What a run retains per cell after the full result is durably persisted.

    Every field is bounded in size, so a run's retained footprint is
    ``O(cells)`` rather than ``O(cells × trace volume)``. That distinction is
    the point of this type: :class:`~threetears.evals.schema.models.EvalResult` carries
    the full turn-by-turn ``trace`` and the harvested ``otel_trace``, and both
    grow with how much the candidate actually did. Retaining whole results for
    the length of a run made peak memory scale with the sweep's total trace
    volume, which is a curve that meets any fixed container limit at some
    matrix size.

    This is a *pointer plus the coordinates a caller can act on* — never a
    second copy of the record. To read a cell's transcript, scores or spans,
    load it back through the storage layer by :attr:`result_id`
    (:meth:`~threetears.evals.kernel.storage.EvalStorage.load_eval_result`) — but check
    :attr:`persisted` first, because a pointer is only as good as the write it
    points at: a run's loop records a cell whose write raised as not persisted
    and goes on, so a summary can point at a record that never landed.
    """

    #: Id of the persisted :class:`~threetears.evals.schema.models.EvalResult` — the
    #: handle for reading the full record back out of storage.
    result_id: str
    test_case_id: str
    model: str
    k_iteration: int
    #: How the cell participates in scoring (ok / candidate fail / infra
    #: exclude), classified from the persisted result's structured error
    #: fields rather than re-derived by any caller.
    outcome: ResultOutcome
    #: How the cell's execution ended.
    termination: CellTermination
    #: The result's ``cost_usd`` — ``None`` when its spend could not be priced.
    cost_usd: float | None
    #: Whether the write this summary points at actually landed. ``False`` means
    #: the cell ran and produced a result that no longer exists anywhere: its
    #: write raised (``StorageError``), and the run continued. Recorded rather than inferred, because
    #: this is the one field whose ``False`` a reader cannot recover by loading
    #: the record — there is no record to load.
    persisted: bool
    #: What the cell's sends that broke before any response began and were sent again may have billed, at their calls'
    #: own price (:func:`~threetears.evals.kernel.usage_capture.maybe_billed_usd`): no row's cost holds it, and every
    #: cost cap and every stop total counts it beside ``cost_usd``.
    maybe_billed_usd: float = 0.0
    #: The largest price ceiling any judge phase of the run had asked its cost cap to hold by the time the cell was
    #: recorded, dollars; ``None`` where no cap was asked, and for a cell read back from its stored result.
    largest_judging_hold_usd: float | None = None

    @classmethod
    def from_result(cls, result: EvalResult, *, persisted: bool) -> CellSummary:
        """Summarize a persisted result down to its bounded coordinates.

        :param result: the result that was just written.
        :param persisted: whether the result's write landed (it returned, rather than raising ``StorageError``). Required
            rather than defaulted, so a new call site has to state whether
            the write was checked instead of inheriting an optimistic
            ``True``.
        """
        return cls(
            result_id=result.id,
            test_case_id=result.test_case_id,
            model=result.model,
            k_iteration=result.k_iteration,
            outcome=classify_result(result),
            termination=result.termination,
            cost_usd=result.cost_usd,
            persisted=persisted,
            maybe_billed_usd=maybe_billed_usd(result.usage, result.cost_roles),
        )


def summarize_completeness(run: EvalRun, cells: Sequence[CellSummary]) -> RunCompleteness:
    """Count what a finished run loop delivered against the matrix the run promised.

    The denominator is read from the RUN document rather than from the cells,
    because the question is whether the loop delivered what the run committed to
    — a count derived from the same list the loop walked would be internally
    consistent no matter which cases went missing before it started.

    ``infra_excluded_cells`` is counted over the *persisted* cells only, so
    :attr:`~threetears.evals.schema.models.RunCompleteness.measured_cells` (persisted minus
    excluded) cannot double-subtract a cell that was both excluded and lost.

    :param run: The authoritative run document — the source of the promised matrix.
    :param cells: What :func:`~threetears.evals.run.runner.execute_run` returned, one summary per cell it ran.
    :return: The counts, ready to store on the run.
    """
    persisted = [cell for cell in cells if cell.persisted]
    return RunCompleteness(
        expected_cells=run.expected_cells,
        produced_cells=len(cells),
        persisted_cells=len(persisted),
        infra_excluded_cells=sum(1 for cell in persisted if cell.outcome is ResultOutcome.INFRA_EXCLUDE),
        counted_from="run_loop",
    )


def reconstruct_completeness(run: EvalRun, results: Iterable[ResultView]) -> RunCompleteness:
    """Count what a run delivered from the rows it left behind, its own tally being gone.

    For the one stop :func:`~threetears.evals.kernel.scoring.summarize_completeness` cannot describe: a hard kill
    (OOM, eviction, SIGKILL) takes the process, the loop's frame and its cell
    tally together, so the run document is repaired by a *later* process which
    never saw the loop. Its only evidence is what reached storage.

    That evidence is strictly weaker, in one specific way worth stating rather
    than smoothing over: a cell that ran and whose write was refused left no row,
    and no read of storage can tell it apart from a cell that never ran at all.
    So ``produced_cells`` is set equal to ``persisted_cells`` and the missing
    cells land wholly in ``expected - produced``. The size of the shortfall is
    right; its attribution leans toward "never ran". :attr:`counted_from
    <threetears.evals.schema.models.RunCompleteness.counted_from>` records that this is a
    reconstruction so no reader has to infer it from the equality.

    :param run: The abandoned run being reclaimed — the source of the promised matrix.
    :param results: Every result stored against that run, walked once and none of it kept, so a reader can hand them
        over a page at a time (:func:`~threetears.evals.kernel.run_pages.iter_stored_results`).
    :return: The counts, ready to store on the run.
    """
    persisted = excluded = 0
    for result in results:
        persisted += 1
        excluded += classify_result(result) is ResultOutcome.INFRA_EXCLUDE
    return RunCompleteness(
        expected_cells=run.expected_cells,
        produced_cells=persisted,
        persisted_cells=persisted,
        infra_excluded_cells=excluded,
        counted_from="stored_results",
    )


def capability_scores(result: ResultView) -> list[ScoreView]:
    """The result's rubric scores on the capability axis — the ones a composite or pass^k may combine.

    A boundary dimension (:data:`~threetears.evals.schema.models.RubricAxis`) is a guardrail: something the
    candidate must not do. Averaged with capability it lets a gain on one pay for a loss on the other, so
    every whole-trial measure reads this list and the boundary scores are decided on their own
    (:attr:`~threetears.evals.analysis.bundle.schema.AnalysisContextBundle.guardrails`).
    """
    return [score for score in result.rubric_scores if score.axis == "capability"]


def boundary_dim_names(rubric: Iterable[RubricDim]) -> frozenset[str]:
    """The names of a rubric's boundary (guardrail) dims — what a judge stamps a can't-tell's axis from.

    A score carries its axis on itself; a can't-tell carries no score, so the judge phase reads the axis
    off the definition here and records the boundary ones on the result
    (:attr:`~threetears.evals.schema.models.EvalResult.judge_cannot_tell_boundary`).

    :param rubric: The template's rubric dims.
    :return: The boundary dims' names.
    """
    return frozenset(dim.name for dim in rubric if dim.axis == "boundary")


def result_composite(result: ResultView) -> float | None:
    """Normalize one result's capability rubric dims to a single 0–1 quality score.

    Composite = mean of the result's capability ``rubric_scores`` (:func:`capability_scores`), each put on
    0–1 by :attr:`~threetears.evals.schema.models.RubricScore.normalized`: ``(score - 1) / 4`` for a 1–5
    dim, the 1 or 0 itself for a pass/fail one. Capability rubric dims only — a boundary dim is a guardrail
    and is never averaged in, and the reserved ``transcript_score`` / ``outcome_score`` axes are excluded,
    mirroring :func:`~threetears.evals.kernel.scoring.compute_dimension_summary`.

    Three-way by error category (candidate vs infra):
      * **infra-excluded** (``infra_error`` / ``judge_error``) → ``None``. This
        result must be DROPPED from the quality mean, not coerced to 0.0 — an
        infra failure isn't zero quality, it's *unmeasured*. Callers exclude it
        by classifying with :func:`classify_result` before calling here.
      * **candidate fail** (any cause
        :func:`~threetears.evals.kernel.result_condition.candidate_failure_cause` names — a failed
        model in ``candidate_error``, or a turn the output cap cut off) → ``0.0``. A broken
        candidate scores zero — it depresses the mean, it doesn't vanish.
      * **ok** → the 0–1 composite, or ``None`` when the result has no rubric
        dims. A rubric-group caller coerces that ``None`` to ``0.0`` (a genuine
        no-quality-signal slot can't hide); a goal-only group leaves it undefined.

    Because ``None`` is returned for BOTH the infra-excluded and the ok-no-rubric
    cases, a caller that needs to tell them apart (drop vs coerce) must call
    :func:`classify_result` itself — :func:`~threetears.evals.kernel.scoring._group_case_composites` does.

    :param result: The eval result to score.
    :return: The 0–1 composite, ``0.0`` for a candidate failure, or ``None`` when
        there is no scoreable quality signal (infra-excluded or no rubric dims).
    """
    outcome = classify_result(result)
    if outcome is ResultOutcome.INFRA_EXCLUDE:
        return None
    if outcome is ResultOutcome.CANDIDATE_FAIL:
        return 0.0
    scores = capability_scores(result)
    if not scores or trial_exclusion(result) is not None:
        return None
    return sum(s.normalized for s in scores) / len(scores)


def composite_basis(result: ResultView) -> list[str] | None:
    """The dimensions one result's composite was meaned over, sorted — None exactly when it has no composite.

    Read off the same scores :func:`result_composite` means (:func:`capability_scores`), so the basis names
    what the arithmetic used rather than what the template declares. ``[]`` is a composite meaned over
    nothing: a candidate failure's ``0.0`` is a score by policy, not an average of any dimension.

    :param result: The eval result.
    :return: The sorted dimension names, ``[]`` for a composite set by policy, or None when there is no composite.
    """
    if result_composite(result) is None:
        return None
    return sorted({score.dim for score in capability_scores(result)})


class CompositeBasis(EvalBaseModel):
    """What a pooled composite was meaned over: the union of its members' bases, and whether they agreed.

    A composite is a mean across whatever capability dimensions each result carried, so two results scored on
    different dimension sets each give a number on 0-1 whose mean is arithmetic over two different questions.
    ``ragged`` marks that pool where the number is shown; ``bases`` names each distinct set so a reader can see
    what was pooled. A member meaned over nothing — a candidate failure's ``0.0``, set by policy — names no set
    and does not make a pool ragged: it is a floor on the same scale, not a mean over other dimensions.
    """

    #: Every dimension any pooled composite was meaned over, sorted.
    dimensions: list[str]
    #: The distinct non-empty dimension sets the pooled composites were meaned over, sorted.
    bases: list[list[str]]
    #: True when the pool's members were meaned over more than one dimension set.
    ragged: bool

    def disclosure(self) -> str | None:
        """The sentence a ragged pool carries where its number is shown, or None when the bases agree."""
        if not self.ragged:
            return None
        sets = " | ".join("{" + ", ".join(basis) + "}" for basis in self.bases)
        return (
            f"ragged composite: pooled over {len(self.bases)} different dimension sets ({sets}), so the mean "
            "averages different questions and is not one measurement"
        )


def pool_composite_bases(bases: Iterable[Sequence[str] | None]) -> CompositeBasis | None:
    """The basis of a composite pooled from members with these bases — the one reading every pooled surface uses.

    :param bases: Each pooled member's basis (:func:`composite_basis`, or
        :attr:`~threetears.evals.analysis.reporting.ScoreRecord.dimension_basis` on a composite row); None
        for a member with no composite, which pooled nothing.
    :return: The pooled basis, or None when no member carried a composite.
    """
    present = [tuple(basis) for basis in bases if basis is not None]
    if not present:
        return None
    distinct = sorted({basis for basis in present if basis})
    return CompositeBasis(
        dimensions=sorted({dim for basis in distinct for dim in basis}),
        bases=[list(basis) for basis in distinct],
        ragged=len(distinct) > 1,
    )


@dataclass(frozen=True, slots=True)
class FailedCheck:
    """One check a trial failed.

    :ivar measure: The measure the check is read under: a goal check's minted measure
        (:func:`~threetears.evals.kernel.metrics.goal_check_measure`), the label, or the check measure itself.
    :ivar expression: What it evaluates, as written: the goal check's expression, ``match == expected label``, or the
        side a check measure fell on, ``top_up_never is True``.
    """

    measure: str
    expression: str


def failed_checks(result: ResultView, catalog: Mapping[str, MetricDescriptor]) -> list[FailedCheck]:
    """Every check a trial failed: each goal check, then a wrong label, then each check measure on its wrong side.

    The one list of what a trial must pass beside its judged dimensions. pass^k (:func:`compute_pass_hat_k`,
    :func:`pool_pass_hat_k`) and a report's census of trials both read it, so a check that fails a trial in one fails
    it in the other. A check measure is one its descriptor calls a check
    (:attr:`~threetears.evals.kernel.metrics.MetricDescriptor.is_check`): a boolean with a better end, or a scorer
    graded 0 or 1. A measure with no better end, a numeric one that is no pass/fail scorer, one the catalog does not
    describe, and a check-shaped measure no code graded (which ``is_check`` reads as no check) fail nothing. The label (:data:`~threetears.evals.kernel.metrics.MATCH_MEASURE`) fails on False
    whatever the catalog holds, since an answer that is not the expected one is wrong in every host.

    :param result: The trial.
    :param catalog: Each measure the trial carries, described as its host declares it
        (:func:`measure_catalog_of`, or a report's own catalog, which describes them the same way).
    :return: The checks it failed, in that order, the measures by name.
    """
    failed = [
        FailedCheck(measure=goal_check_measure(check.expression), expression=check.expression)
        for check in result.goal_state_outcomes
        if not check.passed
    ]
    for name, value in sorted(result.host_measures.items()):
        if name == MATCH_MEASURE:
            if value is False:
                failed.append(FailedCheck(measure=name, expression=f"{name} == expected label"))
            continue
        descriptor = catalog.get(name)
        if descriptor is not None and descriptor.check_failed(value):
            # A pass/fail scorer lands 0 or 1: named by the side it fell on, as a boolean's is.
            fell = value if isinstance(value, bool) else not descriptor.higher_is_better
            failed.append(FailedCheck(measure=name, expression=f"{name} is {fell}"))
    return failed


def measure_catalog_of(results: Iterable[ResultView], measures: MeasureRegistry | None) -> dict[str, MetricDescriptor]:
    """Each measure the results carry, described as the host declares it: the catalog :func:`failed_checks` reads.

    Described by :func:`~threetears.evals.kernel.metrics.describe_reported_measure`, as a report's measure catalog
    describes the same names, so pass^k read beside a report holds a trial to the checks the report's census does.

    :param results: The results whose carried measures (``host_measures``) are described.
    :param measures: The host's measure registry; None where no host is in reach, so only the engine's own measures
        (the label among them) are described, and a host's check is described as a measure the engine does not know,
        which fails nothing.
    :return: Descriptors keyed by measure name.
    """
    registry = measures if measures is not None else MeasureRegistry(())
    names = sorted({name for result in results for name in result.host_measures})
    return {name: describe_reported_measure(name, registry) for name in names}


#: One thing a trial can be read on, as a comparison names it: a measure by its key (a goal check's is
#: :func:`~threetears.evals.kernel.metrics.goal_check_measure`), or a judged dimension by its name.
type CaseReading = tuple[Literal["measure", "judged"], str]


@dataclass(frozen=True, slots=True)
class PassStandard:
    """What a trial is held to: the one statement of it every reader of "did this trial pass" is given.

    :ivar threshold: The 1-5 level a judged dimension must reach (a pass/fail dimension's bar is its own pass).
    :ivar catalog: Each measure the trials carry, described as the host declares it (:func:`measure_catalog_of`, or a
        report's own catalog), which says which measures are checks.
    :ivar pass_checks: The checks a pass is made of, named as the aspect's design declares them
        (:attr:`~threetears.evals.kernel.declaration.AspectDesign.pass_checks`): a goal check by its verbatim text, a
        check measure by its key, a judged dimension by its name. Every other check is read on its own and decides no
        trial. Empty = none declared, and a pass holds every check a trial was graded on, a check measure declared a
        guardrail with them.
    :ivar case_checks: Which of ``pass_checks`` apply to each case, over every trial the aspect holds of any arm
        (:func:`case_pass_checks`, the one place that decides it). Read off one arm's trials it would be another
        answer, so :func:`trial_verdict` refuses a trial of a case it does not hold.
    :ivar case_readings: What each case was read on, checks, scores and all, over the same trials
        (:func:`case_readings`): what says a trial was not read on something that applies to its case
        (:func:`unread_readings`). No pass reads it. Empty where the reader holds no comparison to it.
    """

    threshold: int
    catalog: Mapping[str, MetricDescriptor]
    pass_checks: frozenset[str] = frozenset()
    case_checks: Mapping[str, frozenset[str]] = field(default_factory=dict)
    case_readings: Mapping[str, frozenset[CaseReading]] = field(default_factory=dict)

    def holds(self, name: str) -> bool:
        """Whether a check can fail a trial under this standard, by the name it is read under.

        :param name: A check's measure key (a goal check's is
            :func:`~threetears.evals.kernel.metrics.goal_check_measure`), or a judged dimension's name.
        :return: True where no pass checks are declared, or ``name`` is one of them.
        """
        return not self.pass_checks or (goal_check_of(name) or name) in self.pass_checks


def case_pass_checks(
    results: Iterable[ResultView], *, catalog: Mapping[str, MetricDescriptor], pass_checks: Collection[str]
) -> dict[str, frozenset[str]]:
    """Which of the checks an aspect declares its pass is made of apply to each of its cases: those any trial of the
    case, on any arm, was read on. A check no trial of a case was read on is not about that case (a check may be about
    some cases only), and a trial there loses nothing by it.

    :param results: Every trial the aspect reads, of every arm and set-up.
    :param catalog: Each measure they carry, described as the host declares it (:func:`measure_catalog_of`).
    :param pass_checks: The declared checks (:attr:`PassStandard.pass_checks`).
    :return: Each case's checks, by its id, empty where none applies; empty where no pass checks are declared.
    """
    if not pass_checks:
        return {}
    standard = PassStandard(threshold=0, catalog=catalog, pass_checks=frozenset(pass_checks))
    cases: dict[str, set[str]] = {}
    for result in results:
        cases.setdefault(result.test_case_id, set()).update(_checks_read(_graded_on(result, standard)))
    return {case: frozenset(names) for case, names in cases.items()}


def _read_on(result: ResultView) -> set[CaseReading]:
    """What a trial's own graders read it on: its goal checks, its host's measures, and the dimensions its judge scored.
    A label's match is read as its accuracy, the reading a comparison holds of it."""
    read: set[CaseReading] = {("measure", goal_check_measure(check.expression)) for check in result.goal_state_outcomes}
    read.update(("measure", name) for name in result.host_measures)
    if MATCH_MEASURE in result.host_measures:
        read.add(("measure", ACCURACY_MEASURE))
    read.update(("judged", score.dim) for score in result.rubric_scores)
    return read


def case_readings(results: Iterable[ResultView]) -> dict[str, frozenset[CaseReading]]:
    """What each case was read on by any trial of it, on any arm, as :func:`case_pass_checks` decides it for the checks a
    pass is made of: a reading applies to a case where some trial of the case holds it.

    A case every try of which failed on every arm holds next to nothing here. Between two arms that is right, since such
    a case favours neither. A bar reads one arm alone, so it adds its own reading to those cases
    (:func:`~threetears.evals.analysis.bundle.bars.bar_adjudications`).

    :param results: Every trial the aspect reads, of every arm and set-up.
    :return: Each case's readings, by its id.
    """
    cases: dict[str, set[CaseReading]] = {}
    for result in results:
        cases.setdefault(result.test_case_id, set()).update(_read_on(result))
    return {case: frozenset(names) for case, names in cases.items()}


def unread_readings(result: ResultView, applying: Mapping[str, frozenset[CaseReading]]) -> set[CaseReading]:
    """What a trial was not read on, though it applies: a dimension its judge could not tell on, and whatever else its
    case was read on elsewhere that it holds no reading of (a check nothing recorded, a score its judge was never asked
    for, anything its candidate failed before it could be read).

    The one statement of it for every reading but the pass, whose own is :attr:`TrialVerdict.unknown`. The trial would
    have read one way or the other and nothing says which, so a claim about the reading is read with it at each end. A
    measure that declares no range has no ends: it is read without the trial, and where the side a claim would favour
    failed it, the claim is not made.

    **A trial its candidate failed is one on each reading it holds nothing of.** Only the pass, and the goal checks the
    runner fills in as failed, count a failure by themselves; left out of the rest, a version that fails on the cases it
    would have got wrong is read on its right answers alone. A reading the failed trial does hold is read, and counts as
    it does everywhere (:func:`~threetears.evals.kernel.result_condition.counted_score`,
    :func:`~threetears.evals.kernel.result_condition.counted_goal_verdicts`). A trial the rig lost whole says nothing of
    its arm, so it is none.

    :param result: The trial.
    :param applying: What each case was read on (:func:`case_readings`), with a bar's own reading on the cases no arm
        answered where a bar asks.
    :return: The readings, empty for a trial read on everything that applies.
    """
    if classify_result(result) is ResultOutcome.INFRA_EXCLUDE:
        return set()
    lacking = applying.get(result.test_case_id, frozenset()) - _read_on(result)
    return {*lacking, *(("judged", dim) for dim in result.judge_cannot_tell)}


@dataclass(frozen=True, slots=True)
class TrialVerdict:
    """How one trial ended under a :class:`PassStandard`, and what decided it.

    :ivar state: ``passed``, ``failed`` (counted against the candidate) or ``lost`` (undecided, counted nowhere).
    :ivar cause: Why it failed (the candidate's own failure, else ``check``, else ``judged``) or was lost (its
        :data:`~threetears.evals.kernel.result_condition.ExclusionCause`); None where it passed.
    :ivar failed_checks: The checks of the standard it failed. Empty on a lost trial, which nothing decided.
    :ivar below_bar: The judged dimensions of the standard it scored under the bar, by name. Empty on a lost trial.
    :ivar graded_on: What of the standard graded it, by the name each is read under, whatever each read.
    :ivar asked: Whether nothing of the standard graded it though it was held to something: a judge was asked and
        scored nothing, or, under declared pass checks, its candidate failed before any could be read.
    """

    state: Literal["passed", "failed", "lost"]
    cause: CandidateFailureCause | ExclusionCause | Literal["check", "judged"] | None
    failed_checks: tuple[FailedCheck, ...]
    below_bar: tuple[str, ...]
    graded_on: tuple[str, ...]
    asked: bool

    @property
    def no_criterion(self) -> bool:
        """Whether the trial had nothing to pass: nothing of the standard graded it, and it was asked nothing."""
        return not self.graded_on and not self.asked

    @property
    def unknown(self) -> bool:
        """Whether the candidate answered and a part of its pass went unread: a declared check nothing recorded, or
        judging the judge could not give or was never asked for. It either passed or failed, and nothing says which, so
        a claim of direction is read with it both ways. A trial the rig lost whole is not one."""
        return self.state == "lost" and (self.cause == "pass_unread" or self.cause in _JUDGING_ONLY)


def trial_verdict(result: ResultView, standard: PassStandard) -> TrialVerdict:
    """Whether one trial passed, and why: the rule pass^k and a report's census both read
    (``analysis.bundle.trials.read_trial``).

    A trial passes when its candidate answered and it failed nothing the standard holds: no check
    (:func:`failed_checks`), no capability dimension under the bar. A boundary dimension is a guardrail, decided on its
    own, and takes no part (:func:`capability_scores`).

    - **A candidate failure fails**, whatever its cause and whatever the standard names
      (:func:`~threetears.evals.kernel.result_condition.candidate_failure_cause`, the one place that names why a result
      is one). A judge otherwise scores a failed transcript as a clean pass.
    - **A fault of the setup loses the trial**, a judge that broke included, whatever its scores say
      (:func:`~threetears.evals.kernel.result_condition.trial_exclusion`).
    - **Judging the standard needs and lacks loses it too** (the judge could not tell, or the cost cap kept it from
      being asked), unless a failed check or a dimension under the bar has already decided it: no answer could rescue
      it, and dropping it would raise the pass rate by exactly the trials it failed. Judging outside the declared pass
      checks is not needed, so its absence loses nothing.
    - **An answered trial missing a declared pass check that applies to its case is lost** (``pass_unread``;
      :attr:`PassStandard.case_checks`), unless a check it was read on failed it. A pass needs every declared check
      that applies, so a trial that failed one has failed, whatever else went unread: that is a fact. One that failed
      none and lacks one is unknown, as is one none of them was read on. Keeping the failures and not the unknowns
      favours the arm that was read more, so no claim of direction rests on the graded trials alone: each is read with
      every unknown trial passed and with every one failed
      (:func:`~threetears.evals.analysis.bundle.comparisons.multiple_comparisons`). A judged dimension missing for want
      of judging is the rule above's.

    :param result: The trial.
    :param standard: What it is held to.
    :return: How it ended.
    :raises ValueError: The standard declares pass checks and was not read over the trial's case.
    """
    graded_on = _graded_on(result, standard)
    failure = candidate_failure_cause(result)
    asked = not graded_on and (failure is not None if standard.pass_checks else _judge_was_asked(result))
    failed = tuple(check for check in failed_checks(result, standard.catalog) if standard.holds(check.measure))
    below = tuple(
        score.dim
        for score in capability_scores(result)
        if standard.holds(score.dim) and not score.clears(standard.threshold)
    )
    decided: Literal["check", "judged"] | None = "check" if failed else "judged" if below else None
    exclusion = trial_exclusion(result)
    unjudged = _unjudged(result, exclusion, graded_on, standard)
    if exclusion in _JUDGING_ONLY and (decided is not None or (standard.pass_checks and not unjudged)):
        exclusion = None
    if standard.pass_checks and exclusion is None and failure is None and decided is None:
        if not graded_on or _applying(result, standard) - _checks_read(graded_on) - unjudged:
            exclusion = "pass_unread"
    if exclusion is not None:
        return TrialVerdict("lost", exclusion, failed_checks=(), below_bar=(), graded_on=graded_on, asked=asked)
    cause = failure or decided
    return TrialVerdict(
        "passed" if cause is None else "failed",
        cause,
        failed_checks=failed,
        below_bar=below,
        graded_on=graded_on,
        asked=asked,
    )


def outside_checks(result: ResultView, standard: PassStandard) -> dict[str, bool]:
    """Whether a trial held each check that graded it and that the declared pass leaves out, by the name it is read under.

    Each reads as every rate of it does: a trial the setup broke says nothing of any, and one its candidate failed to
    answer holds none of its goal checks and scores each judged dimension at its floor
    (:func:`~threetears.evals.kernel.result_condition.counted_goal_verdicts`,
    :func:`~threetears.evals.kernel.result_condition.counted_score`). A guardrail is left out: it is held or breached
    on its own, against the control.

    :param result: The trial.
    :param standard: What a pass is made of.
    :return: Each such check and whether the trial held it; empty where no pass checks are declared, which leave none out.
    """
    goals = counted_goal_verdicts(result) if standard.pass_checks else None
    if goals is None:
        return {}
    held = {goal_check_measure(check.expression): passed for check, passed in goals}
    missed = {check.measure for check in failed_checks(result, standard.catalog)}
    for name in _graded_on(result, PassStandard(threshold=standard.threshold, catalog=standard.catalog)):
        descriptor = standard.catalog.get(name)
        if name in result.host_measures and not (descriptor is not None and descriptor.guardrail):
            held[name] = name not in missed
    for score in capability_scores(result):
        counted = counted_score(result, score)
        if counted is not None:
            held[score.dim] = counted == score.score and score.clears(standard.threshold)
    return {name: passed for name, passed in held.items() if not standard.holds(name)}


def _checks_read(graded_on: Iterable[str]) -> frozenset[str]:
    """The checks of :attr:`TrialVerdict.graded_on`, by the names a design declares them under."""
    return frozenset(goal_check_of(name) or name for name in graded_on)


def _applying(result: ResultView, standard: PassStandard) -> frozenset[str]:
    """The declared pass checks that apply to a trial's case.

    :raises ValueError: The standard was not read over the case.
    """
    if result.test_case_id not in standard.case_checks:
        raise ValueError(
            f"which pass checks apply to case {result.test_case_id!r} is not known: read them over every arm's trials "
            "(case_pass_checks) and hand them on"
        )
    return standard.case_checks[result.test_case_id]


def _graded_on(result: ResultView, standard: PassStandard) -> tuple[str, ...]:
    """What of ``standard`` graded the trial, by the name each is read under: its goal checks, then its label and check
    measures by name, then its scored capability dimensions."""
    goals = [goal_check_measure(check.expression) for check in result.goal_state_outcomes]
    measures = [
        name
        for name in sorted(result.host_measures)
        if name == MATCH_MEASURE or ((descriptor := standard.catalog.get(name)) is not None and descriptor.is_check)
    ]
    dims = [score.dim for score in capability_scores(result)]
    return tuple(name for name in (*goals, *measures, *dims) if standard.holds(name))


def _capability_cannot_tell(result: ResultView) -> set[str]:
    """The judged dimensions the judge answered it could not tell on, the guardrails left out."""
    return set(result.judge_cannot_tell) - set(result.judge_cannot_tell_boundary)


def _judge_was_asked(result: ResultView) -> bool:
    """Whether the trial was held to a judge, scored or not: its run pinned one, or one answered it could not tell."""
    return bool(_capability_cannot_tell(result)) or result.judge_model is not None


def _unjudged(
    result: ResultView, exclusion: ExclusionCause | None, graded_on: Sequence[str], standard: PassStandard
) -> frozenset[str]:
    """The declared pass checks a trial lacks for want of judging (``exclusion``, where it is one of
    :data:`_JUDGING_ONLY`): the dimensions among them the judge could not tell on, or, where the cost cap kept the judge
    from being asked, each it carries no reading of that no code grades. None where no pass checks are declared."""
    if exclusion == "cost_cap":
        unread = standard.pass_checks - _checks_read(graded_on)
        return frozenset(
            name for name in unread if name not in standard.catalog and goal_check_measure(name) not in standard.catalog
        )
    return standard.pass_checks & _capability_cannot_tell(result) if exclusion == "judge_cannot_tell" else frozenset()


#: The exclusions that leave only a trial's judging unread — the judge could not tell, or the cost cap kept it from
#: being asked — so a failed check or a sub-bar dim still decides the trial.
_JUDGING_ONLY: frozenset[ExclusionCause | None] = frozenset({"judge_cannot_tell", "cost_cap"})


class PassHatPoint(TypedDict):
    """One point of the pass^k curve: the estimate at one depth, and how many cases it rests on."""

    #: The depth: the number of attempts that must ALL pass.
    k: int
    #: The mean, over the cases measured at least ``k`` times, of each case's unbiased
    #: ``C(c, k) / C(n, k)``. ``None`` when no case was measured that deep — nothing was
    #: measured at this depth, which is not a rate of zero.
    pass_hat_k: float | None
    #: The cases this point averages over: those with at least ``k`` scored attempts.
    n_cases: int


def _case_pass_hat_k(n: int, c: int, k: int) -> float:
    """The unbiased per-case estimate of pass^k from ``c`` passes in ``n >= k`` scored attempts.

    ``C(c, k) / C(n, k)`` is the share of the ``k``-subsets of the case's attempts in which every
    attempt passed (Yao et al. 2024, τ-bench). Its expectation over the case's attempts is ``p^k``
    for a case that passes each attempt with probability ``p``, whatever ``n`` is — which is what
    lets cases measured to different depths be averaged without the shallow ones flattering the
    mean, and lets extra attempts sharpen the estimate instead of making it harder to clear.
    """
    return math.comb(c, k) / math.comb(n, k)


def _pass_hat_k_curve(attempts_by_case: Iterable[Sequence[bool]]) -> list[PassHatPoint]:
    """The pass^1..pass^K curve over every case's scored attempts, ``K`` the deepest case's count.

    Each point averages only the cases measured at least ``k`` times: the estimator is undefined
    below that depth, and a case cannot stand in for a depth it was not measured at. pass^1 is
    therefore the per-case pass rate averaged over cases.
    """
    cases = [(len(attempts), sum(attempts)) for attempts in attempts_by_case if attempts]
    deepest = max((n for n, _ in cases), default=0)
    curve: list[PassHatPoint] = []
    for k in range(1, deepest + 1):
        estimates = [_case_pass_hat_k(n, c, k) for n, c in cases if n >= k]
        curve.append(
            {
                "k": k,
                "pass_hat_k": math.fsum(estimates) / len(estimates) if estimates else None,
                "n_cases": len(estimates),
            }
        )
    return curve


def pass_hat_k_at(curve: Sequence[PassHatPoint], k: int) -> PassHatPoint:
    """Read one depth off a pass^k curve, as an unmeasured point when the curve never reached it.

    :param curve: A curve from :func:`compute_pass_hat_k` or :func:`pool_pass_hat_k`.
    :param k: The depth wanted, at least 1.
    :return: The curve's point at ``k``, or ``{"k": k, "pass_hat_k": None, "n_cases": 0}`` when no
        case was measured that deep.
    :raises ValueError: ``k`` is below 1, where pass^k has no meaning.
    """
    if k < 1:
        raise ValueError(f"pass^k needs k >= 1, got {k}")
    for point in curve:
        if point["k"] == k:
            return point
    return {"k": k, "pass_hat_k": None, "n_cases": 0}


#: Why a pass^k has no value when every attempt behind it had nothing to pass (#688).
NO_PASS_CRITERION_REASON = (
    "no attempt carried a pass criterion — no goal-state check, no label, no declared check and no judge — so there is "
    "nothing for pass^k to conjoin: it is unmeasured, not 0; read the arm's own measures instead"
)

#: The same where the aspect declares its pass checks: its attempts may hold other checks, which are no part of a pass.
_NO_PASS_CHECK_READ_REASON = (
    "no attempt carried a reading of every check the aspect's pass is made of, so there is nothing for pass^k to "
    "conjoin: it is unmeasured, not 0; read the arm's own measures instead"
)


def _trial_pass(result: ResultView, standard: PassStandard, *, unknown: bool | None = None) -> tuple[bool | None, bool]:
    """Whether one attempt passed (:func:`trial_verdict`), ``None`` when pass^k leaves it out, and whether it left
    because a judge could not tell.

    A lost attempt counts toward no case's depth, so a case whose every attempt is lost vanishes from the denominator.
    An attempt with nothing to pass is left out too: unmeasured, never a fail (#688), counted by
    :func:`_no_criterion_count`. One a judge was asked about and nothing graded is no pass: an empty slot read as one
    would inflate pass^k to 100%.

    :param unknown: What an attempt whose pass is unknown (:attr:`TrialVerdict.unknown`) counts as; None leaves it out.
    """
    verdict = trial_verdict(result, standard)
    if verdict.state == "lost":
        return unknown if verdict.unknown else None, verdict.cause == "judge_cannot_tell"
    if verdict.no_criterion:
        return None, False
    return verdict.state == "passed" and bool(verdict.graded_on), False


def _no_criterion_count(results: Iterable[ResultView], standard: PassStandard) -> int:
    """The attempts pass^k leaves out because they had nothing to pass (:attr:`TrialVerdict.no_criterion`).

    Only those it would otherwise have read: an attempt left out for a fault or a judge's can't-tell is counted
    there, not here. One missing a declared pass check is lost for that alone, so it is counted here.
    """
    verdicts = (trial_verdict(result, standard) for result in results)
    return sum(
        1
        for verdict in verdicts
        if verdict.cause == "pass_unread" or (verdict.no_criterion and verdict.state != "lost")
    )


def _pass_hat_k_entry(
    attempts_by_case: Mapping[Any, list[bool]],
    *,
    k: int,
    n_cannot_tell: int,
    n_no_criterion: int = 0,
    no_criterion_reason: str = NO_PASS_CRITERION_REASON,
) -> dict[str, Any]:
    """The one row shape both pass^k producers return, so the two cannot describe a pool differently."""
    curve = _pass_hat_k_curve(attempts_by_case.values())
    headline = pass_hat_k_at(curve, k)
    scored = any(attempts_by_case.values())
    n_test_cases = sum(1 for attempts in attempts_by_case.values() if attempts)
    return {
        "pass_hat_k": headline["pass_hat_k"],
        "k": k,
        "n_cases_at_k": headline["n_cases"],
        # The scored cases the headline leaves out for being measured fewer than k times: counted, so a shallow case
        # is never dropped unsaid.
        "n_cases_short_of_k": n_test_cases - headline["n_cases"],
        "pass_hat_k_curve": curve,
        # Counts stay counts: zero scored cases is a true zero, and the rate beside it is None.
        "n_test_cases": n_test_cases,
        # Iterations left out because the judge could not tell on a rubric dim — the one exclusion
        # that is not a fault, so it is counted on its own rather than vanishing.
        "n_cannot_tell_excluded": n_cannot_tell,
        # Attempts with nothing for pass^k to conjoin — no check, no label, no judge (#688): left out, never failed.
        "n_no_criterion_excluded": n_no_criterion,
        # Why pass^k has no value at all, where the reason is that nothing had a criterion; None otherwise.
        "pass_hat_k_unmeasured_reason": no_criterion_reason if n_no_criterion and not scored else None,
    }


def compute_pass_hat_k(
    results: Sequence[ResultView],
    *,
    catalog: Mapping[str, MetricDescriptor],
    rubric_threshold: int = 3,
    k: int | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Estimate pass^k per ``(model, eval_run_id)`` — the chance that k attempts at a case ALL pass.

    A result *passes* when it failed no check (:func:`failed_checks`: a goal-state check, the label, or a check
    measure the host declares, such as a directed boolean) AND every capability ``rubric_scores`` entry clears the
    bar: at or above ``rubric_threshold`` on a 1–5 dimension, a pass on a pass/fail one. A boundary dimension is a
    guardrail and is not part of pass^k (:func:`capability_scores`).

    **pass^k, not pass@k.** pass@k (Chen et al. 2021) is the chance that AT LEAST ONE of k attempts
    passes; pass^k (Yao et al. 2024, τ-bench) is the chance that ALL k do — the opposite end, and
    the one a reliability claim needs. The field is ``pass_hat_k`` so it cannot be read as the other.

    **The estimator is unbiased at any depth.** Per case with ``n`` scored attempts and ``c``
    passes, pass^k is ``C(c, k) / C(n, k)``, defined only where ``n >= k``; the reported value is the
    mean over the cases that qualify. A run stopped part-way (cells execute in a per-run shuffled
    order, so it leaves an arbitrary subset of its matrix) therefore leaves its shallow cases out
    of the deep points rather than letting "passed its one attempt" stand in for "passed all
    three". The full curve pass^1..pass^K travels with the headline, each point carrying the cases
    it was computed over; pass^1 is the per-case pass rate averaged over cases.

    One run is one arm (one variant under one measurement context), so grouping by run never
    pools two configurations. Repeats across RUNS of one configuration are pooled by
    :func:`pool_pass_hat_k`, which is what a cross-run surface calls.

    :param results: The results to score.
    :param catalog: Each measure the results carry, described as the host declares it (:func:`measure_catalog_of`):
        which of them are checks an attempt must pass. Required, since a check left out of it passes every attempt.
    :param rubric_threshold: The 1–5 score a rubric dimension must reach to pass.
    :param k: The depth of the headline ``pass_hat_k``. ``None`` takes each group's deepest
        ``k_iteration`` attempted — the run's planned k on a run that finished its matrix.
    :return: ``{(model, eval_run_id): {"pass_hat_k": float | None, "k": int, "n_cases_at_k": int,
        "n_cases_short_of_k": int, "pass_hat_k_curve": [{"k", "pass_hat_k", "n_cases"}, ...], "n_test_cases": int,
        "n_cannot_tell_excluded": int, "n_no_criterion_excluded": int,
        "pass_hat_k_unmeasured_reason": str | None}}``.

        An attempt with nothing to conjoin — no goal-state check, no label, no declared check and no judge
        (:attr:`TrialVerdict.no_criterion`) — is left out and counted in ``n_no_criterion_excluded``, never read as a fail
        (#688); where no attempt had one, ``pass_hat_k`` is None and ``pass_hat_k_unmeasured_reason`` says why.

        ``pass_hat_k`` is the curve's value at ``k`` and ``n_cases_at_k`` the cases it averages:
        ``None`` and 0 when no case was scored that deep — nothing was measured there, which is
        not a pass rate of zero. ``n_cases_short_of_k`` counts the scored cases left out for being
        measured fewer than ``k`` times, so ``n_cases_at_k + n_cases_short_of_k == n_test_cases``. The curve runs
        from 1 to the deepest scored case and is empty when nothing was scored. ``n_test_cases`` counts the cases
        with at least one scored attempt. A ``(model, run)`` whose every result was excluded still appears, with
        zero cases, rather than vanishing.

        The default ``k`` counts infra-excluded attempts, so it is the deepest iteration
        *attempted*, and it is per ``(model, run)``: pooling the run's models would let one
        model's deeper cells set the depth for a model that never got past its first.
    :raises ValueError: ``k`` is below 1.
    """
    if k is not None and k < 1:
        raise ValueError(f"pass^k needs k >= 1, got {k}")
    standard = PassStandard(threshold=rubric_threshold, catalog=catalog)
    attempts: dict[tuple[str, str], dict[Hashable, list[bool]]] = {}
    cannot_tell: dict[tuple[str, str], int] = {}
    k_observed: dict[tuple[str, str], int] = {}
    for r in results:
        group = (r.model, r.eval_run_id)
        # Registered before the exclusion check, so a group with only infra failures still
        # reports — as nothing measured, not as absent.
        cases = attempts.setdefault(group, {})
        k_observed[group] = max(k_observed.get(group, 0), r.k_iteration)
        passed, was_cannot_tell = _trial_pass(r, standard)
        if was_cannot_tell:
            cannot_tell[group] = cannot_tell.get(group, 0) + 1
        if passed is None:
            continue
        cases.setdefault(r.test_case_id, []).append(passed)

    no_criterion: dict[tuple[str, str], int] = {}
    for r in results:
        group = (r.model, r.eval_run_id)
        no_criterion[group] = no_criterion.get(group, 0) + _no_criterion_count([r], standard)
    return {
        group: _pass_hat_k_entry(
            cases,
            k=k if k is not None else k_observed.get(group, 1),
            n_cannot_tell=cannot_tell.get(group, 0),
            n_no_criterion=no_criterion.get(group, 0),
        )
        for group, cases in attempts.items()
    }


#: Why a pass^k cell is not another (:func:`pass_hat_k_cell_reason`), or why a cell of one run pools with nothing
#: (:func:`pass_hat_k_cell_alone`). ``no_recorded_context``: a run its host assembled without the launch, so nothing
#: records what it held fixed. ``changed_context``: its measurement context resolved to another key (another judge,
#: cassette, seeded world, tool bound, subject state, world or apparatus setting), its apparatus provenance differs,
#: it was stamped under another identity version nothing re-derived, or its context could not be re-derived at all.
#: ``no_recorded_template``: it froze no digest of what its template measures, so nothing says which revision of the
#: template it ran. ``other_template``: it ran another template, or the same template edited in what it measures
#: (another ``template_digest``). ``no_recorded_served_model``: a response to one of its candidate calls named no
#: model, so nothing says which model answered. ``other_served_model``: the provider's responses named another model
#: as having answered its candidate calls. ``no_recorded_measure_definitions``: its results hold a host measure and
#: it recorded no definition digest of its host's measures (stored before runs recorded them, or assembled without a
#: launch), so nothing says which definition its values were read under. ``other_measure_definition``: its host defined one of its measures otherwise
#: when its values were read (another ``measure_definitions``).
UnpooledReason = Literal[
    "changed_context",
    "no_recorded_template",
    "other_template",
    "no_recorded_measure_definitions",
    "other_measure_definition",
    "no_recorded_served_model",
    "other_served_model",
    "no_recorded_context",
]


@dataclass(frozen=True, slots=True)
class PassHatKCell:
    """The configuration a run's attempts at a case are repeats of, for pooling pass^k across runs.

    A cell is a variant under one measurement context, one template revision, one definition of each host measure,
    one apparatus provenance and one set of models that answered. Neither ``k_runs`` nor the case set is part of it: how many repeats were taken, and over
    which cases, is how much was sampled under one condition, so two runs of one cell are more samples of it whatever
    cases each covered and whenever each ran, and their attempts at a case pool. Built by :func:`pass_hat_k_cell`;
    two runs whose records are equal pool.

    A run that leaves part of its cell unrecorded (no context, no template digest, no measure definitions for the host
    measures its results hold, a candidate call whose response named no model), or whose re-measure began and did not
    finish, or whose cells were graded under two definitions of a claim criterion (re-graded in part), or whose
    context cannot be re-derived is a cell of its own, keyed by its run id: a silence is never evidence of a match. A
    run whose candidate made no model call recorded that, and pools on its other fields.

    :ivar recorded: Whether the run recorded a measurement context. ``False`` is a cell of that one run.
    :ivar unresolved: Why the run's context could not be re-derived at this build's identity version, its re-measure
        is unfinished or its claim criteria were graded under two definitions, on a cell of that one run; ``None``
        otherwise.
    :ivar run_id: The run, on a cell of one run (:func:`pass_hat_k_cell_alone` says why); ``None`` otherwise.
    :ivar template_id: The run's template, ``None`` for an ad-hoc run.
    :ivar template_digest: What the template measured when the run launched (``EvalRun.template_digest``). ``None``
        where the run froze none, on a cell of that one run.
    :ivar measure_definitions: The digest of the definitions the run's values were read under
        (:func:`definitions_level`): its recorded measure definitions (``EvalRun.measure_definitions``: each host
        measure's definition when the run's values were read, a re-measure's or a host's attestation included),
        composed with the cuts its cells were counted under and the definitions its claim criteria were graded under.
        ``None`` where the run recorded none or an empty map and none of its cells was cut or held a claim criterion,
        as the context key leaves both out. Its own
        field beside the context key, which composes the same
        map: read without a host, a re-measured run's stamped key is the one its launch wrote, and this is what then
        keeps it out of the cell of the definitions it was launched under.
    :ivar context_key: The run's context key, resolved at this build's identity version where a host was given.
    :ivar identity_version: The version ``context_key`` is read at.
    :ivar apparatus_provenance: ``commissioned`` or ``witnessed``.
    :ivar served: The models the provider's responses named for the run's candidate calls, sorted. Empty where its
        candidate made no model call.
    :ivar served_unrecorded: A response to one of its candidate calls named no model, on a cell of that one run.
    :ivar definitions_unrecorded: The run's results hold a host measure and the run recorded no measure definitions,
        on a cell of that one run. A run that recorded none and whose results hold no host measure has no value a
        definition could have moved: it pools as it always did.
    """

    recorded: bool
    unresolved: str | None = None
    run_id: str | None = None
    template_id: str | None = None
    template_digest: str | None = None
    measure_definitions: str | None = None
    context_key: str | None = None
    identity_version: int | None = None
    apparatus_provenance: str | None = None
    served: tuple[str, ...] = ()
    served_unrecorded: bool = False
    definitions_unrecorded: bool = False


#: The reason two cells that each pool are two, by the field of :class:`PassHatKCell` they differ in first.
_REASON_OF_CELL_FIELD: dict[str, UnpooledReason] = {
    "template_id": "other_template",
    "template_digest": "other_template",
    "measure_definitions": "other_measure_definition",
    "context_key": "changed_context",
    "identity_version": "changed_context",
    "apparatus_provenance": "changed_context",
    "served": "other_served_model",
}

#: The fields of :class:`PassHatKCell` that mark a cell of one run, which :func:`pass_hat_k_cell_alone` reads: never
#: compared between two cells that each pool.
_ALONE_CELL_FIELDS: frozenset[str] = frozenset(
    {"recorded", "unresolved", "run_id", "served_unrecorded", "definitions_unrecorded"}
)


def _cell_field_reasons() -> tuple[tuple[str, UnpooledReason], ...]:
    """The fields two cells that each pool can differ in, in the cell's own order, which is the reading order, each
    with its reason.

    Read off the cell's fields, so the reading order is the cell's, and a field the cell gains that is neither given a
    reason nor named as marking a cell of one run fails the import of this module, before any two runs can be split
    on it with no reason to give.

    :return: ``(field, reason)`` for every field of the cell but :data:`_ALONE_CELL_FIELDS`.
    :raises TypeError: A field of the cell is neither, a field is both, or a reason or a mark names no field of it.
    """
    fields = [field.name for field in dataclasses.fields(PassHatKCell)]
    named = set(_REASON_OF_CELL_FIELD) | _ALONE_CELL_FIELDS
    if set(fields) != named or set(_REASON_OF_CELL_FIELD) & _ALONE_CELL_FIELDS:
        raise TypeError(
            f"PassHatKCell's fields and their reasons disagree: neither a reason nor a mark for "
            f"{sorted(set(fields) - named)}, named but no field {sorted(named - set(fields))}, both "
            f"{sorted(set(_REASON_OF_CELL_FIELD) & _ALONE_CELL_FIELDS)}"
        )
    return tuple((name, _REASON_OF_CELL_FIELD[name]) for name in fields if name not in _ALONE_CELL_FIELDS)


#: The fields two cells that each pool can differ in, in the order :func:`pass_hat_k_cell_reason` reads them, and the
#: reason two cells differing first in it are two.
_CELL_FIELD_REASONS: tuple[tuple[str, UnpooledReason], ...] = _cell_field_reasons()


#: The cuts a run's cells were counted under (:func:`claim_cuts`): ``None`` among them for a cell holding a claim tally
#: stored before its cut was recorded.
ClaimCuts = Collection[str | None]


def _cut_order(cut: str | None) -> tuple[bool, str]:
    """One order for a run's cuts, the unrecorded one first: what a digest and a shown coordinate both list them in."""
    return (cut is not None, cut or "")


def ordered_cuts(cuts: ClaimCuts) -> list[str | None]:
    """A run's cuts in one order, the unrecorded one first.

    :param cuts: The run's cuts (:func:`claim_cuts`).
    :return: Each once, ordered.
    """
    return sorted(set(cuts), key=_cut_order)


def claim_cuts(results: Iterable[ResultView]) -> frozenset[str | None]:
    """The cuts a run's cells were counted under (``EvalResult.claim_cut``): part of the definition of every per-unit
    reading and of every reading a host derives from a claim criterion.

    One per cell, recorded whenever its claims phase had evidence, graded or lost, so a run that lost a criterion on
    every cell still says how it was cut. A cell holding a claim tally and no recorded cut (stored before cuts were)
    gives ``None``.

    :param results: The run's results (all of them, or every one its claims phase reached).
    :return: The cuts; empty for a run none of whose cells was cut.
    """
    held: set[str | None] = set()
    for result in results:
        if result.claim_cut is not None:
            held.add(result.claim_cut.segmentation)
        elif result.claim_tallies:
            held.add(None)
    return frozenset(held)


def cut_unrecorded(cuts: ClaimCuts) -> bool:
    """Whether one of a run's cells holds a claim tally whose cut was never recorded: the run pools with nothing until a
    re-measure records it from the trace.

    :param cuts: The run's cuts (:func:`claim_cuts`).
    :return: True where one is unrecorded.
    """
    return None in cuts


#: The definitions a run's claim criteria were graded under (:func:`claim_definitions`): criterion -> each fingerprint
#: its cells record for it, ``None`` among them for a cell that lost the criterion and recorded none.
ClaimDefinitions = Mapping[str, Collection[str | None]]


#: Joined to a claim criterion's fingerprint in its definitions coordinate where the cell's web step read again the
#: checks it stored (``ClaimTally.web_stored``): the same definition, read over another run's searches.
_STORED_WEB_MARK: Final = "+stored-web"


def claim_definitions(results: Iterable[ResultView]) -> dict[str, frozenset[str | None]]:
    """The definitions a run's claim criteria were graded under, per criterion: part of the definition of every claim
    reading, and of every reading a host derives from a claim criterion (owner, 2026-12-11).

    Read off each cell that holds the criterion, tallied or lost: the fingerprint it records for it
    (``EvalResult.claim_fingerprints``), else its tally's. A cell graded again under a later definition
    (``EvalResult.claim_regrades``) records the later one, so a run re-graded whole reads today's definition alone,
    and one re-graded in part reads two (:func:`claims_mixed`). A tally whose web step read again the checks its cell
    stored, searching nothing (``ClaimTally.web_stored``), reads its fingerprint with :data:`_STORED_WEB_MARK` after it:
    its web readings rest on the original run's searches and windows, a known input difference from a cell that
    searched live under the same definition, so the two never pool by assumption. A cell that lost the criterion holds
    no web readings at all, so the mark cannot split it from its siblings: where a tallied cell reads its definition
    with the mark, a lost cell under the same definition reads as that cell does (owner, 2026-12-12), so a run
    re-graded whole over stored searches reads one definition even when the re-grade lost a cell, which a further
    re-grade may never take (``unresolved_over_ceiling``). The reading is a run's, read whole: a slice of one (an arm's
    or a contestant's results) holding only lost cells reads the unmarked definition its whole run reads marked.

    :param results: The run's results (all of them, or every one its claims phase reached).
    :return: criterion -> its fingerprints, by criterion name; empty for a run none of whose cells held a criterion.
    """
    held: dict[str, set[str | None]] = {}
    lost: dict[str, set[str | None]] = {}
    for result in results:
        for name in (*result.claim_tallies, *result.claim_failures):
            tally = result.claim_tallies.get(name)
            recorded = result.claim_fingerprints.get(name)
            fingerprint = (
                recorded if recorded is not None else tally.criterion_fingerprint if tally is not None else None
            )
            if tally is None:
                lost.setdefault(name, set()).add(fingerprint)
                continue
            if fingerprint is not None and tally.web_stored:
                fingerprint += _STORED_WEB_MARK
            held.setdefault(name, set()).add(fingerprint)
    for name, fingerprints in lost.items():
        tallied = held.setdefault(name, set())
        tallied.update(
            fingerprint
            for fingerprint in fingerprints
            if fingerprint is None or fingerprint in tallied or f"{fingerprint}{_STORED_WEB_MARK}" not in tallied
        )
    return {name: frozenset(fingerprints) for name, fingerprints in sorted(held.items())}


def claims_unrecorded(claims: ClaimDefinitions) -> bool:
    """Whether one of a run's cells lost a claim criterion and recorded no definition for it: nothing says which
    instrument its loss was the loss of, so the run pools with nothing.

    :param claims: The run's claim definitions (:func:`claim_definitions`).
    :return: True where one is unrecorded.
    """
    return any(None in fingerprints for fingerprints in claims.values())


def claims_mixed(claims: ClaimDefinitions) -> list[str]:
    """The claim criteria a run's cells were graded under more than one recorded definition of: a run re-graded in
    part under today's definition (one of its cells refused by name, or not yet asked).

    Its own pass^k would read trials graded by two instruments as repeats of one, so such a run is no cell's
    (:func:`pass_hat_k_cell`) and reads as unrecorded on the rig (``measure_definition_levels``) until every cell
    holding the criterion is graded under one definition.

    :param claims: The run's claim definitions (:func:`claim_definitions`).
    :return: Their names, sorted; empty where each criterion was graded under one definition.
    """
    return sorted(name for name, fingerprints in claims.items() if len(set(fingerprints) - {None}) > 1)


def definitions_unrecorded(
    run: EvalRun, *, holds_host_measures: bool, cuts: ClaimCuts, claims: ClaimDefinitions
) -> bool:
    """Whether nothing says which definition of its measures a run's values were read under.

    The one rule every reader applies (pass^k's cell, a campaign's cells, a comparison set's disclosure): the run
    recorded no measure definitions (``None``; an empty map is a recording) and its results hold a host measure, or one
    of its cells holds a claim tally whose cut was never recorded (:func:`cut_unrecorded`), or lost a claim criterion
    and recorded no definition for it (:func:`claims_unrecorded`). A run that recorded none and holds none has no
    value a definition could have moved.

    :param run: The run.
    :param holds_host_measures: Whether any of the run's results holds a host measure
        (:func:`~threetears.evals.kernel.metrics.holds_host_measure`).
    :param cuts: The run's cuts (:func:`claim_cuts`).
    :param claims: The run's claim definitions (:func:`claim_definitions`).
    :return: True where the run's definitions are unrecorded and matter.
    """
    return (
        (run.measure_definitions is None and holds_host_measures) or cut_unrecorded(cuts) or claims_unrecorded(claims)
    )


def ordered_claim_definitions(claims: ClaimDefinitions) -> dict[str, list[str | None]]:
    """A run's claim definitions in one order, as a digest and a shown coordinate both list them: by criterion, each
    criterion's fingerprints sorted, the unrecorded one first.

    :param claims: The run's claim definitions (:func:`claim_definitions`).
    :return: criterion -> its fingerprints, ordered.
    """
    return {name: sorted(set(claims[name]), key=_cut_order) for name in sorted(claims)}


def definitions_level(run: EvalRun, cuts: ClaimCuts, claims: ClaimDefinitions) -> str | None:
    """One digest of the definitions a run's values were read under: its recorded measure definitions
    (``EvalRun.measure_definitions``) composed with the cuts its cells were counted under and the definitions its
    claim criteria were graded under (owner, 2026-12-11: runs graded under two claim definitions never pool), in any
    order.

    Two runs pool on this coordinate only where it is equal. A run none of whose cells was cut or held a claim
    criterion reads exactly as its recorded map alone always read, and one cut and holding none reads as its map and
    cuts did, so nothing moves for either.

    :param run: The run.
    :param cuts: The run's cuts (:func:`claim_cuts`).
    :param claims: The run's claim definitions (:func:`claim_definitions`).
    :return: The digest; ``None`` where the run recorded no definitions (or an empty map), none of its cells was cut
        and none held a claim criterion.
    """
    if not cuts and not claims:
        return canonical_digest(run.measure_definitions) if run.measure_definitions else None
    composed: dict[str, Any] = {
        "measure_definitions": dict(run.measure_definitions or {}),
        "claim_cuts": ordered_cuts(cuts),
    }
    if claims:
        composed["claim_definitions"] = ordered_claim_definitions(claims)
    return canonical_digest(composed)


def remeasure_unfinished(run: EvalRun) -> bool:
    """Whether a re-measure of the run began and did not finish, so its results hold values read under two
    definitions and the run is no cell's until it is re-measured again.

    :param run: The run.
    :return: True where the run's last re-measure has no completion.
    """
    return bool(run.measure_remeasures) and run.measure_remeasures[-1].completed_at is None


def pass_hat_k_cell(
    run: EvalRun,
    profile: HostProfile | None,
    *,
    served: Collection[str] = (),
    served_unrecorded: bool = False,
    holds_host_measures: bool = False,
    cuts: ClaimCuts,
    claims: ClaimDefinitions,
) -> PassHatKCell:
    """The cell a run's attempts pool in, for one contestant.

    The context key is the one the run's context RESOLVES to at this build's identity version
    (:func:`~threetears.evals.kernel.identity.resolve_context_identity`), never the stamp alone: a run stamped under an
    older predicate is re-derived from what it stored, so it pools with a run stamped under this one whenever their
    inputs agree. Without a profile nothing can be re-derived, and a run stamped under another version is a cell of
    its own. A run whose context cannot be re-derived (its subject state names an input its host no longer declares)
    is a cell of its own, and says why, rather than failing the read of every other run.

    A run that carries no ``context_key`` (its host assembled it without the launch), froze no ``template_digest``,
    recorded no ``measure_definitions`` while its results hold a host measure, holds a claim tally that recorded no
    cut, or made a candidate call whose response named no model is its own cell, keyed by its run id: nothing recorded
    says
    what it held fixed there, and pooling it would be a merge nothing downstream can undo. A run whose candidate made
    no model call (``served`` empty, ``served_unrecorded`` false) recorded that, and pools on its other fields.

    :param run: The run whose cell is wanted.
    :param profile: The host that re-derives a run stamped under an older identity version; ``None`` reads the
        stamp as it is.
    :param served: The models the provider's responses named for this run's candidate calls, for the contestant the
        cell is read for: a run of several candidate models is answered differently per contestant.
    :param served_unrecorded: Whether a response to one of those calls named no model.
    :param holds_host_measures: Whether any of the run's results holds a host measure
        (:func:`~threetears.evals.kernel.metrics.holds_host_measure` over each ``EvalResult.host_measures``). Read
        from what the run stored, never assumed: a run that recorded no definitions stands alone only where it is
        true.
    :param cuts: The cuts the run's cells were counted under (:func:`claim_cuts` over its results): part of its
        definitions, and unrecorded where one of its cells holds a claim tally whose cut was never recorded.
    :param claims: The definitions the run's claim criteria were graded under (:func:`claim_definitions` over its
        results): part of its definitions, unrecorded where a cell lost a criterion and recorded none, and no cell's
        where its cells were graded under two (:func:`claims_mixed`), until the rest are graded again.
    :return: The cell.
    """
    if run.context_key is None:
        return PassHatKCell(recorded=False, run_id=run.id)
    shared: dict[str, Any] = {
        "template_id": run.template_id,
        "template_digest": run.template_digest,
        # One digest of the recorded map, in any key order (a jsonb store hands the keys back in its own).
        "measure_definitions": definitions_level(run, cuts, claims),
        "apparatus_provenance": run.apparatus_provenance,
        "served": tuple(sorted(set(served))),
        "served_unrecorded": served_unrecorded,
    }
    unrecorded = definitions_unrecorded(run, holds_host_measures=holds_host_measures, cuts=cuts, claims=claims)
    shared["definitions_unrecorded"] = unrecorded
    alone = run.id if run.template_digest is None or unrecorded or served_unrecorded else None
    if mixed := claims_mixed(claims):
        # A run re-graded in part: some of its trials were graded by one instrument and some by another, which its
        # own pass^k would read as repeats of one.
        return PassHatKCell(
            recorded=True,
            run_id=run.id,
            unresolved=(
                f"its cells were graded under more than one definition of claim criteria {', '.join(mixed)}, so its "
                "trials are not repeats of one measurement; grade the rest of them again under today's definition "
                "(result_regrade_claims) to pool it"
            ),
            **shared,
        )
    if remeasure_unfinished(run):
        # Results are rewritten before the run's record is: until the pass completes, some of its values are read
        # under one definition and some under another, and the run is no cell's.
        return PassHatKCell(
            recorded=True,
            run_id=run.id,
            unresolved=(
                "a re-measure of it began and did not finish, so its results hold values read under two definitions; "
                "re-measure it again to finish"
            ),
            **shared,
        )
    if profile is None:
        return PassHatKCell(
            recorded=True, run_id=alone, context_key=run.context_key, identity_version=run.identity_version, **shared
        )
    try:
        identity = resolve_context_identity(run, profile)
    except StateCoordinateError as unplaced:
        return PassHatKCell(recorded=True, run_id=run.id, unresolved=str(unplaced), **shared)
    return PassHatKCell(
        recorded=True,
        run_id=alone,
        context_key=identity.context_key,
        identity_version=identity.identity_version,
        **shared,
    )


def pass_hat_k_cell_alone(cell: PassHatKCell) -> tuple[UnpooledReason, str] | None:
    """Why a cell of one run pools with nothing, read off its own record.

    :param cell: A cell.
    :return: ``(reason, field)``, the field being what the run did not record (``recorded``, ``template_digest``,
        ``measure_definitions``, ``served``) or ``unresolved``; ``None`` for a cell that pools.
    """
    if cell.run_id is None:
        return None
    if not cell.recorded:
        return "no_recorded_context", "recorded"
    if cell.unresolved is not None:
        return "changed_context", "unresolved"
    if cell.template_digest is None:
        return "no_recorded_template", "template_digest"
    if cell.served_unrecorded:
        return "no_recorded_served_model", "served"
    return "no_recorded_measure_definitions", "measure_definitions"


def pass_hat_k_cell_reason(cell: PassHatKCell, other: PassHatKCell) -> tuple[UnpooledReason, str] | None:
    """Why ``cell`` is not ``other``: the reason, and the name of the field it is read from.

    Where either is a cell of one run, the reason is why that run pools with nothing (:func:`pass_hat_k_cell_alone`),
    read off ``cell`` first, whatever else differs. Otherwise it is the first field of :data:`_CELL_FIELD_REASONS`
    the two differ in, so the grouping and the reason cannot disagree.

    :param cell: One cell.
    :param other: The cell it is read against.
    :return: ``(reason, field)``, or ``None`` when the two are one cell.
    """
    if cell == other:
        return None
    alone = pass_hat_k_cell_alone(cell) or pass_hat_k_cell_alone(other)
    if alone is not None:
        return alone
    for name, reason in _CELL_FIELD_REASONS:
        if getattr(cell, name) != getattr(other, name):
            return reason, name
    return None


def pool_pass_hat_k_attempts(
    results: Sequence[ResultView],
    *,
    cell_of_run: Mapping[str, Hashable],
    catalog: Mapping[str, MetricDescriptor],
    rubric_threshold: int = 3,
    pass_checks: Collection[str] = (),
    case_checks: Mapping[str, frozenset[str]] | None = None,
    unknown: bool | None = None,
) -> tuple[dict[tuple[Hashable, str, str, str], list[bool]], int]:
    """Each case's scored attempts in one pool, keyed as :func:`pool_pass_hat_k` keys them.

    The grouping behind :func:`pool_pass_hat_k`, public so a surface that needs the cases themselves — an
    interval over them, or a test pairing two contestants on the cases both ran — reads them through the
    one keying that produced the headline rather than re-deriving it.

    :param results: The pool.
    :param cell_of_run: Run id → its cell, from :func:`pass_hat_k_cell`; a run absent from it is its own cell.
    :param catalog: Each measure the pool carries, described as the host declares it (:func:`measure_catalog_of`).
    :param rubric_threshold: The 1–5 score a rubric dimension must reach to pass.
    :param pass_checks: The checks a pass is made of, where the pool is read for an aspect that declares them
        (:attr:`PassStandard.pass_checks`); empty holds every check.
    :param case_checks: Which of them apply to each case, read over every arm of the aspect
        (:func:`case_pass_checks`), never over this pool alone. Required with ``pass_checks``.
    :param unknown: What an attempt whose pass is unknown counts as (:attr:`TrialVerdict.unknown`): a claim about pass^k
        is read with every one passed and with every one failed. None, the reading every figure is, leaves them out.
    :return: ``(attempts, n_cannot_tell)``: each ``(cell, variant_key, model, test_case_id)`` unit's scored attempts
        in result order, and the attempts left out because a judge could not tell. A unit whose every attempt was
        left out is absent.
    """
    standard = PassStandard(
        threshold=rubric_threshold,
        catalog=catalog,
        pass_checks=frozenset(pass_checks),
        case_checks=case_checks or {},
    )
    cases: dict[tuple[Hashable, str, str, str], list[bool]] = {}
    n_cannot_tell = 0
    for r in results:
        passed, was_cannot_tell = _trial_pass(r, standard, unknown=unknown)
        n_cannot_tell += was_cannot_tell
        if passed is None:
            continue
        cell = cell_of_run.get(r.eval_run_id, ("run", r.eval_run_id))
        cases.setdefault((cell, r.variant_key, r.model, r.test_case_id), []).append(passed)
    return cases, n_cannot_tell


def case_pass_hat_k(attempts: Sequence[bool], k: int) -> float | None:
    """One case's unbiased pass^k estimate from its scored attempts, ``None`` below ``k`` of them.

    ``C(c, k) / C(n, k)`` (see :func:`compute_pass_hat_k`): the per-case value every pass^k headline
    averages, public so an interval or a paired test over cases reads the same number the headline does.

    :param attempts: The case's scored attempts.
    :param k: The depth, at least 1.
    :return: The estimate, or ``None`` when the case has fewer than ``k`` scored attempts — it cannot stand in
        for a depth it was not measured at.
    :raises ValueError: ``k`` is below 1.
    """
    if k < 1:
        raise ValueError(f"pass^k needs k >= 1, got {k}")
    if len(attempts) < k:
        return None
    return _case_pass_hat_k(len(attempts), sum(attempts), k)


def pool_pass_hat_k(
    results: Sequence[ResultView],
    *,
    cell_of_run: Mapping[str, Hashable],
    k: int,
    catalog: Mapping[str, MetricDescriptor],
    rubric_threshold: int = 3,
    pass_checks: Collection[str] = (),
    case_checks: Mapping[str, frozenset[str]] | None = None,
) -> dict[str, Any]:
    """Estimate pass^k over one pool of results, pooling a case's attempts across runs of one cell.

    The cross-run sibling of :func:`compute_pass_hat_k`, with the same estimator and the same row.
    A *case* here is a test case within one cell: its attempts from every run of that cell pool
    into one ``(n, c)``, so a repeat run of a configuration adds depth to its cases instead of
    adding a second copy of each, and runs of one cell over different case sets cover the union
    of their cases. Attempts are keyed by ``(cell, variant_key, model, test_case_id)``, so a
    caller handing in a mixed pool still never pools two variants, and the same test case
    measured under two cells stays two cases, averaged side by side. Which identity version a
    variant key is read at is the caller's to settle before it pools: the frontier pools one
    contestant at a time.

    :param results: The pool — typically one contestant's results across runs.
    :param cell_of_run: Run id → its cell, from :func:`pass_hat_k_cell`. A run absent from the map is
        its own cell, which is the direction that cannot produce a wrong merge.
    :param k: The depth of the headline ``pass_hat_k``. Required: a pool spans runs, whose
        ``k_iteration`` counters restart, so no depth can be read off the attempts.
    :param catalog: Each measure the pool carries, described as the host declares it (:func:`measure_catalog_of`).
    :param rubric_threshold: The 1–5 score a rubric dimension must reach to pass.
    :param pass_checks: The checks a pass is made of, as :func:`pool_pass_hat_k_attempts` reads them.
    :param case_checks: Which apply to each case, as it reads them.
    :return: One entry in :func:`compute_pass_hat_k`'s row shape, ``n_test_cases`` counting
        case-within-cell units.
    :raises ValueError: ``k`` is below 1.
    """
    if k < 1:
        raise ValueError(f"pass^k needs k >= 1, got {k}")
    cases, n_cannot_tell = pool_pass_hat_k_attempts(
        results,
        cell_of_run=cell_of_run,
        catalog=catalog,
        rubric_threshold=rubric_threshold,
        pass_checks=pass_checks,
        case_checks=case_checks,
    )
    standard = PassStandard(
        threshold=rubric_threshold,
        catalog=catalog,
        pass_checks=frozenset(pass_checks),
        case_checks=case_checks or {},
    )
    return _pass_hat_k_entry(
        cases,
        k=k,
        n_cannot_tell=n_cannot_tell,
        n_no_criterion=_no_criterion_count(results, standard),
        no_criterion_reason=_NO_PASS_CHECK_READ_REASON if pass_checks else NO_PASS_CRITERION_REASON,
    )


# =============================================================================
# Latency aggregates — computed at query time, not stored
# =============================================================================


def percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile of an already-sorted, non-empty list.

    **Nearest-rank, not interpolated**: rank = ceil(pct/100 * n), 1-indexed — an observed value. No engine
    surface reads it: at ``pct=50`` it is the lower middle value at an even count, not the median, which the
    run summary reads with :func:`median_unbiased_quantile` at 0.5. **It is not the engine's tail estimator**: at
    ``pct=95`` it is the sample maximum for every ``n <= 19``, which falls below the true 95th percentile most of the
    time at the sizes a run has, so a tail is read with :func:`median_unbiased_quantile` instead.

    **There is a second percentile in this module and it differs on TWO axes.**
    :func:`median_unbiased_quantile` interpolates (Hyndman–Fan type 8) and takes its quantile on the
    **[0, 1] scale** where this one takes **0-100**.

    **The scale difference is the dangerous one and is why this raises.** Handed ``0.95`` by
    someone carrying the bundle's habit across, nearest-rank would compute rank 1 and return the
    *minimum* — a plausible number, wrong by the width of the distribution, with nothing to
    notice it. Anything in ``(0, 1]`` is refused by name rather than served, because on a run's
    handful of cells nobody asks for a first percentile or below.

    **The closed end at 1.0 is the point of the band, not an off-by-one.** The guard first
    refused ``0 < pct < 1`` and left ``1.0`` through, which is the one value where the two
    conventions invert completely: on the neighbour's ``[0, 1]`` scale it means the MAXIMUM,
    here it resolves to rank 1 and returns the MINIMUM. It is also the value a caller reaches
    for most readily after ``0.95``. The cost is real and small — ``p1`` is not obtainable
    through this function — and it is the trade the guard exists to make. Pass ``100`` for the
    maximum; if a genuine ``p1`` is ever wanted, widening the band back is the diff-visible act,
    and the reason belongs in that commit.

    Public rather than private because it has consumers outside this module — a host's
    own rollups — and an underscore on a name another
    module imports says the opposite of what is true.

    :param sorted_values: Ascending-sorted values, at least one element.
    :param pct: The percentile wanted, on the **0-100** scale.
    :return: The rank-nearest observed value.
    :raises ValueError: If ``pct`` is outside ``[0, 100]``, or in ``(0, 1]`` — see above.
    """
    if not 0 <= pct <= 100:
        raise ValueError(f"pct must be in [0, 100], got {pct}")
    if 0 < pct <= 1:
        raise ValueError(
            f"pct={pct} is on the [0, 1] scale; this function takes 0-100 "
            "(median_unbiased_quantile, which the analysis bundle reads its percentiles with, is the [0, 1] one). "
            "For the maximum, pass 100 — on this scale 1.0 is the FIRST percentile and "
            "resolves to the minimum."
        )
    n = len(sorted_values)
    rank = math.ceil(pct / 100.0 * n)
    idx = min(max(rank, 1), n) - 1
    return sorted_values[idx]


#: Hyndman and Fan's type 8 plotting position, ``h = (n + 1/3) q + 1/3``: the one rule both the run summary
#: and the analysis bundle read a percentile with.
_TYPE_8_OFFSET = 1.0 / 3.0


def median_unbiased_quantile_min_n(q: float) -> int:
    """The fewest observations at which :func:`median_unbiased_quantile` gives the ``q`` quantile at all.

    Type 8's position ``h = (n + 1/3) q + 1/3`` must fall inside the sample, ``1 <= h <= n``: past either
    end the estimate would be the extreme observation, whose median sits short of the quantile it is
    labelled. For the 95th percentile (and the 5th) that is 13 observations: the largest of 13 falls below
    the true 95th percentile ``0.95^13 = 0.51`` of the time, the largest of 5 ``0.95^5 = 0.77`` of it.

    :param q: The quantile, in ``(0, 1)``.
    :return: The smallest ``n`` with ``1 <= h <= n``.
    :raises ValueError: ``q`` is outside ``(0, 1)``.
    """
    if not 0.0 < q < 1.0:
        raise ValueError(f"a quantile needs 0 < q < 1, got {q}")
    n = 1
    while not 1.0 <= (n + _TYPE_8_OFFSET) * q + _TYPE_8_OFFSET <= n:
        n += 1
    return n


def median_unbiased_quantile(sorted_values: Sequence[float], q: float) -> float | None:
    """The ``q`` quantile of an ascending sample, read so it is as likely above the truth as below it.

    Hyndman and Fan's (1996) type 8, the estimator they recommend: interpolation between the order
    statistics at position ``h = (n + 1/3) q + 1/3``, which is approximately median-unbiased whatever the
    distribution — the figure falls below the population quantile about half the time. The two rules this
    replaced both fall short of a tail: nearest-rank is the sample maximum for every ``n <= 19`` (below the
    true 95th percentile 0.77 of the time at five observations), and linear interpolation (numpy's
    default, type 7) still sat below it 0.68 of the time at thirty.

    **Below :func:`median_unbiased_quantile_min_n` observations it answers ``None``**, because no order
    statistic, nor any interpolation between two, is median-unbiased there: the position falls outside
    the sample, and the only figure left is the extreme observation, which is a different statistic
    with a different name. A caller reports the maximum (or minimum) under that name instead.

    :param sorted_values: The observations, ascending.
    :param q: The quantile, in ``(0, 1)`` — on the [0, 1] scale, not :func:`percentile`'s 0–100.
    :return: The estimate, or ``None`` when the sample is too small to give one.
    :raises ValueError: ``q`` is outside ``(0, 1)``.
    """
    if not 0.0 < q < 1.0:
        raise ValueError(f"a quantile needs 0 < q < 1, got {q}")
    n = len(sorted_values)
    position = (n + _TYPE_8_OFFSET) * q + _TYPE_8_OFFSET
    if not 1.0 <= position <= n:
        return None
    lower = math.floor(position)
    fraction = position - lower
    if fraction == 0.0:
        return float(sorted_values[lower - 1])
    return float(sorted_values[lower - 1] + fraction * (sorted_values[lower] - sorted_values[lower - 1]))


def compute_latency_summary(
    results: Sequence[ResultView],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Aggregate per-result :class:`LatencyMetrics` by ``(model, eval_run_id)``.

    Mirrors :func:`compute_pass_hat_k`: latency aggregates are derived at query
    time, never stored on :class:`EvalRun`, and **infra-excluded results are
    dropped** by the same :func:`~threetears.evals.kernel.result_condition.classify_result`
    predicate. Feeds the price/performance frontier and the comparison
    views alongside cost — comparisons between configurations, which
    is why an apparatus fault must not contribute a time. A cell cancelled on its
    deadline times its deadline; a cell cut short by a cassette miss or a broken
    tool times a truncated conversation; neither is how fast this configuration
    runs. A **candidate** failure keeps its timings — the candidate failing is an
    outcome of the configuration, not of the harness.

    Results with ``latency is None`` are skipped — the marker means the cell
    timed nothing at all, so it has no measured time to contribute. A
    ``(model, run_id)`` group with no measured results is omitted entirely
    rather than reported as zero, and a group whose every cell was infra-excluded
    is omitted the same way.

    **Each component aggregates over its own measured subset**, because the
    three are independently nullable: a cell that harvested an ``llm.call``
    span but no ``agent.invoke`` turn-root contributes to ``mean_llm_ms`` and
    to nothing else. Folding its unknown total in as a zero would drag the
    mean toward an instant that nobody observed. A component whose subset is
    empty is **absent from the row** rather than present as a number.

    A group therefore survives with only ``n_results`` when no result
    contributed to any component this function aggregates. That is no longer
    the same as "the carrier measured nothing": ``async_wait_ms`` and
    ``judge_ms`` are timed off a monotonic clock rather than harvested, so a
    spanless cell that waited in the drain loop, or ran a judge, still carries a
    real measurement — neither of which this summary aggregates. A component
    added to :class:`LatencyMetrics` is NOT aggregated here by arriving; it is
    aggregated when a branch below reads it.
    Read a bare ``n_results`` as "nothing HERE was measured", which
    is still a different answer from the omission above, where no result
    reached the harvest at all.

    **The median is the standard one**, read by the same rule as the tail —
    :func:`median_unbiased_quantile` at 0.5, whose position ``(n + 1) / 2`` is the middle value, or the mean of
    the two middle values at an even count — so it agrees with the bundle's ``p50``.

    **The tail is the 95th percentile only where one can be estimated.** ``p95_total_ms`` is
    :func:`median_unbiased_quantile` (Hyndman–Fan type 8), present from 13 measured totals, and absent below:
    there the only figure a sample offers for its tail is its slowest observation, which is not a 95th
    percentile — at five totals it falls below the true one 77% of the time — so it is reported as
    ``max_total_ms``, under its own name, at every size.

    :return: ``{(model, eval_run_id): {"mean_total_ms", "median_total_ms",
        "p95_total_ms", "max_total_ms", "mean_llm_ms", "mean_tool_ms", "n_total_ms",
        "n_llm_ms", "n_tool_ms", "n_results"}}``, with a component and its
        count both absent when nothing measured it, and ``p95_total_ms`` absent below 13 totals. ``n_results`` counts
        the results carrying a :class:`LatencyMetrics` at all; each ``n_<field>``
        is the denominator its own mean was computed over, and they can
        legitimately disagree.
        ``mean_llm_ms`` is the model-attributable axis (tool time is
        model-independent), so it is the one to compare across models;
        ``mean_tool_ms`` completes the total = llm + tool decomposition
        (total also absorbs framework overhead, so the three need not sum).
    """
    grouped: dict[tuple[str, str], list[LatencyView]] = {}
    for r in results:
        # Dropped before the null check, and on the same predicate compute_pass_hat_k
        # uses: a harness failure's timings are a measurement of the harness.
        if classify_result(r) is ResultOutcome.INFRA_EXCLUDE:
            continue
        if r.latency is None:
            continue
        grouped.setdefault((r.model, r.eval_run_id), []).append(r.latency)

    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, metrics in grouped.items():
        totals = sorted(m.total_ms for m in metrics if m.total_ms is not None)
        llms = [m.llm_ms for m in metrics if m.llm_ms is not None]
        tools = [m.tool_ms for m in metrics if m.tool_ms is not None]

        row: dict[str, Any] = {"n_results": len(metrics)}
        # Each mean carries its OWN denominator. Without it a mean over two of
        # thirty observations is printed identically to one over all thirty,
        # which is the same defect as an unmeasured cell rendering as a
        # measured one — moved up a level from the value to its evidence.
        if totals:
            row["mean_total_ms"] = sum(totals) / len(totals)
            # The standard median — the middle value, or the mean of the two middle values at an even count —
            # which is what type 8 gives at 0.5 at every n. Nearest-rank took the lower middle value.
            row["median_total_ms"] = median_unbiased_quantile(totals, 0.5)
            # The tail, median-unbiased, and ABSENT below the 13 observations at which any estimate of a
            # 95th percentile can be: under that the only candidate is the slowest observation, which falls
            # below the true p95 most of the time and is reported under its own name, never this one.
            tail = median_unbiased_quantile(totals, 0.95)
            if tail is not None:
                row["p95_total_ms"] = tail
            row["max_total_ms"] = totals[-1]
            row["n_total_ms"] = len(totals)
        if llms:
            row["mean_llm_ms"] = sum(llms) / len(llms)
            row["n_llm_ms"] = len(llms)
        if tools:
            row["mean_tool_ms"] = sum(tools) / len(tools)
            row["n_tool_ms"] = len(tools)
        out[key] = row
    return out


# =============================================================================
# Async-delivery aggregates — computed at query time, not stored
# =============================================================================


def compute_async_delivery_summary(
    results: Sequence[ResultView],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Roll each ``(model, eval_run_id)`` group's background work up into the six async-delivery measures.

    Read from :attr:`~threetears.evals.schema.models.EvalResult.async_deliveries`, the engine's own
    record of the work a candidate started and was told about later, so every host gets the same rollup
    without writing one. What a delivery's outcomes are CALLED is a tool's taxonomy and stays the host's;
    these six are the generic half: how many deliveries there were, how many a harness stood in for, and
    how long the real ones took.

    **The population is the latency summary's.** A result :func:`compute_latency_summary` drops — an
    infra-excluded one, whose cell a harness fault cut short — is dropped here too, by the same
    :func:`~threetears.evals.kernel.result_condition.classify_result` predicate: background work cut off
    by the rig is a measurement of the rig, and its truncated clock would make a tool look fast.

    **Absent, never zero, where nothing was watched.** A result whose ``async_deliveries`` is ``None``
    started no background work the engine was told about (its kind has no async tool), so a group made
    only of such results is omitted entirely: a host with no async tools gets no async measures, rather
    than a count of zero that reads as "the tool was never called". A group with at least one result that
    watched (an empty list is "watched, nothing started") carries both counts, zero included.

    - ``async_deliveries``: entries that are NOT ``substituted``, of every status — the work that describes
      a real run of the tool, and the denominator a host's outcome rates are taken against.
    - ``async_deliveries_substituted``: entries a harness supplied (a seed or a replayed capture). The two
      counts summed are every entry the group recorded.
    - ``async_delivery_mean_elapsed_ms`` / ``async_delivery_median_elapsed_ms`` /
      ``async_delivery_p95_elapsed_ms`` / ``async_delivery_elapsed_n``: over the NON-substituted entries
      that measured an ``elapsed_ms``. A substituted entry's clock times the harness serving a payload, not
      the tool producing one, so it is no duration of the tool. All four are absent when no entry measured
      one. The median and the tail are read the way :func:`compute_latency_summary` reads ``total_ms``:
      :func:`median_unbiased_quantile` at 0.5 and at 0.95, the tail absent below the 13 durations at which
      a 95th percentile can be estimated at all (below that the only candidate is the slowest delivery,
      which is not a 95th percentile).

    :return: ``{(model, eval_run_id): {"async_deliveries", "async_deliveries_substituted",
        "async_delivery_mean_elapsed_ms", "async_delivery_median_elapsed_ms", "async_delivery_p95_elapsed_ms",
        "async_delivery_elapsed_n"}}``, a group present only when one of its results watched for background
        work, the duration keys absent when no real delivery measured one and the tail absent below 13.
    """
    grouped: dict[tuple[str, str], list[AsyncDelivery]] = {}
    for r in results:
        # The latency summary's population: a harness fault's clock is a measurement of the harness.
        if classify_result(r) is ResultOutcome.INFRA_EXCLUDE:
            continue
        if r.async_deliveries is None:
            continue
        grouped.setdefault((r.model, r.eval_run_id), []).extend(r.async_deliveries)

    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, deliveries in grouped.items():
        real = [entry for entry in deliveries if not entry.substituted]
        row: dict[str, Any] = {
            "async_deliveries": len(real),
            "async_deliveries_substituted": len(deliveries) - len(real),
        }
        elapsed = sorted(entry.elapsed_ms for entry in real if entry.elapsed_ms is not None)
        if elapsed:
            row["async_delivery_mean_elapsed_ms"] = sum(elapsed) / len(elapsed)
            row["async_delivery_median_elapsed_ms"] = median_unbiased_quantile(elapsed, 0.5)
            tail = median_unbiased_quantile(elapsed, 0.95)
            if tail is not None:
                row["async_delivery_p95_elapsed_ms"] = tail
            row["async_delivery_elapsed_n"] = len(elapsed)
        out[key] = row
    return out


# =============================================================================
# Cost aggregates — computed at query time, not stored
# =============================================================================


def compute_cost_summary(
    results: Sequence[ResultView],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Aggregate per-result ``cost_usd`` by ``(model, eval_run_id)``.

    Mirrors :func:`compute_pass_hat_k` and :func:`compute_latency_summary`: cost
    aggregates are derived at query time, never stored on :class:`EvalRun`.
    Feeds the price/performance frontier and the comparison views
    alongside latency.

    Every ``(model, run_id)`` group with at least one result is reported, and
    ``n_results`` counts them all — a group never disappears for want of a
    measurement.

    Two cost axes are aggregated: the program spend (blended ``cost_usd``, incl.
    judge + simulator) and the ``production_replicating_cost`` (candidate +
    inner_agent + external only — what the subject would cost in prod), so a
    reporting view can lead with the prod-replicating number (what a config
    costs to *run*) while keeping program spend for the cost-management lens.

    **The two axes keep different populations, because they answer different questions.**

    - **Program spend keeps every result, infra-excluded ones included**, and is the one
      place the family diverges: :func:`~threetears.evals.kernel.scoring.compute_pass_hat_k`,
      :func:`compute_latency_summary`, :func:`compute_dimension_summary` and
      :func:`compute_composite_summary` all drop them, because each answers "how good / how
      fast is this configuration" and a harness failure is no evidence either way. Program
      spend answers what the program spent, and the tokens burned by a cell that later died
      in the apparatus were still billed. Dropping them would under-report the run's spend
      and, because ``run_summary`` takes its group set from this function's keys, would
      delete an all-excluded model's headline row from the report that exists to disclose it.
    - **The production-replicating axis is a comparison axis, and reads only the turns the
      candidate took** (:func:`~threetears.evals.kernel.result_condition.delivered_a_turn`),
      the population every comparison cost in the engine reads (the frontier, the analysis
      bundle's measure walk and run summaries). A cell an apparatus fault cut short spent
      less than a whole one, so keeping it would let the rig make an arm look cheaper; a
      call the candidate's model refused straight away took no turn, so its dollars are no
      turn's spend. Both stay in program spend. (#619)

    **Both axes leave a result they cannot price out of their dollars, and count it.**

    ``cost_usd`` is ``None`` for a result whose spend went unpriced — a model call its client
    reported no price for. Such a result is **absent from the program total and mean rather than
    counted as a zero**, ``n_cost_usd`` is the denominator the mean was computed over, and the
    total and mean are absent from the row when no result in the group was priced. A cell the
    deadline stopped holds what it had captured, never the call in flight when it struck
    (``termination`` says which results stop short), so the total is a floor for those.

    ``production_replicating_cost`` returns ``None`` when no production role
    observed a cost (or a delivery was substituted), or the result is outside the
    delivered population above, which is a real unmeasured
    marker — so the prod axis honours it the way :func:`compute_latency_summary`
    honours a null component. Such a result is **absent from the prod mean rather
    than counted as a zero**, ``n_prod_cost_usd`` carries the denominator that mean
    was actually computed over, and both the total and the mean are **absent from
    the row** when nothing in the group measured one. Counting those results as
    zero would put whichever config was least measured at the top of a
    lower-is-better axis.

    ``n_cost_usd`` and ``n_prod_cost_usd`` can therefore be smaller than ``n_results``, and the
    gap is how many results contributed nothing. Read them, not ``n_results``, when judging how
    well evidenced a cost figure is.

    :return: ``{(model, eval_run_id): {"total_cost_usd", "mean_cost_usd", "n_cost_usd",
        "total_prod_cost_usd", "mean_prod_cost_usd", "n_prod_cost_usd",
        "n_results"}}``. The program pair is absent when no result in the group was priced,
        and the three prod keys absent together when none measured a production-replicating
        cost. ``n_cost_usd`` and ``n_results`` are always present.
    """
    grouped: dict[tuple[str, str], list[tuple[float | None, float | None]]] = {}
    for r in results:
        # Whether this result has a prod cost is read off the result's own rows on every arm, and the substituted
        # deliveries it counts. Read off the result itself, so a compact reading answers alike.
        prod = (
            production_replicating_cost(
                r.usage,
                substituted_deliveries=count_substituted_deliveries(r),
                candidate_kind=r.candidate_kind,
            )
            if delivered_a_turn(r)
            else None
        )
        grouped.setdefault((r.model, r.eval_run_id), []).append((r.cost_usd, prod))

    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, rows in grouped.items():
        priced = [program for program, _ in rows if program is not None]
        observed_prod = [prod for _, prod in rows if prod is not None]

        row: dict[str, Any] = {"n_cost_usd": len(priced), "n_results": len(rows)}
        if priced:
            total = sum(priced)
            row["total_cost_usd"] = total
            row["mean_cost_usd"] = total / len(priced)
        if observed_prod:
            prod_total = sum(observed_prod)
            row["total_prod_cost_usd"] = prod_total
            row["mean_prod_cost_usd"] = prod_total / len(observed_prod)
            row["n_prod_cost_usd"] = len(observed_prod)
        out[key] = row
    return out


# =============================================================================
# Per-rubric-dimension aggregates — computed at query time, not stored
# =============================================================================


def compute_dimension_summary(
    results: Sequence[ResultView],
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Aggregate per-result ``rubric_scores`` by ``(model, eval_run_id, dim)``.

    Derived at query time and never stored, as :func:`~threetears.evals.kernel.scoring.compute_pass_hat_k`,
    :func:`compute_latency_summary` and :func:`compute_cost_summary` are. Feeds
    the per-dimension breakdown view — where pass^k answers *whether*
    a model cleared the bar, this answers *which dimension* it cleared or
    missed (e.g. cost-frontier DeepSeek scoring grounding=4 but coverage=2).

    **Infra-excluded results are dropped**, through the same
    :func:`~threetears.evals.kernel.result_condition.classify_result` predicate
    :func:`~threetears.evals.kernel.scoring.compute_pass_hat_k` and :func:`_group_case_composites` use — one notion of
    exclusion, so the three cannot drift apart. Such a result usually *does* carry
    rubric scores: the judge reads whatever transcript survived and the runner
    stores that reading, deliberately, for forensics. Averaging it is the defect.
    A judge reading a broken transcript scores it low, so pooling those scores
    drags a model's dimension mean down for an apparatus fault — on the one table
    an operator consults to decide which dimension the model missed, which is
    exactly the confusion the exclusion machinery exists to prevent. A
    **candidate** failure is kept at each dim's floor: the
    configuration delivered no turn, so the judge's reading of what it left — silence
    scored as restraint — is not what the end user got.

    :func:`compute_cost_summary`'s program spend is the family's deliberate exception — it
    counts every result, because program spend is accounting rather than a measurement
    of the candidate: money spent on a cell the harness broke was still spent. Its
    production-replicating axis compares configurations, and drops them like this does.

    Only the template rubric dimensions are aggregated: ``ResultView.rubric_scores``
    holds the judge-scored template dims (the run loop assembles it from
    ``template.rubric`` alone), while the reserved dual-score axes
    (``__transcript__`` / ``__outcome__``) live in the separate
    ``transcript_score`` / ``outcome_score`` fields and are not included here.
    A ``(model, run_id)`` slot with no surviving rubric scores — a goal-only
    template, a factory-failure result, or a group whose every cell was
    infra-excluded — contributes **no dimension rows**. That is pass^k's own
    choice ("a case whose every iteration is excluded therefore vanishes from its
    run's denominator") carried onto a table whose key *is* a dimension: a
    dimension exists here only because some judge scored it, so an all-excluded
    group has no key under which to report itself unmeasured. The group does not
    disappear from the run summary — its headline row is keyed off
    :func:`compute_cost_summary`, which reports every group with results, and the
    run's degraded disclosure names the excluded cells.

    :return: ``{(model, eval_run_id, dim): {"scale", "mean_score", "min_score",
        "max_score", "n"}}``. Scores are the stored integers — 1–5, or 1/0 on a pass/fail
        dimension, whose ``mean_score`` is therefore its pass rate; ``mean_score``
        is a float, ``min_score`` / ``max_score`` are ints. ``n`` counts the
        scores that survived the exclusion above, so it is comparable with
        pass^k's ``n_test_cases`` rather than with the group's raw result count.
    """
    grouped: dict[tuple[str, str, str], list[int]] = {}
    scales: dict[tuple[str, str, str], set[str]] = {}
    for r in results:
        # `counted_rubric_scores` drops an infra failure (its judge score is stored for forensics,
        # not for averaging) and counts a candidate failure at each dim's floor — the one rule the
        # score projection reads too, so the two cannot disagree about a dim.
        counted = counted_rubric_scores(r)
        if counted is None:
            continue
        for s, value in counted:
            grouped.setdefault((r.model, r.eval_run_id, s.dim), []).append(value)
            scales.setdefault((r.model, r.eval_run_id, s.dim), set()).add(s.scale)

    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for key, scores in grouped.items():
        if len(scales[key]) > 1:
            # A mean of 1–5 scores and 1/0 answers is neither a level nor a pass rate.
            raise ValueError(
                f"dimension {key[2]!r} was judged on more than one scale in run {key[1]}: {sorted(scales[key])}"
            )
        n = len(scores)
        out[key] = {
            "scale": next(iter(scales[key])),
            "mean_score": sum(scores) / n,
            "min_score": min(scores),
            "max_score": max(scores),
            "n": n,
        }
    return out


# =============================================================================
# Mean-composite quality score — computed at query time, never stored
#
# The continuous sibling of pass^k: where pass^k answers "how reliably did the
# model clear the bar" (binary per case, gated by ``rubric_threshold``), the
# composite answers "how good was it on average" (continuous, threshold-free).
# A quality regression usually shows in the composite before cases start
# failing pass^k — which is why the compare view shows both, and an
# analytics tier reuses these aggregators.
# =============================================================================


def _group_case_composites(
    results: Sequence[ResultView],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Group results into per-``(model, run)`` per-test-case composite scores.

    Shared core of :func:`compute_composite_summary` and
    :func:`compute_per_case_composites`. For each ``(model, eval_run_id)`` group
    it records whether the group has any rubric dims (``has_rubric``) and, when
    it does, the per-``test_case_id`` composite — the mean over that case's
    k-iterations.

    Error handling mirrors pass^k: **infra-excluded**
    iterations (``infra_error`` / ``judge_error``, which is where a cell timeout
    charged to the rig lands — ``runner._DEADLINE_CHARGE``) are DROPPED —
    never added to a case's composite list — so an infra failure neither floors
    the mean nor counts as a case; a case whose every iteration is excluded
    vanishes from ``per_case`` entirely. **Candidate-failure** iterations score
    ``0.0`` (depress, don't vanish); genuine no-quality-signal ok iterations are
    coerced to ``0.0`` within a rubric group so they can't hide. Every group is
    registered even if all its results are excluded (empty ``per_case`` then).
    Goal-only groups (no rubric dims anywhere) get an empty ``per_case`` — the
    composite is undefined there, not zero.

    :return: ``{(model, run_id): {"has_rubric": bool, "per_case": {tc_id: float}, "basis": CompositeBasis | None}}``
        — ``basis`` is what the group's composites were meaned over (:func:`pool_composite_bases`), None when
        the group has no composite.
    """
    raw: dict[tuple[str, str], dict[str, list[float | None]]] = {}
    has_rubric: dict[tuple[str, str], bool] = {}
    bases: dict[tuple[str, str], list[list[str] | None]] = {}
    for r in results:
        key = (r.model, r.eval_run_id)
        has_rubric.setdefault(key, False)  # register the group even if all-excluded
        if trial_exclusion(r) is not None:
            continue  # a fault, or the judge could not tell on a dim the composite needs — unmeasured, not zero
        has_rubric[key] = has_rubric[key] or bool(capability_scores(r))
        raw.setdefault(key, {}).setdefault(r.test_case_id, []).append(result_composite(r))
        bases.setdefault(key, []).append(composite_basis(r))

    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, rubric in has_rubric.items():
        cases = raw.get(key, {})
        per_case: dict[str, float] = {}
        if rubric:
            for tc_id, comps in cases.items():
                vals = [c if c is not None else 0.0 for c in comps]
                per_case[tc_id] = sum(vals) / len(vals)
        out[key] = {
            "has_rubric": rubric,
            "per_case": per_case,
            "basis": pool_composite_bases(bases.get(key, [])) if per_case else None,
        }
    return out


def compute_composite_summary(
    results: Sequence[ResultView],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Aggregate the mean-composite quality score by ``(model, eval_run_id)``.

    The continuous, threshold-free quality aggregate — mean over test cases of
    each case's :func:`result_composite` (k-iterations averaged first, so each
    case weighs equally, matching pass^k's per-case denominator). Query-time,
    never stored; reused by an analytics tier.

    **The pool says what it was meaned over** (#638). Each result's composite is a mean over the dimensions
    that result carries, so a group whose results carried different dimension sets pools means of different
    questions. ``composite_basis`` carries the union of the bases and marks that pool ragged
    (:class:`CompositeBasis`), so the number cannot be read without it.

    :return: ``{(model, run_id): {"mean_composite": float | None, "n_cases": int, "composite_basis": dict | None}}``.
        ``mean_composite`` is ``None`` for goal-only groups (no rubric dims);
        ``n_cases`` is the number of cases contributing to the composite (0 when
        undefined); ``composite_basis`` is the :class:`CompositeBasis` as a dict
        (``dimensions``, ``bases``, ``ragged``), ``None`` exactly when ``mean_composite`` is.
    """
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, info in _group_case_composites(results).items():
        per_case: dict[str, float] = info["per_case"]
        basis: CompositeBasis | None = info["basis"]
        if info["has_rubric"] and per_case:
            out[key] = {
                "mean_composite": sum(per_case.values()) / len(per_case),
                "n_cases": len(per_case),
                "composite_basis": basis.model_dump() if basis is not None else None,
            }
        else:
            out[key] = {"mean_composite": None, "n_cases": 0, "composite_basis": None}
    return out


def compute_per_case_composites(
    results: Sequence[ResultView],
) -> dict[tuple[str, str, str], float]:
    """Per-``(model, run, test_case)`` composite scores — the pairing atom.

    Flattens :func:`_group_case_composites` to one value per case so the run
    comparison can pair scores by ``test_case_id`` across two runs
    for a paired significance test. Goal-only groups contribute nothing.

    :return: ``{(model, run_id, test_case_id): composite}``.
    """
    out: dict[tuple[str, str, str], float] = {}
    for (model, run_id), info in _group_case_composites(results).items():
        for tc_id, val in info["per_case"].items():
            out[(model, run_id, tc_id)] = val
    return out


__all__ = [
    "NO_PASS_CRITERION_REASON",
    "CellSummary",
    "CompositeBasis",
    "PassStandard",
    "TrialVerdict",
    "capability_scores",
    "composite_basis",
    "compute_async_delivery_summary",
    "ClaimCuts",
    "ClaimDefinitions",
    "claim_definitions",
    "claims_mixed",
    "claims_unrecorded",
    "ordered_claim_definitions",
    "cut_unrecorded",
    "ordered_cuts",
    "claim_cuts",
    "definitions_level",
    "definitions_unrecorded",
    "remeasure_unfinished",
    "compute_composite_summary",
    "compute_cost_summary",
    "compute_dimension_summary",
    "compute_latency_summary",
    "compute_pass_hat_k",
    "compute_per_case_composites",
    "failed_checks",
    "measure_catalog_of",
    "CaseReading",
    "case_pass_checks",
    "case_readings",
    "unread_readings",
    "case_pass_hat_k",
    "median_unbiased_quantile",
    "median_unbiased_quantile_min_n",
    "pass_hat_k_at",
    "pass_hat_k_cell",
    "pass_hat_k_cell_alone",
    "pass_hat_k_cell_reason",
    "PassHatKCell",
    "UnpooledReason",
    "PassHatPoint",
    "percentile",
    "pool_composite_bases",
    "pool_pass_hat_k",
    "pool_pass_hat_k_attempts",
    "outside_checks",
    "trial_verdict",
    "reconstruct_completeness",
    "result_composite",
    "summarize_completeness",
]
