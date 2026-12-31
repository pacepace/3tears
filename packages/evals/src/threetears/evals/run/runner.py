"""The generic trial loop: every cell of a run, whatever kind of candidate it measures.

:func:`execute_run` runs a run's matrix — each ``(test_case × model × k_iteration)`` once, in a
shuffled order derived from the run's id (:func:`cell_execution_order`) — and :func:`run_one_result`
runs one cell: it asks the template's candidate kind for a candidate, judges what it produced, and
builds the :class:`~threetears.evals.schema.models.EvalResult` and its sibling
:class:`~threetears.evals.schema.models.EvalTrace`. Nothing here knows what a subject is.

The candidate-kind seam
-----------------------

Everything that differs between one evaluable subject and another lives behind one seam.
:func:`run_one_result` dispatches on ``template.candidate_kind``
**exactly once**, at the top of the cell, and everything after that point — judging, goal-state
recording, usage capture, the cell summary, storage — reads a
:class:`~threetears.evals.kernel.candidate_kind.CandidateOutput`. The protocol is
:mod:`threetears.evals.kernel.candidate_kind`; every implementation belongs to whoever owns its
subject, and reaches the runner as a :class:`KindFactory` on :attr:`RunnerOptions.candidate_kinds`
with its collaborators already bound. A host's kinds live in its own adapter; the ones this
package ships are the judge kind (:mod:`threetears.evals.run.judge_kind`) and the report writer's
(:mod:`threetears.evals.ops.report_writer.writer_kind`).

The host reaches this loop only through the :class:`~threetears.evals.kernel.host.eval_host.EvalHost`
it is handed — its storage, trace sink, cell timeout, failure describer, blocking-I/O executor and
vocabulary — and through the run's options: the kind factories and values such as the rate table, the
metered-call ledger and the judge concurrency. That is what lets any host run a trial through the same
function every other host does.

Result lifecycle
----------------

For each cell:

1. Ask the template's kind's factory for the cell's kind, and refuse a judged run of a kind no judge
   can read before anything is spent.
2. ``prepare`` the candidate. A kind that cannot build one names the termination arm, and the cell is
   recorded as one cleanly-excluded result.
3. ``invoke`` it. The kind reports its output, its mechanical facts, its telemetry and its errors —
   the candidate's own failures and the rig's apart — and, through the cell's sink, what it is waiting
   on and how to read what it has spent so far, so a cell its deadline cancels is still recorded.
   An :class:`~threetears.evals.kernel.host.apparatus.ApparatusError` out of ``prepare`` or
   ``invoke`` is recorded the same way, as that one cell excluded, and the run goes on. A replay miss
   (:class:`~threetears.evals.kernel.host.apparatus.ReplayMiss`), or a judge call's rig fault out of ``invoke``
   (:class:`JudgeCallUnserved`), is recorded the same way and then fails the run, as one in step 4 does.
4. Run the rubric judge, when a judge service is wired and the cell produced something to judge.
5. Build one :class:`~threetears.evals.schema.models.EvalResult`, and one trace document beside it.

A cell cut off before step 5 — by its deadline, its run's cancel, or an apparatus fault — is built
from its sink instead (``_cut_short_cell``): the spend it had reported, its errors with the cut's own
charge, and, when the cut struck the judge phase, the evidence and every score that came back.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import random
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import (
    AbstractContextManager,
    contextmanager,
    nullcontext,
)
from dataclasses import dataclass, field, replace
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Protocol

from threetears.evals.kernel.seeded_draw import SeededDraw
from threetears.evals.kernel.candidate_kind import (
    CandidateKind,
    CandidateKindDefect,
    CandidateOutput,
    CandidatePreparationFailed,
    CellPending,
    CellSink,
    UnknownCandidateKind,
    VariantConfig,
)
from threetears.evals.kernel.capped_completion import call_ceiling, refresh_prices
from threetears.evals.kernel.claims.call_sink import ClaimCallSink
from threetears.evals.kernel.claims.cuts import cut_of
from threetears.evals.kernel.claims.derived import ClaimDerivation, claim_derivations
from threetears.evals.kernel.claims.failures import ClaimGradingFailed
from threetears.evals.kernel.claims.grading import (
    CriterionLoss,
    GradedCriterion,
    claim_payload_bytes,
    criterion_ceiling,
    criterion_fingerprints,
    grade_criterion,
    grade_or_loss,
    refuse_web_without_search,
    stored_claim_evidence,
    stored_claim_tallies,
)
from threetears.evals.kernel.claims.web import SearchBill, query_price, search_bill, send_search
from threetears.evals.kernel.unit_rubric import cut_units, unit_judge_evidence
from threetears.evals.kernel.covariates import (
    count_delivered_turns,
    count_dropped_tool_calls,
    count_refused_tool_attaches,
    count_truncated_rounds,
    derive_covariates,
)
from threetears.evals.kernel.dsl import evaluate_with_detail
from threetears.evals.kernel.errors import JobFenced, StorageError
from threetears.evals.kernel.host.apparatus import ApparatusError, ReplayMiss
from threetears.evals.kernel.host.eval_host import EvalHost
from threetears.evals.kernel.provider import describe_failure
from threetears.evals.schema.completion import CompletionProtocolDefect, CompletionResult, ProviderFailureDescriber
from threetears.evals.run.judge import defect_usage
from threetears.evals.schema.external_spend import ExternalSpend
from threetears.evals.schema.subject import SubjectSnapshot
from threetears.evals.schema.web_search import WebSearch, WebSearchResult
from threetears.evals.kernel.host.timeouts import EvalCellTimeout
from threetears.evals.schema.traces import CellIdentity, CellTrace, TraceSink, bind_cell_identity
from threetears.evals.kernel.identity import DerivedVariantIdentity, resolve_variant_identity
from threetears.evals.kernel.metrics import (
    ACCURACY_MEASURE,
    MATCH_MEASURE,
    MetricDescriptor,
    describe_measure,
    measure_value_misfit,
    undeclarable_host_measures,
)
from threetears.evals.kernel.result_condition import ExclusionCause, trial_exclusion
from threetears.evals.kernel.template_content import template_as_graded
from threetears.evals.schema.models import (
    OUTCOME_DIM_ID,
    TRANSCRIPT_DIM_ID,
    AsyncDelivery,
    BudgetStop,
    BudgetStopCurrency,
    HoldRefusal,
    HoldRefusalCause,
    HoldRefusalPhase,
    CellTermination,
    DIM_NAMESPACE_SEPARATOR,
    ClaimEvidence,
    ClaimGrade,
    ClaimLossRecord,
    ClaimCut,
    ClaimTally,
    CLAIM_TRACE_BYTES,
    ConversationStopCause,
    EvalResult,
    EvalRun,
    EvalTemplate,
    EvalTestCase,
    EvalTrace,
    GoalStateOutcome,
    JudgeCutShort,
    JudgedArtifact,
    JudgeEvidence,
    KnownClaimFailureStep,
    KnownClaimLoss,
    LatencyMetrics,
    PreconditionOutcome,
    RoleUsage,
    RubricScore,
    UnitDimScores,
    UnitScore,
    cell_result_id,
    eval_trace_doc_id,
    scored_dim_ids,
    utc_now_iso,
    WrittenOver,
)
from threetears.evals.kernel.scoring import CellSummary, boundary_dim_names
from threetears.evals.schema.call_ledger import CallLedger
from threetears.evals.schema.world_events import Firings, WorldEvent
from threetears.evals.kernel.world_session import WorldSession
from threetears.evals.kernel.usage_capture import (
    CallUsage,
    ExternalRateTable,
    RoleUsageLedger,
    async_delivery_usage,
    blended_cost_roles,
    cell_cost,
    maybe_billed_usd,
)
from threetears.evals.run.cassette_proxy import CassetteCell, CassetteLane
from threetears.evals.run.executor import CellExecutor, InProcessCellExecutor
from threetears.evals.run.judge_service import (
    JudgeContext,
    JudgeOutcome,
    JudgeRequest,
    JudgeService,
    fold_judge_outcomes,
)
from threetears.evals.run.metering import CellMeter, MeteredCallLedger, MeteredCallTally
from threetears.evals.run.run_document import fault_entry, record_run_faults
from threetears.evals.run.rejudge import settle_pending_claims
from threetears.evals.kernel.offload import run_blocking, wait_through_cancellation
from threetears.evals.kernel.numbers import round_half_even
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.run.budget import AccountExhaustedError, BudgetStoppedError, ModelUnservedError

if TYPE_CHECKING:
    from threetears.evals.kernel.host.world import WorldRegistry
    from threetears.evals.kernel.host.measures import MeasureRegistry
    from threetears.evals.run.budget import CapBreach

log = get_logger(__name__)


#: The per-cell wall-clock ceiling a caller building options by hand gets — see
#: :attr:`RunnerOptions.cell_timeout_s`. A launch whose kind can legitimately run longer raises it.
DEFAULT_CELL_TIMEOUT_S = 600.0


#: Judge calls in flight at once while one result is scored — the code default behind
#: ``eval.judge_concurrency``. Stated here rather than read from the section because the
#: runner takes configuration as values through :class:`RunnerOptions`;
#: a host with a configured setting copies it onto each run's options. See the field's docstring for why 4 and why the phase gathers at all.
DEFAULT_JUDGE_CONCURRENCY = 4


@dataclass(kw_only=True)
class RunnerOptions:
    """The run's own knobs that don't fit on the run document — per-run values, never host wiring.

    What every run of a host shares — its storage, tracing, cell timeout, executor and failure
    describer — is the :class:`~threetears.evals.kernel.host.eval_host.EvalHost` the loop is
    handed. What is here is decided per run: the kinds a launch bound for it, its ceilings and
    rates, its ledger, its probe of the job it runs in, and a test's pinned cell order.
    """

    # Judge calls in flight at once while one result is scored. The 2 + N single-dim calls
    # (transcript axis, outcome axis, one per declared rubric dim) are independent, so the
    # phase gathers them under a semaphore of this width and assembles the scores in
    # dimension order afterwards — see ``judge_dims``. ``1`` reproduces the serial phase
    # exactly. ``start_run`` copies the live ``eval.judge_concurrency`` here per run, which
    # is what makes that setting hot; a caller building options by hand gets the default.
    judge_concurrency: int = DEFAULT_JUDGE_CONCURRENCY
    # Per-cell hard ceiling. Bounds the WHOLE per-result execution (the kind's own work +
    # judging) through the host's cell timeout, so one hung cell is capped here instead of stalling
    # the run to the job's backstop (matrix-adaptive, ~N × this ceiling). When it
    # fires the run proceeds to the rest, and the cell keeps what it had spent and is charged by
    # what it was waiting on: the candidate's turn or its background work FAILS it, the
    # simulator, the judge or the rig EXCLUDES it (``_DEADLINE_CHARGE``). A kind whose own work
    # can legitimately run longer than the default has its launch raise this to match.
    cell_timeout_s: float = DEFAULT_CELL_TIMEOUT_S
    # Measurement-condition probe: returns how many eval jobs are executing
    # right now, INCLUDING this one. The contention that corrupts a latency pool comes from a
    # concurrent JOB — which today means a second RUN, and the job manager is the only thing that
    # can see one — or from this run's own cells running side by side, which the run knows itself
    # (``max_concurrent_cells``). The launch that handed the run to a job manager supplies the probe, per run.
    # What it measures is jobs, not runs, because a non-run job spending on the same provider account
    # would contend exactly as a run does. ``None`` (a direct or test invocation with nothing wired)
    # records no execution_mode at all rather than asserting "serial": nobody looked.
    concurrent_eval_jobs_probe: Callable[[], int] | None = None
    # Rate table for the run's counted external calls — one entry per (provider, unit),
    # resolved ONCE at launch from the operator's declared rates and the providers this
    # run can actually reach. It rides here rather than being read per cell because the
    # rates are hot-reloadable: an operator editing one mid-run would otherwise leave one
    # run's cells measured against two, with only the dollars to tell them apart.
    # ``None`` — the default for any caller that resolved nothing — leaves external calls
    # counted and unpriced, which every cost surface discloses; it is never a claim that
    # the calls were free.
    external_rates: ExternalRateTable | None = None
    # The web search a claim criterion with a web budget checks its nominated claims on (``WebBudget``): a host's port,
    # or a recording of one (``RecordedWebSearch``). Its queries are billed to each cell's ``judge`` role, as rows of
    # their own (provider: the port's identity, unit ``query``), at the rate ``external_rates`` declares for
    # ``(identity, "query")``, else at the port's own ``price_ceiling``. ``None``: no web search, and a template whose
    # criterion declares a web budget is refused at launch; so is an unpriced port under an enforcing cost cap.
    web_search: WebSearch | None = None
    # The run's metered-call ledger — the same object a kind's collaborators declare on every
    # subject they build, so what the dispatcher counts and what the runner reports are one
    # tally rather than two that can disagree. It rides here for the reason
    # ``external_rates`` does, plus one of its own: the ceiling bounds the RUN, and a
    # per-cell object would silently turn it into a per-cell ceiling N times larger.
    # ``None`` — every caller that built its own options, and every non-eval path —
    # leaves metered calls uncounted, which is what those callers already had.
    metered_calls: MeteredCallLedger | None = None
    # Injection seam for the within-run cell shuffle. ``None`` — every production
    # caller — means the order is derived from the run's own id (see
    # :func:`cell_execution_order`), so nothing has to be threaded through the
    # service to make a run reproducible. A test supplies its own
    # :class:`random.Random` when it needs to pin a specific permutation; it is a
    # generator rather than an integer seed so a caller cannot accidentally share
    # one stream between the shuffle and some future use.
    cell_order_rng: random.Random | None = None
    # What the cell order is derived from when it must be shared with other runs: ``None`` — every run launched on its
    # own, and every caller building its own options — derives it from the run's id. An interleaved launch
    # (:data:`~threetears.evals.schema.models.ArmSchedule`) sets its launch group's id on every arm's run, so every
    # arm plays the cases it shares with its siblings in one order and the same case runs on every arm close together
    # (:func:`cell_execution_order`). Recorded by construction, as the run's own id is: the run carries
    # ``launch_group_id`` and ``arm_schedule``.
    cell_order_seed: str | None = None
    # The candidate kinds this run wires, keyed by the name a template carries, each as the
    # factory that builds the kind for one cell (:class:`KindFactory`), with the collaborators the
    # launch bound for this run. Every kind arrives this way: the runner has no way to build a
    # collaborator it has never heard of, and a factory is how a kind is handed the cell it is
    # driving. An empty table wires nothing, so a template naming any kind raises rather than
    # being quietly re-routed.
    candidate_kinds: Mapping[str, KindFactory] = field(default_factory=dict)
    # How many of the run's cells may execute at once. ``1`` — the default for every caller that
    # builds its own options, and what a launch declaring latency under test (``measure_latency``)
    # sets — runs them strictly one after another, so a cell's wall-clock is read with nothing else
    # of its run beside it. Above 1 the run executes its cells concurrently, and every cell it
    # records is stamped measured under concurrency (``execution_mode``), which keeps its latency out
    # of every comparison. :func:`execute_run` narrows it to the run's own matrix, so a run of one
    # cell is serial whatever was asked, and refuses — before a cell's ``prepare`` — a kind declaring a
    # narrower width than the run executes at (``CandidateKind.max_concurrent_cells``), since only the kind
    # knows whether it is safe beside itself.
    max_concurrent_cells: int = 1
    # What runs the cells (:class:`~threetears.evals.run.executor.CellExecutor`): a host's own pool or
    # queue, or ``None`` for the in-process default, which covers serial and concurrent alike.
    cell_executor: CellExecutor | None = None
    # The order the run's cases are played in, case by case, every repeat of a case before the next case
    # (:func:`cell_execution_order`): a comparison whose reading is committed to an order of its cases before any
    # answer is seen (the quick path's, :func:`~threetears.evals.analysis.bundle.trials.committed_order`). ``None``,
    # every other run, shuffles the whole matrix.
    case_order: Sequence[str] | None = None
    # Set, the run starts no further cell: the cells running finish and are recorded, and the run ends cancelled
    # (``asyncio.CancelledError``, raised once they have) where it left a cell unstarted, and completes where every
    # cell had started. A run's first cancel sets it (``EvalJobManager.cancel_job``, through its launch group's
    # :meth:`~threetears.evals.run.launch.LaunchGroup.drains`), as a comparison's first interrupt does
    # (:meth:`~threetears.evals.run.launch.LaunchGroup.stop_starting`); a further cancel of the run's job cuts at once.
    # ``None`` never drains.
    stop_starting: asyncio.Event | None = None

    def __post_init__(self) -> None:
        """Refuse a width no run can execute at.

        :raises ValueError: ``max_concurrent_cells`` is below 1.
        """
        if self.max_concurrent_cells < 1:
            raise ValueError(
                f"a run executes at least one cell at a time; got max_concurrent_cells={self.max_concurrent_cells}"
            )


@dataclass(frozen=True)
class CellContext:
    """What the runner knows about one cell when it asks a kind's factory for the cell's kind.

    Handed to a :class:`KindFactory` once per cell, before ``prepare``. Everything on it is the
    engine's own vocabulary: the host the cell runs for (its failure describer, its world), the
    scenario and the case, the cell's coordinates, its opening measurement-conditions sample and
    the run's options — the rate table, the metered-call ledger and the conditions probe a kind's
    own measurement reads.

    :ivar host: The host the run belongs to.
    :ivar template: The scenario being run.
    :ivar test_case: The cell's case.
    :ivar eval_run_id: The run this cell belongs to.
    :ivar k_iteration: Which repetition this cell is.
    :ivar concurrent_eval_jobs: The cell's opening measurement-conditions sample, which a kind that
        keeps sampling through its own work samples against.
    :ivar options: The run's options.
    """

    host: EvalHost
    template: EvalTemplate
    test_case: EvalTestCase
    eval_run_id: str
    k_iteration: int
    concurrent_eval_jobs: int | None
    options: RunnerOptions


class KindFactory(Protocol):
    """Builds the candidate kind for one cell.

    The one shape a kind reaches the runner in (:attr:`RunnerOptions.candidate_kinds`). A host
    binds the kind's collaborators when it builds the factory — a client, a subject factory, the
    host's own subject object — and the runner supplies the cell. A kind that needs nothing per
    cell returns the same instance every time, which :class:`~threetears.evals.kernel.candidate_kind.CandidateKind`
    permits because it holds no state between cells.
    """

    def __call__(self, context: CellContext) -> CandidateKind:
        """Return the kind that drives this cell.

        :param context: The cell, as the runner knows it.
        """
        ...  # pragma: no cover — protocol


class CellOutcome(NamedTuple):
    """The two documents one eval cell produces.

    They are separate because ``trace`` and ``otel_trace`` are most of a stored
    result's bytes and no list, aggregate or cost path reads them — so the analysis
    record stays narrow and the payload lives in a sibling
    :class:`~threetears.evals.schema.models.EvalTrace` keyed by the result's id.

    A :class:`~typing.NamedTuple` rather than a dataclass so a caller that only wants
    the result can unpack and ignore the rest (``result, _ = await run_one_result(...)``)
    while the fields stay named and typed.
    """

    result: EvalResult
    #: Always present, even when empty — a cell that recorded nothing still produced a
    #: definite answer about what it recorded. :meth:`EvalStorage.save_eval_result`
    #: declines to write an empty one rather than making that decision here.
    trace: EvalTrace


class EveryCellApparatusFailedError(RuntimeError):
    """Raised by :func:`execute_run` when an apparatus fault excluded every cell of the run.

    Each cell is recorded and persisted first, as any excluded cell is; this is raised after the
    last one, so the job manager files the run ``failed`` with the faults as its error. A rig that
    failed every cell measured nothing, and an operator has to repair it before a relaunch can.

    :ivar total: The cells the run produced, every one excluded.
    :ivar faults: Each cell's apparatus message, in execution order.
    """

    def __init__(self, total: int, *, faults: Sequence[str]) -> None:
        """Record how many cells the rig excluded and why.

        :param total: The cells the run produced.
        :param faults: Each cell's apparatus message.
        """
        self.total = total
        self.faults = list(faults)
        distinct = list(dict.fromkeys(self.faults))
        shown = "; ".join(distinct[:3]) + (f"; and {len(distinct) - 3} more" if len(distinct) > 3 else "")
        super().__init__(
            f"the eval apparatus failed every one of the run's {total} cell(s), so the run measured nothing — "
            f"repair the rig before relaunching: {shown}"
        )


class JudgeCallUnserved(Exception):
    """A judge call the rig could not serve, raised out of ``invoke`` by a kind whose candidate is itself a judge.

    An :class:`~threetears.evals.kernel.host.apparatus.ApparatusError` out of ``invoke`` excludes that one cell and the
    run goes on: a later cell may meet a working rig. A judge call's is not a cell's alone. A replayed judge whose
    recording holds no call for the prompt (its prompt moved since it was recorded) fails the run naming the call
    wherever it is asked (owner ruling, #1162), so a replay never reads on fewer judgments in silence: the run's scoring
    judge fails it in the judge phase, and the judge kind, whose trial asks the judge under test, wraps the fault in
    this. It is not itself an ``ApparatusError``, so the exclusion around ``invoke`` lets it pass; :func:`execute_run`
    records the cell ``apparatus_failed`` naming :attr:`fault`, and raises the fault, as it raises the scoring judge's.

    :ivar fault: What the rig raised, naming the call it could not serve.
    """

    def __init__(self, fault: ApparatusError) -> None:
        """Carry the rig's fault.

        :param fault: What the judge's client raised.
        """
        self.fault = fault
        super().__init__(f"{type(fault).__name__}: {fault}")


#: How many cells in a row, as a run records them, must find its candidate's model not served before the run stops
#: (:class:`~threetears.evals.run.ModelUnservedError`). A provider's "not served" is deterministic for a retired model,
#: so a few in a row prove it, and three keep one stray routing answer from stopping an arm a served model would have
#: measured. Waiting for them costs next to nothing: the provider refuses each call before serving it, and no cell
#: that meets it is judged. A run that ends holding any cell that met it, short of a run of three, still ends stopped,
#: so those cells are taken up again once the model is served.
_UNSERVED_CIRCUIT_CELLS: Final = 3

#: How many distinct exclusion errors a :class:`NothingMeasuredError` quotes, and how much of each.
_QUOTED_ERRORS = 3
_QUOTED_ERROR_CHARS = 400

#: How a :class:`NothingMeasuredError` opens, and so how the ``error_details`` entry the job manager writes for it
#: opens: what a reader of a stored run (a sweep settling its arms) tells that fault apart by.
NOTHING_MEASURED_FAULT: Final = "the run measured nothing"


class NothingMeasuredError(RuntimeError):
    """Raised by :func:`execute_run` when every cell of the run was excluded for a fault outside the candidate.

    The sibling of :class:`EveryCellApparatusFailedError` for any ``infra`` exclusion
    (:func:`~threetears.evals.kernel.result_condition.trial_exclusion`) the harness recorded on the cell
    (``infra_error``): a provider that declined every call (a rate limit or an overload that lasted the run, or an
    OpenRouter model no allowed provider serves), a candidate that could not be built, or a mix of those with
    apparatus faults. Each cell is recorded and persisted first; this is raised after the last one, so the job
    manager files the run ``failed`` with the cells' own errors as its reason. A run that measured nothing is a setup
    fault to fix before a relaunch, not a run that finished.

    Not this: a run lost only to judge-call errors (``judge_error`` alone), which a re-judge recovers without paying
    for the candidate again; nor a run lost entirely to a judge that could not tell, or to judge replies cut off at
    their cap, which are the judge's reading of evidence the run did measure.

    :ivar total: The cells the run produced, every one excluded.
    :ivar errors: Each cell's error, in execution order.
    """

    def __init__(self, total: int, *, errors: Sequence[str]) -> None:
        """Record how many cells were excluded and why, quoting the distinct errors, each bounded.

        :param total: The cells the run produced.
        :param errors: Each cell's error.
        """
        self.total = total
        self.errors = list(errors)
        distinct = list(dict.fromkeys(self.errors))
        quoted = [
            error if len(error) <= _QUOTED_ERROR_CHARS else error[: _QUOTED_ERROR_CHARS - 1] + "…"
            for error in distinct[:_QUOTED_ERRORS]
        ]
        more = len(distinct) - _QUOTED_ERRORS
        shown = "; ".join(quoted) + (f"; and {more} more" if more > 0 else "")
        super().__init__(
            f"{NOTHING_MEASURED_FAULT}: every one of its {total} cell(s) was excluded for a fault outside the "
            f"candidate, so fix what the errors name before relaunching: {shown}"
        )


#: Whose failure a cell deadline is, by what was pending when it struck, and how the message
#: names it: a failure is charged to whoever caused it.
#:
#: The candidate's own turn and the background work it started are the configuration under
#: test — the model a background tool runs on is a setting of it, as the candidate's model is
#: — so a
#: deadline spent waiting on either FAILS the cell. The simulator, the judge and the apparatus
#: are the rig, so a deadline spent on one of them EXCLUDES it. The charge lands on the error
#: field ``classify_result`` already reads, so there is one classification, not two.
#:
#: ``background_work`` charges the candidate because the background work a kind reports in flight
#: runs on a model of the configuration's: a tool whose background work runs no model the
#: configuration sets would need its own arm.
#:
#: ``judge`` is the rig too, and lands on the judge's own field rather than ``infra_error``: by then
#: the candidate's work has finished and been paid for, so the deadline is charged to each dim it
#: cut off (``judge_error``, which excludes the cell exactly as an infra error does) and the cell
#: keeps its evidence and the scores that came back. That is what lets a re-judge recover it — an
#: infra error is permanent, and a re-judge clears only the judge's.
_DEADLINE_CHARGE: dict[CellPending, tuple[Literal["candidate", "infra", "judge"], str]] = {
    "apparatus": ("infra", "the eval apparatus"),
    "candidate": ("candidate", "the candidate's turn"),
    "background_work": ("candidate", "background work the candidate started"),
    "simulator": ("infra", "the simulated user"),
    "judge": ("judge", "the judge"),
}


@dataclass
class _ErrorLedger:
    """Accumulates a cell's errors, categorized candidate-vs-infra at the source.

    Replaces the flat ``error_details`` list so scoring can classify structurally:
    a **candidate** error is a model the candidate's configuration
    runs failing — its own turn model, or the model its background work runs on (→ fail); an **infra**
    error is a harness/delivery failure (→ exclude). A cell's deadline lands on whichever
    side :data:`_DEADLINE_CHARGE` names for what it struck. Categorizing here, at each append site, avoids re-parsing a joined
    string later (fragile-parse rule). ``combined`` reproduces the old
    ``runner_error`` display string (candidate details first, then infra).
    """

    candidate: list[str] = field(default_factory=list)
    infra: list[str] = field(default_factory=list)
    #: An apparatus fault was recorded — the measuring rig broke, so nothing this cell
    #: produces from here on is evidence about the candidate. Read by the cell loop to
    #: stop driving turns; see :meth:`add_apparatus` for why it is a flag and not a
    #: substring search over ``infra``.
    apparatus_failed: bool = False
    #: The apparatus fault was the calling ACCOUNT being refused, as the kind reported it
    #: (``CandidateOutput.account_refused``, read by :meth:`of`). Carried out of the cell to
    #: stop the whole run: every later call is behind the same key.
    account_refused: bool = False
    #: The candidate's call named a model its provider does not serve, as the kind reported it
    #: (``CandidateOutput.model_unserved``, read by :meth:`of`). The cell is never judged, and the
    #: run loop counts it toward the circuit that stops a run its model is not served for.
    model_unserved: bool = False
    #: The candidate's failure was its own code raising, as the kind reported it (``CandidateOutput.code_raised``).
    #: Cleared by any candidate error recorded after, which is then a cause beside it the flag does not name.
    code_raised: bool = False

    @classmethod
    def of(cls, candidate: CandidateOutput | None) -> _ErrorLedger:
        """The ledger a kind's report amounts to — empty when it reported nothing.

        :param candidate: What the kind returned, or a reading of what it had so far, or ``None``.
        :return: A fresh ledger holding the report's errors and its account refusal.
        """
        if candidate is None:
            return cls()
        return cls(
            candidate=list(candidate.candidate_errors),
            infra=list(candidate.infra_errors),
            account_refused=candidate.account_refused,
            model_unserved=candidate.model_unserved,
            code_raised=candidate.code_raised,
        )

    def add_candidate(self, msg: str) -> None:
        """Record a candidate-attributable error: a model the configuration runs failed, not its account.

        The candidate's own turn model, or a model its configuration sets for a tool it
        drives in the background.
        """
        self.candidate.append(msg)
        self.code_raised = False

    def add_infra(self, msg: str) -> None:
        """Record a harness/infra error (factory, simulator, delivery, a timeout charged to the rig)."""
        self.infra.append(msg)

    def add_apparatus(self, msg: str) -> None:
        """Record an apparatus fault: infra for scoring, plus a flag that stops the cell.

        Infra, because the scoring question is the same one — a broken rig is not the
        candidate's failure and must not be scored as one. The extra flag is what makes
        it *stop*, and that matters for a reason the classification alone does not cover:
        :func:`~threetears.evals.kernel.result_condition.classify_result` gives ``candidate_error``
        precedence over ``infra_error``, so a cell that keeps driving turns after the rig
        broke can pick up a candidate LLM error and be relabelled a candidate failure —
        a harness fault attributed to the candidate. It also stops paying for turns whose
        output cannot be scored, and stops a deterministic fault (a malformed seed, a
        cassette miss) re-firing every remaining turn.

        A flag rather than a prefix search over ``infra``: the parse-the-string version is
        the fragile-parse rule this ledger's categories exist to retire.
        """
        self.infra.append(f"apparatus: {msg}")
        self.apparatus_failed = True

    @property
    def account_refusal(self) -> str | None:
        """The cell's infra errors when the calling account was refused, else None — what stops the run.

        Never ``None`` for a refused account: the flag arrives with the kind's report, and
        ``CandidateOutput`` refuses it without an infra entry, so the run loop reads this one
        property rather than the flag and the message separately.
        """
        return self.infra_error if self.account_refused else None

    @property
    def unserved_model(self) -> str | None:
        """The cell's infra errors when its candidate's model is not served, else None — what the circuit counts.

        Never ``None`` for such a cell, for the reason :attr:`account_refusal` gives: ``CandidateOutput`` refuses the
        flag without an infra entry.
        """
        return self.infra_error if self.model_unserved else None

    @property
    def candidate_error(self) -> str | None:
        """Joined candidate errors, or None if there were none."""
        return "; ".join(self.candidate) or None

    @property
    def infra_error(self) -> str | None:
        """Joined infra errors, or None if there were none."""
        return "; ".join(self.infra) or None

    @property
    def combined(self) -> str | None:
        """All errors joined for human display (``EvalResult.runner_error``)."""
        return "; ".join(self.candidate + self.infra) or None


@dataclass(frozen=True)
class _JudgePhase:
    """One cell's judge phase as it began: what the judge reads, and every dim it asks.

    :ivar judged_artifact: The kind's declaration, which picked the axes.
    :ivar evidence: What the kind rendered for its judge.
    :ivar dims: Every dim the phase asks, in the order it asks them (:func:`scored_dim_ids`).
    :ivar judge_config_ids: What asks each of them — its config's id, or the built-in prompt's identity
        (:meth:`JudgeService.judge_config_ids`) — recorded for every dim, so one whose call raised or was
        cut off with its cell still says which judge it was to be asked by.
    """

    judged_artifact: JudgedArtifact
    evidence: JudgeEvidence
    dims: tuple[str, ...]
    judge_config_ids: Mapping[str, str]
    #: The asked dims on the boundary axis (guardrails), stamped onto a can't-tell as a score's axis is.
    boundary_dims: frozenset[str] = frozenset()
    #: The cell's claim evidence, whose units each unit dimension is asked once each; ``None`` when the template
    #: declares no unit dimension.
    units: ClaimEvidence | None = None
    #: Each unit dimension the phase asks, in the template's order.
    unit_dims: tuple[str, ...] = ()
    #: What asks each unit dimension's units (:meth:`JudgeService.unit_judge_config_ids`).
    unit_config_ids: Mapping[str, str] = field(default_factory=dict)
    #: Why no unit is asked though the cut holds some: the trace could not store what they would be judged on
    #: (:func:`_over_the_trace`). Each unit then records it as why it has no score. ``None`` when the units are asked.
    units_lost: str | None = None

    @property
    def asked_units(self) -> ClaimEvidence | None:
        """The evidence whose units are asked, priced and sent: none where they are lost before any call."""
        return None if self.units_lost is not None else self.units

    @property
    def unit_calls(self) -> dict[str, tuple[str, int]]:
        """Every unit call the phase asks, by the key its outcome is settled under (:func:`unit_call_key`): its
        dimension and its unit, the dimensions in order and each one's units in order."""
        if self.asked_units is None:
            return {}
        units = cut_units(self.asked_units)
        return {unit_call_key(dim, unit): (dim, unit) for dim in self.unit_dims for unit in units}


def _over_the_trace(evidence: ClaimEvidence, *, eval_run_id: str, test_case_id: str, loses: str) -> int | None:
    """How many bytes ``evidence`` takes where that alone is past what a trace holds, so nothing judged on it could be
    stored beside it; ``None`` where it fits.

    The one check both its readers make before they pay for a call: the claim criteria's phase, and a unit dimension's
    units. Text maps are left out of the count, as every cap decision leaves them out: they yield when it is stored
    (:func:`~threetears.evals.kernel.claims.grading.stored_claim_evidence`).

    :param evidence: The cell's claim evidence.
    :param eval_run_id: The run, for the log line.
    :param test_case_id: The case, likewise.
    :param loses: What the cell loses for it, as the log line says it.
    :return: The bytes, past :data:`~threetears.evals.schema.models.CLAIM_TRACE_BYTES`; or ``None``.
    """
    if (held := claim_payload_bytes(evidence, {})) <= CLAIM_TRACE_BYTES:
        return None
    log.warning(
        "Eval run %s: case=%s's claim evidence takes %d bytes, past CLAIM_TRACE_BYTES (%d); %s",
        eval_run_id,
        test_case_id,
        held,
        CLAIM_TRACE_BYTES,
        loses,
    )
    return held


def _unit_phase_fields(
    template: EvalTemplate,
    judge_service: JudgeService,
    claims: ClaimEvidence | None,
    *,
    eval_run_id: str,
    test_case_id: str,
) -> dict[str, Any]:
    """A judge phase's unit fields: the evidence whose units the template's unit dimensions are asked once each.

    :param template: The run's template.
    :param judge_service: The run's judge.
    :param claims: The cell's claim evidence, which :func:`_hold_to_claim_criteria` holds present under unit
        dimensions for output that is judged.
    :param eval_run_id: The run, for the log line a cut the trace cannot hold writes.
    :param test_case_id: The case, likewise.
    :return: ``units``, ``unit_dims`` and ``unit_config_ids``, and ``units_lost`` where the trace could not hold what
        the units would be judged on; none for a template with no unit dimension.
    """
    if not template.unit_rubric or claims is None:
        return {}
    held = _over_the_trace(
        claims, eval_run_id=eval_run_id, test_case_id=test_case_id, loses="no unit of it is judged, each recorded lost"
    )
    return {
        "units": claims,
        "units_lost": None
        if held is None
        else f"not judged: the cell's claim evidence takes {held} bytes and its trace holds {CLAIM_TRACE_BYTES} "
        "(CLAIM_TRACE_BYTES), so what its units would be judged on could not be stored; have the kind shorten its "
        "documents, its segments or its unit material",
        "unit_dims": tuple(dim.name for dim in template.unit_rubric),
        "unit_config_ids": judge_service.unit_judge_config_ids(template.unit_rubric),
    }


def unit_call_key(dim: str, unit: int) -> str:
    """The key a unit dimension's call on one unit is settled under beside the dims' calls (:func:`judge_dims`):
    ``<dim>.<unit>``, which no dimension's name can be, since a name holds exactly one ``.``.

    :param dim: The unit dimension.
    :param unit: The unit.
    :return: The key.
    """
    return f"{dim}{DIM_NAMESPACE_SEPARATOR}{unit}"


class _JudgeRecord(NamedTuple):
    """What a cell's judge phase leaves on its result, however the phase ended."""

    transcript_score: RubricScore | None
    outcome_score: RubricScore | None
    rubric_scores: list[RubricScore]
    #: Mirrors the outcome axis's reasoning — the holistic "did it work" signal.
    judge_reasoning: str
    judge_config_ids: dict[str, str]
    #: ``"<dim>: <error>"`` for each dim that failed or did not finish, joined; ``None`` when none.
    judge_error: str | None
    judge_cannot_tell: dict[str, str]
    #: The can't-tell dims on the boundary axis, sorted.
    judge_cannot_tell_boundary: list[str]
    #: The judge role's rows, for the calls that returned — what the result's cost reads them from.
    usage: list[RoleUsage]
    #: dim -> the reply the provider cut short, for each dim ``judge_error`` names for that cause.
    judge_cut_short: dict[str, JudgeCutShort]
    #: Whether the run's cost cap had too little left for the phase, so it asked nothing it had not asked already
    #: (``EvalResult.judging_set_aside``).
    set_aside: bool = False
    #: What the cell's claim criteria left, once they were graded; ``None`` for a cell no criterion graded.
    claims: _ClaimsRecord | None = None
    #: What each unit dimension's judge left on each unit (``EvalResult.unit_scores``); empty when none was asked.
    unit_scores: Mapping[str, UnitDimScores] = MappingProxyType({})
    #: The claim evidence the unit dimensions read, kept on the trace; ``None`` when none was asked.
    unit_evidence: ClaimEvidence | None = None


@dataclass(frozen=True)
class _ClaimsRecord:
    """What a cell's claim criteria leave on its result and its trace, however the claims phase ended.

    :ivar evidence: The claim evidence the kind rendered, stored on the trace; ``None`` when it alone outgrew the
        trace's cap, and every criterion was lost to it.
    :ivar tallies: criterion -> its counts, for each criterion that graded the cell (``EvalResult.claim_tallies``).
    :ivar failures: criterion -> why the cell lost it, for each other (``EvalResult.claim_failures``).
    :ivar failure_steps: criterion -> the claim step that raised its loss, for each lost criterion whose loss a claim
        step raised (``EvalResult.claim_failure_steps``).
    :ivar grades: criterion -> its grade, for each tallied criterion (``EvalTrace.claim_grades``).
    :ivar fingerprints: criterion -> the fingerprint of its definition, for every criterion the phase was due
        (``EvalResult.claim_fingerprints``).
    :ivar cut: The cut the cell's tallies are counted under, its evidence's own (``EvalResult.claim_cut``): recorded
        however the phase ended, so a cell that lost every criterion still says how it was cut, and a run that lost a
        criterion on every cell pools with its siblings cut the same way.
    :ivar losses: criterion -> its calls and the failure that lost it, for each criterion that lost the cell or lost a
        step while it ran and made a call (``EvalTrace.claim_losses``).
    """

    evidence: ClaimEvidence | None
    tallies: Mapping[str, ClaimTally]
    failures: Mapping[str, KnownClaimLoss]
    grades: Mapping[str, ClaimGrade]
    fingerprints: Mapping[str, str]
    cut: ClaimCut
    losses: Mapping[str, ClaimLossRecord] = field(default_factory=dict)
    failure_steps: Mapping[str, KnownClaimFailureStep] = field(default_factory=dict)


@dataclass
class _ClaimsPhase:
    """One cell's claims phase as it runs: what it grades, and what each criterion has left so far.

    Kept on the cell's sink, so a deadline striking inside a criterion still has every criterion already graded, the
    calls already billed, and the evidence, and names each criterion that did not finish.

    :ivar evidence: The claim evidence the kind rendered.
    :ivar criteria: Every criterion the phase grades, in the template's order.
    :ivar tallies: criterion -> its counts, as each lands.
    :ivar failures: criterion -> its loss, as each is lost.
    :ivar failure_steps: criterion -> the claim step that raised its loss, as each is lost to one.
    :ivar grades: criterion -> its grade, as each lands.
    :ivar billed: Every completion a claims call returned, in order: what the cell's judge rows fold in beside its
        dims' calls.
    :ivar fingerprints: criterion -> the fingerprint of its definition, for every criterion the phase grades: what the
        cell records whether the criterion is graded or lost, so a re-judge can tell it would grade the same.
    :ivar sinks: criterion -> where its steps write each call as it returns, for each criterion that began asking:
        read however the criterion ended (graded, lost, or cut by the deadline), since a lost criterion's grade, and
        the calls on it, never returned.
    """

    evidence: ClaimEvidence
    criteria: tuple[str, ...]
    fingerprints: Mapping[str, str]
    tallies: dict[str, ClaimTally] = field(default_factory=dict)
    failures: dict[str, KnownClaimLoss] = field(default_factory=dict)
    failure_steps: dict[str, KnownClaimFailureStep] = field(default_factory=dict)
    grades: dict[str, ClaimGrade] = field(default_factory=dict)
    billed: list[object] = field(default_factory=list)
    #: Every search a claims grade sent to the run's web port, in order: what the cell's judge rows fold in as rows of
    #: their own, beside the calls.
    searched: list[SearchBill] = field(default_factory=list)
    #: Whether the evidence is stored on the trace: False once it alone outgrew the trace's cap.
    stored: bool = True
    #: Whether the phase has begun, after the dims. A cell is due its claims phase before its dims are judged, so a
    #: cut striking while they are still judged loses every criterion too, never leaving one unrecorded.
    begun: bool = False
    #: criterion -> its grade and tally as its truth step left them, its ground step lost to the deadline, kept while
    #: the ground step runs: a deadline striking there costs that criterion groundedness alone, as every other way a
    #: ground step fails does, since how long the ground step takes grows with what the arm fetched.
    provisional: dict[str, GradedCriterion] = field(default_factory=dict)
    #: The provider's refusal of the calling account on a claims call, in its description, once one was refused: what
    #: stops the run after the cell, as a judge dimension's refusal does, since every later call meets the same key.
    account_refusal: str | None = None
    sinks: dict[str, ClaimCallSink] = field(default_factory=dict)

    def record(self, *, unfinished: KnownClaimLoss | None = None) -> _ClaimsRecord:
        """What the phase leaves, every criterion that did not finish lost as ``unfinished``.

        :param unfinished: The loss of a criterion neither graded nor lost; ``None`` asserts every one finished.
        :return: The record.
        :raises RuntimeError: ``unfinished`` is ``None`` and a criterion did not finish: the phase dropped one, which
            no record may hide.
        """
        cut = [name for name in self.criteria if name not in self.tallies and name not in self.failures]
        if cut and unfinished is None:
            raise RuntimeError(f"the claims phase left criteria {', '.join(cut)} neither graded nor lost")
        # A deadline inside a ground step leaves that criterion its truth: kept as its truth step left it.
        kept = {name: self.provisional[name] for name in cut if unfinished == "deadline" and name in self.provisional}
        cut = [name for name in cut if name not in kept]
        failures = {**self.failures, **dict.fromkeys(cut, unfinished)} if cut else dict(self.failures)
        lost = {name: loss for name, loss in failures.items() if loss is not None}
        grades = {**self.grades, **{name: graded.grade for name, graded in kept.items()}}
        # Every cap was decided without the documents' text maps; where the trace would not also hold them, they are
        # dropped as a whole and the drop recorded on the evidence and every tally, never silently.
        evidence = stored_claim_evidence(self.evidence, grades)
        return _ClaimsRecord(
            evidence=evidence if self.stored else None,
            tallies=stored_claim_tallies(
                {**self.tallies, **{name: graded.tally for name, graded in kept.items()}}, evidence
            ),
            failures=lost,
            # A criterion cut unfinished was lost by no claim step, so only a step that raised names one.
            failure_steps={name: step for name, step in self.failure_steps.items() if name in lost},
            grades=grades,
            fingerprints=dict(self.fingerprints),
            cut=cut_of(self.evidence),
            losses={
                name: record
                for name, sink in self.sinks.items()
                if (record := sink.kept(lost=name in lost, grade=grades.get(name))) is not None
            },
        )


def _judge_record(
    phase: _JudgePhase,
    outcomes: Sequence[tuple[str, JudgeOutcome]],
    *,
    unfinished: str | None = None,
    set_aside: bool = False,
) -> _JudgeRecord:
    """Fold a judge phase's returned calls into what the result stores, naming any dim that did not finish.

    One fold for every way the phase ends — every call returned, the phase raised, or the cell was
    cut off mid-phase — so a paid score is kept whichever it was. Outcomes are put in the phase's
    own dim order first, whatever order they arrived in, so a cut-off phase's scores sit where a
    finished one's would.

    :param phase: The phase as it began.
    :param outcomes: ``(dim_id, outcome)`` for each call that returned.
    :param unfinished: Why a dim with no returned call did not finish. ``None`` asserts every call
        returned.
    :param set_aside: Whether the run's cost cap kept the dims that did not finish from being asked.
    :return: The record.
    :raises RuntimeError: ``unfinished`` is ``None`` and a dim the phase asks returned no call — the
        judge phase dropped one, which no record may hide.
    """
    unit_calls = phase.unit_calls
    first_index = {dim: index for index, dim in reversed(list(enumerate(phase.dims)))}
    settled = sorted(
        (pair for pair in outcomes if pair[0] not in unit_calls),
        key=lambda pair: first_index.get(pair[0], len(phase.dims)),
    )
    returned = Counter(dim for dim, _ in settled)
    cut: list[str] = []
    for dim in phase.dims:
        if returned[dim]:
            returned[dim] -= 1
        else:
            cut.append(dim)
    unit_outcomes = {key: outcome for key, outcome in outcomes if key in unit_calls}
    if (cut or len(unit_outcomes) < len(unit_calls)) and unfinished is None:
        unasked = cut + [key for key in unit_calls if key not in unit_outcomes]
        raise RuntimeError(f"the judge phase returned no call for {', '.join(unasked)}")
    folded = fold_judge_outcomes(settled)
    axes = {dim: outcome for dim, outcome in settled if dim in (TRANSCRIPT_DIM_ID, OUTCOME_DIM_ID)}
    transcript = axes.get(TRANSCRIPT_DIM_ID)
    outcome = axes.get(OUTCOME_DIM_ID)
    outcome_score = outcome.score if outcome is not None else None
    errors = [*folded.errors, *((dim, unfinished) for dim in cut if unfinished is not None)]
    return _JudgeRecord(
        transcript_score=transcript.score if transcript is not None else None,
        outcome_score=outcome_score,
        rubric_scores=[oc.score for dim, oc in settled if dim not in axes and oc.score is not None],
        judge_reasoning=outcome_score.reasoning if outcome_score is not None else "",
        # Every dim the phase asked, whatever became of its call: a dim whose call raised or was cut off names the
        # judge it was to be asked by, so a re-judge of it can tell whether today's judge is that one.
        judge_config_ids={
            **{dim: phase.judge_config_ids[dim] for dim in phase.dims if dim in phase.judge_config_ids},
            **folded.config_ids,
        },
        judge_error="; ".join(f"{dim}: {error}" for dim, error in errors) or None,
        judge_cannot_tell=folded.cannot_tell,
        judge_cannot_tell_boundary=sorted(dim for dim in folded.cannot_tell if dim in phase.boundary_dims),
        # Every call that returned is billed in the judge rows, the unit dimensions' with the dims'.
        usage=fold_judge_outcomes(list(outcomes)).usage if unit_outcomes else folded.usage,
        judge_cut_short=folded.cut_short,
        # The cap setting aside unit calls is the units' to record (each one's error), and the cell's only where
        # nothing of it was judged, as the gate counts it (:func:`_judge_one_call_at_a_time`).
        set_aside=set_aside and (bool(cut) or not outcomes),
        unit_scores=_unit_scores(phase, unit_outcomes, unfinished=unfinished),
        # Stored as the claims phase stores it: without its text maps where the trace would not hold them too.
        unit_evidence=None
        if phase.asked_units is None or not phase.unit_dims
        else stored_claim_evidence(phase.asked_units, {}),
    )


def _unit_scores(
    phase: _JudgePhase, outcomes: Mapping[str, JudgeOutcome], *, unfinished: str | None
) -> dict[str, UnitDimScores]:
    """What each unit dimension's judge left on each unit, from the unit calls that returned.

    A unit whose call returned an error, or did not return because the phase was cut or set aside (``unfinished``),
    records why; a unit is never dropped. A unit's failure is the unit's, never a judge error on the cell.

    :param phase: The phase as it began.
    :param outcomes: Each returned unit call's outcome, by its key (:func:`unit_call_key`).
    :param unfinished: Why a unit call that did not return did not finish.
    :return: ``{dim: its units}``, for every unit dimension the phase asked.
    """
    if phase.units is None or not phase.unit_dims:
        return {}
    if phase.units_lost is not None:
        lost = tuple(UnitScore(unit=unit, error=phase.units_lost) for unit in cut_units(phase.units))
        return {
            dim: UnitDimScores(
                segmentation=phase.units.segmentation, judge_config_id=phase.unit_config_ids[dim], units=lost
            )
            for dim in phase.unit_dims
        }
    units: dict[str, list[UnitScore]] = {dim: [] for dim in phase.unit_dims}
    for key, (dim, unit) in phase.unit_calls.items():
        outcome = outcomes.get(key)
        if outcome is None:
            units[dim].append(UnitScore(unit=unit, error=unfinished or "the call did not return"))
        elif outcome.score is not None:
            units[dim].append(UnitScore(unit=unit, score=outcome.score))
        elif outcome.cannot_tell is not None:
            units[dim].append(UnitScore(unit=unit, cannot_tell=outcome.cannot_tell))
        else:
            units[dim].append(UnitScore(unit=unit, error=outcome.error or "the judge returned no score"))
    return {
        dim: UnitDimScores(
            segmentation=phase.units.segmentation,
            judge_config_id=phase.unit_config_ids[dim],
            units=tuple(units[dim]),
        )
        for dim in phase.unit_dims
    }


def _declared_cell_width(kind: object) -> int | None:
    """How many cells ``kind`` declares it is safe to drive at once
    (:attr:`~threetears.evals.kernel.candidate_kind.CandidateKind.max_concurrent_cells`).

    :param kind: A candidate kind.
    :return: The declared width; ``None`` for a kind declaring no limit of its own; ``1`` for a kind that declares
        nothing, which is the safe width — a kind is never run wider than it said it can be.
    :raises TypeError: The declaration is neither ``None`` nor an ``int`` of at least 1.
    """
    declared = getattr(kind, "max_concurrent_cells", 1)
    if declared is None:
        return None
    if isinstance(declared, bool) or not isinstance(declared, int) or declared < 1:
        raise TypeError(
            f"{type(kind).__name__} declares max_concurrent_cells={declared!r}; a kind declares the most cells it can "
            "drive at once as an int of at least 1, or None for no limit of its own"
        )
    return declared


def _refuse_an_unusable_amount(amount: float | None, *, what: str) -> None:
    """Refuse a dollar amount no cap can count: a negative one, or one that is not finite."""
    if amount is None:
        return
    if isinstance(amount, bool) or not isinstance(amount, int | float) or not math.isfinite(amount) or amount < 0:
        raise ValueError(f"{what} is a finite amount of US dollars, 0 or more; got {amount!r}")


#: The judge error a dim the run's cost cap kept from being asked stores: the cell is set aside, never scored low,
#: and its judging is taken up by a re-judge, which reads the evidence the cell stored. It names no cause: the run's
#: stop line gives the cause its cost cap record holds.
_JUDGING_SET_ASIDE = "not judged: the run's cost cap set this cell's judging aside (a re-judge takes it up)"


@dataclass(frozen=True)
class _RefusedHold:
    """The hold the run's cost cap refused when it set a cell's judging or a claim criterion aside.

    :ivar usd: The hold the phase asked for: its price ceiling, every attempt included; None for a phase the judge
        could not price, which is sent one call at a time.
    :ivar criterion: The claim criterion whose hold it was; None for the cell's rubric dims.
    :ivar counted: Whether the cap's reading that refused it counted ``usd`` beside what had been spent: True for a
        priced phase refused when it asked to be admitted; False for a call of a phase sent one call at a time (its
        hold, where it had one, was admitted earlier and is not in what the refusal counted).
    """

    usd: float | None
    criterion: str | None = None
    counted: bool = False


class _OnSetAside(Protocol):
    """What a :class:`_JudgingGate` tells the run when the cap refuses a cell's judging (:meth:`_JudgingGate.set_aside`)."""

    def __call__(
        self,
        breach: CapBreach,
        pending: float | None,
        refused: _RefusedHold,
        *,
        judge_faulted: bool = False,
        counts_cell: bool = True,
    ) -> None: ...


class _JudgeHold:
    """One cell's judge phase, admitted under the run's cost cap until it is released.

    A phase whose every call the judge prices holds the calls' summed price ceiling (:attr:`usd`) against the cap
    while it runs, and sends its calls as the phase always does. A phase with a call the judge cannot price holds
    the run's judging alone (``usd`` is ``None``): no other phase runs beside it, and it sends one call at a time,
    each only while the run is within its cap (:meth:`may_send`), so it can pass the cap by its last call alone.
    """

    def __init__(
        self,
        gate: _JudgingGate,
        usd: float | None,
        billed: Callable[[], float] | None = None,
        criterion: str | None = None,
    ) -> None:
        self.gate = gate
        self.usd = usd
        self.released = False
        # The claim criterion the hold is for, named when the cap refuses one of its calls; None for the rubric dims.
        self.criterion = criterion
        # What the phase's cell had been billed for judging when it was admitted, so the hold counts only what its
        # calls have not billed yet: a call's bill lands in the running spend as it returns, and counting the whole
        # ceiling beside it would count that call twice.
        self._billed = billed
        self._billed_at_admission = billed() if billed is not None else 0.0

    def outstanding(self) -> float:
        """What the hold still holds: its ceiling less what its calls have billed so far, never below nothing.

        :return: The dollars held; 0 for a phase holding the judging alone, which holds no amount.
        """
        if self.usd is None:
            return 0.0
        billed = self._billed() - self._billed_at_admission if self._billed is not None else 0.0
        return max(self.usd - billed, 0.0)

    def may_send(self, *, judge_faulted: bool = False, counts_cell: bool = True) -> bool:
        """Whether the next call of a phase holding the judging alone may be sent: the run is within its cap.

        The first refusal is reported to the gate (:meth:`_JudgingGate.set_aside`), which stops the run; the phase
        sends nothing after it.

        :param judge_faulted: Whether the judge already failed the phase on a dim it asked, so a refusal leaves the
            cell the judge's fault rather than one the cap set aside.
        :param counts_cell: Whether a refusal sets the cell's judging aside, which the run's stop record counts; a
            claim criterion's refusal does not, since the cell's dims were judged before it was asked.
        :return: True while what the run has spent, landed and running, is within its cap.
        """
        running = self.gate.running()
        breach = self.gate.budget_gate(running)
        if breach is None:
            return True
        self.gate.set_aside(
            breach,
            running,
            # The hold, where the phase had one, was admitted before this call: the refusal counted spend alone.
            _RefusedHold(self.usd, self.criterion, counted=False),
            judge_faulted=judge_faulted,
            counts_cell=counts_cell,
        )
        return False

    def release(self) -> None:
        """Stop holding, once the phase has ended however it ended; a second release does nothing."""
        if not self.released:
            self.released = True
            self.gate.release(self)


class _JudgingGate:
    """Admits each cell's judge phase against what the run's cost cap has left, on the phase's price ceiling.

    The cap is otherwise read between cells, against what the recorded cells landed, and a cell's candidate is never
    refused a call. The judge phase is the one thing a cell asks the cap about, and it asks before any call is paid
    for: it is admitted when what the run has spent (the recorded cells', and the running cells' so far), with the
    ceilings the admitted phases hold and its own, fits the cap. It waits while another phase holds, since that one's
    bills may come in under its ceiling, and is set aside only once nothing holds and it still does not fit: spend
    only grows, so it never would. A phase is admitted whole, never call by call, because a trial judged on some of
    its dimensions is set aside all the same, and the calls it made would be spent for nothing.

    A cell set aside is not judged, so it carries no score to lower a reading; its dims name the cap
    (:data:`_JUDGING_SET_ASIDE`), a re-judge takes it up from the evidence it stored, and the run stops: no new cell
    starts, and the run counts the cell on its stop record.
    """

    def __init__(
        self,
        budget_gate: Callable[[float | None], CapBreach | None],
        running: Callable[[], float | None],
        on_set_aside: _OnSetAside,
    ) -> None:
        """Bind the gate to the run's cost cap and to how the run reads its running cells' spend.

        :param budget_gate: The run's cap, asked whether a pending amount fits beside what has landed.
        :param running: What the running cells have spent so far; ``None`` once some of it could not be priced.
        :param on_set_aside: Told once for each cell set aside, with the breach that refused it and the pending
            amount the breach counted beside what had landed, and whether the judge had already failed the cell.
        """
        self.budget_gate = budget_gate
        self.running = running
        self._on_set_aside = on_set_aside
        self._holds: list[_JudgeHold] = []
        # The cap itself, read off the breach any amount past it gives: a gate is built only where one does.
        reading = budget_gate(math.inf)
        self.ceiling = reading.max_cost_usd if reading is not None else math.inf
        # The largest ceiling any phase asked to hold, refused ones included: what a cap needs beside the run's spend.
        self.largest_hold_usd: float | None = None
        # Replaced, never cleared, on each release: a waiter holds the event it waits on, so a release wakes every
        # waiter at once and none can miss it.
        self._released = asyncio.Event()

    async def admit(
        self,
        ceiling_usd: float | None,
        billed: Callable[[], float] | None = None,
        *,
        counts_cell: bool = True,
        criterion: str | None = None,
    ) -> _JudgeHold | None:
        """Admit a judge phase whose calls cost at most ``ceiling_usd``, waiting while another phase holds.

        :param ceiling_usd: The phase's summed price ceiling, every attempt included; ``None`` when a call of it
            cannot be priced.
        :param billed: What the phase's cell has been billed for judging so far, which its hold counts its calls'
            bills against; ``None`` holds the whole ceiling until the phase ends.
        :param counts_cell: Whether a refusal sets the cell's judging aside, which the run's stop record counts; a
            claim criterion's does not, since the cell's dims were judged before it was asked.
        :param criterion: The claim criterion the phase grades, which a refusal names beside the hold it asked for;
            None for the cell's rubric dims.
        :return: The hold to release once the phase ends, or ``None``: the cell is set aside.
        """
        refused = _RefusedHold(ceiling_usd, criterion, counted=ceiling_usd is not None)
        if ceiling_usd is not None:
            self.largest_hold_usd = max(self.largest_hold_usd or 0.0, ceiling_usd)
        while True:
            released = self._released
            running = self.running()
            if ceiling_usd is None:
                if not self._holds:
                    breach = self.budget_gate(running)
                    if breach is None:
                        return self._hold(None, billed, criterion)
                    self.set_aside(breach, running, refused, counts_cell=counts_cell)
                    return None
            elif not any(hold.usd is None for hold in self._holds):
                held = math.fsum(hold.outstanding() for hold in self._holds)
                pending = None if running is None else running + held + ceiling_usd
                breach = self.budget_gate(pending)
                if breach is None:
                    return self._hold(ceiling_usd, billed, criterion)
                if not self._holds:
                    self.set_aside(breach, pending, refused, counts_cell=counts_cell)
                    return None
            await released.wait()

    async def no_room(self) -> tuple[CapBreach, float | None] | None:
        """Whether the cap has nothing left for another cell's judging, once no phase holds what would leave it some.

        Asked before a cell of a judged run starts. What has landed and what the running cells have spent only grow, so
        once they reach the cap, reaching it exactly included, a cell started would pay for its candidate and have its
        judging set aside, and is not started. What an admitted phase holds beside them is its price ceiling, most of
        which it is seldom billed, so while that alone fills the cap the cell waits for a phase to end and reads again.

        :return: The cap's reading of what is spent and the amount it counted beside what had landed (``None`` when the
            running cells' spend could not be priced), or ``None`` once room is left.
        """
        while True:
            released = self._released
            running = self.running()
            if (full := self._filled_by(running)) is not None:
                return full
            assert running is not None
            if self._filled_by(running + math.fsum(hold.outstanding() for hold in self._holds)) is None:
                return None
            await released.wait()

    def _filled_by(self, pending: float | None) -> tuple[CapBreach, float | None] | None:
        """The cap's reading when ``pending`` beside what has landed reaches it, exactly included; ``None`` under it."""
        if (breach := self.budget_gate(pending)) is not None:
            return breach, pending
        assert pending is not None
        # Within the cap: read what has landed off an amount surely past it, to tell "exactly at it" from "under it".
        probe = pending + self.ceiling + 1.0
        if (past := self.budget_gate(probe)) is None:
            return None
        spent = past.accumulated_usd - probe + pending
        if spent < self.ceiling:
            return None
        return replace(past, accumulated_usd=spent), pending

    def _hold(self, usd: float | None, billed: Callable[[], float] | None, criterion: str | None) -> _JudgeHold:
        hold = _JudgeHold(self, usd, billed, criterion)
        self._holds.append(hold)
        return hold

    def release(self, hold: _JudgeHold) -> None:
        """Stop counting ``hold`` and wake every phase waiting to be admitted.

        :param hold: The hold of a phase that has ended.
        """
        self._holds.remove(hold)
        released, self._released = self._released, asyncio.Event()
        released.set()

    def set_aside(
        self,
        breach: CapBreach,
        pending: float | None,
        refused: _RefusedHold,
        *,
        judge_faulted: bool = False,
        counts_cell: bool = True,
    ) -> None:
        """Report one cell set aside, with the breach that refused it.

        :param breach: The cap's reading that refused the phase or its next call.
        :param pending: What the breach counted beside what had landed; ``None`` when it was unpriced spend.
        :param refused: The hold the refused phase asked for, and the claim criterion it was for.
        :param judge_faulted: Whether the judge already failed the cell on a dim the phase asked first, so the cell
            is the judge's fault and not one the cap set aside; the run stops on the cap all the same.
        :param counts_cell: Whether the cell's judging is set aside; ``False`` for a claim criterion, asked after the
            cell's dims were judged, which loses that criterion alone (``cost_cap``) and stops the run all the same.
        """
        self._on_set_aside(breach, pending, refused, judge_faulted=judge_faulted, counts_cell=counts_cell)


async def _judging_ceiling(
    template: EvalTemplate, judge_service: JudgeService, context: JudgeContext, units: ClaimEvidence | None = None
) -> float | None:
    """The most one cell's judge phase can cost: every call's price ceiling, each attempt included, summed.

    Priced as :func:`judge_dims` will send the calls, on the clients it sends them on, with their prices brought up
    to date first. A call its client cannot price, or a client that cannot be built or priced, leaves the phase
    unpriced (``None``); :func:`judge_dims` meets the same failure on that call and records it on the dim.

    :param template: The run's template.
    :param judge_service: The judge.
    :param context: What every call reads.
    :param units: The cell's claim evidence, whose every unit each unit dimension asks once: each call priced into the
        one hold, so a cell of many units holds the cap for every one before the first is sent.
    :return: The summed ceiling in dollars, or ``None``.
    """
    requests = judge_requests(template=template, judge_service=judge_service, context=context, units=units)
    try:
        for client in {id(client): client for client in map(judge_service.client_for, requests)}.values():
            await refresh_prices(client)
        ceilings = [judge_service.price_ceiling(request) for request in requests]
    except Exception as e:  # prawduct:ok-broad-except — judge boundary; the dim's own call records the failure
        # NOSILENT: the phase is admitted unpriced, one call at a time, and the call that meets this records it.
        contain(e, log=log, what=f"Judge phase for case={context.case_id} could not be priced", level="warning")
        return None
    if any(ceiling is None for ceiling in ceilings):
        return None
    return math.fsum(ceiling for ceiling in ceilings if ceiling is not None)


@dataclass
class _CellSink:
    """The engine's record of one cell as it runs — everything a deadline's record is built from.

    :func:`execute_run` bounds each cell with the host's ``cell_timeout``, which cancels it from
    outside; every local of the cancelled frame dies with it, so a record of what the cell had
    spent, or of what it was waiting on, cannot be taken from its return value.
    The run loop builds one of these per cell, hands it down through :func:`run_one_result` to
    the kind's ``invoke`` — the kind-facing half is
    :class:`~threetears.evals.kernel.candidate_kind.CellSink` — and reads it in its own timeout
    arm, which reads nothing else about the cell.

    It holds two things the kind reports — :attr:`pending` and how to read the candidate side
    so far — and three the engine observes for itself: the judge calls that returned, the kind
    dispatched to, and what ``invoke`` returned once it has. Beside those it keeps the cell's spend by source
    (:attr:`spent`) and its slice of the metered-call ledger (:attr:`meter`). It asks no ceiling for the kind's
    calls: those are read between cells, against what has landed. The one question of the cost cap inside a cell
    is the engine's own, before its judge phase (:attr:`judging_gate`). **Nothing may assign
    :attr:`pending` in a ``finally``** — a cancel unwinds through those, and a write there would
    overwrite the answer with whatever the unwind was doing.
    """

    #: What the cell is waiting on right now — the component a deadline striking at this
    #: moment would be waiting for. See :data:`_DEADLINE_CHARGE` for whose failure each is.
    pending: CellPending = "apparatus"
    #: Each judge call that has returned, in completion order — appended as each settles,
    #: so a deadline mid-phase keeps the calls already paid for.
    judged: list[tuple[str, JudgeOutcome]] = field(default_factory=list)
    #: The cell's identity, minted by the run loop before the cell starts so that everything the loop does for the
    #: cell, its own log lines included, runs under it; ``None`` for a direct caller, which has the cell mint it.
    cell: CellIdentity | None = None
    #: The kind the cell dispatched to, once it has, for the record the deadline arm writes.
    kind_name: str | None = None
    #: What the kind's ``invoke`` returned, whole, once it has — the one source both the
    #: completed cell's record and a deadline in judging read the candidate side from.
    returned: CandidateOutput | None = None
    #: The cell's errors as the run loop reads them after the cell, however it ended: built
    #: from what ``invoke`` returned, or at a deadline from the kind's reading plus the
    #: deadline's own charge.
    errors: _ErrorLedger = field(default_factory=_ErrorLedger)
    #: How to read the candidate side so far, as the kind registered it — see
    #: :meth:`~threetears.evals.kernel.candidate_kind.CellSink.report_progress`.
    progress: Callable[[], CandidateOutput] | None = None
    #: The judge phase, once it has begun — what it reads and every dim it asks — so a cell cut
    #: off while it is judged keeps the evidence and can name the dims that did not finish.
    judging: _JudgePhase | None = None
    #: The claims phase, once the cell is due one (before its dims are judged): what it grades and what each criterion
    #: left, so a cell cut off inside a criterion keeps every criterion already graded and loses only those that did
    #: not finish, and one cut off before the phase began loses each.
    claiming: _ClaimsPhase | None = None
    #: The cell's handle on the run's cassette lane, once it has one — ``None`` for a run with
    #: cassettes off. Kept here so every exit, a cut-short one included, closes it and holds the
    #: kind's report to what the cell replayed.
    cassettes: CassetteCell | None = None
    #: The cell's handle on the host's world — ``None`` for a host that declares none. Kept here, and
    #: built by the engine rather than the kind, so every exit records what fired before it and the
    #: end state if it was read: the session survives a cancel that destroys the kind's frame.
    world: WorldSession | None = None
    #: The cell's slice of the run's metered-call ledger, once the cell has opened it — landed on the run
    #: when the cell's result is recorded. ``None`` for a run with no ledger.
    meter: CellMeter | None = None
    #: The cell's spend so far, one running total per source, each only ever added to
    #: (:meth:`add_spend`) — ``None`` once part of a source's spend could not be priced. Kept apart so
    #: no part of the cell reporting its spend can replace another part's.
    spent: dict[CellPending, float | None] = field(default_factory=dict)
    #: What admits the cell's judge phase against the run's cost cap; ``None`` for a cell no enforcing cap bounds.
    judging_gate: _JudgingGate | None = None
    #: Whether the cell's judge phase is waiting for the cap to have room for it. A deadline that strikes then cut off
    #: no judge call: the cap kept the judging from starting, so the cell is set aside under the cap, as one the cap
    #: refused is. Left set by a cancel that strikes during the wait, which is what the deadline's arm reads.
    awaiting_room: bool = False
    #: The one reading taken, once :meth:`side` has taken it.
    _read: CandidateOutput | None = None

    @property
    def world_events(self) -> list[WorldEvent] | None:
        """What moved the cell's world, or ``None`` when no world was opened for it.

        :return: The session's events once the kind seeded through it; ``None`` for a host with no world and
            for a kind that never seeded — nobody opened the world, which is not "nothing moved it".
        """
        if self.world is None or not self.world.opened:
            return None
        return list(self.world.events)

    @property
    def end_state(self) -> dict[str, Any] | None:
        """The world the cell left, once it was read; ``None`` when it never was.

        :return: The session's one end-state reading, or ``None``.
        """
        return self.world.end_state_read if self.world is not None else None

    def waiting_on(self, pending: CellPending) -> None:
        """Name what the cell is waiting on from here.

        :param pending: The component the next await is waiting for.
        """
        self.pending = pending

    def report_progress(self, read: Callable[[], CandidateOutput]) -> None:
        """Register how to read the candidate side so far.

        :param read: What ``invoke`` would return if the cell ended now.
        """
        self.progress = read

    def add_spend(self, source: CellPending, cost_usd: float | None) -> None:
        """Add spend to ``source``'s running total — see
        :meth:`~threetears.evals.kernel.candidate_kind.CellSink.add_spend`.

        :param source: Whose spend it is.
        :param cost_usd: What it cost; ``None`` when part of it could not be priced.
        :raises ValueError: ``cost_usd`` is negative or not finite.
        """
        _refuse_an_unusable_amount(cost_usd, what=f"{source} spend")
        total = self.spent.get(source, 0.0)
        self.spent[source] = None if total is None or cost_usd is None else total + cost_usd

    def judge_billed(self) -> float:
        """What the cell's judge calls have billed so far; an unpriced bill counts nothing here, since an unpriced
        running spend already keeps the cap from admitting anything.

        :return: The dollars.
        """
        return self.spent.get("judge") or 0.0

    def wait_for_room(self, waiting: bool) -> None:
        """Say whether the judge phase is waiting for the cost cap to have room for it (:attr:`awaiting_room`).

        :param waiting: True as the wait begins, False once it ends.
        """
        self.awaiting_room = waiting

    def spent_so_far(self, rate_table: ExternalRateTable | None) -> float | None:
        """What the cell has spent so far, as the run's cost cap counts a running cell.

        Once the kind's ``invoke`` has returned, its candidate side is counted from the rows it returned, as the
        cell's result will total them, beside the judge calls that have returned: a kind need report no spend
        through :meth:`add_spend` for its whole candidate side to count before the cell is judged. Before then,
        what the cell has reported through :meth:`add_spend` is all there is to count.

        :param rate_table: The run's rate table, which prices its background work's external calls.
        :return: The spend, or ``None`` once part of it could not be priced.
        """
        if self.returned is None:
            reported = list(self.spent.values())
            return None if None in reported else math.fsum(amount for amount in reported if amount is not None)
        side = self.returned
        candidate = cell_cost(
            _candidate_side_usage(side.telemetry.usage, side.async_deliveries, rate_table=rate_table),
            async_deliveries=side.async_deliveries,
            rate_table=rate_table,
        )
        judge = self.spent.get("judge", 0.0)
        return None if candidate is None or judge is None else candidate + judge

    def begin_judging(self, phase: _JudgePhase) -> None:
        """Mark the judge phase begun: the cell now waits on the judge, and the phase is on record.

        One method for both, so a cell cut off while it waits on the judge always has the phase
        whose dims it names as unfinished.

        :param phase: What the judge reads and the dims it asks.
        """
        self.judging = phase
        self.pending = "judge"

    def begin_claims(self) -> None:
        """Mark the claims phase begun, after the dims: the cell now waits on the judge.

        :raises RuntimeError: No claims phase is due.
        """
        if self.claiming is None:
            raise RuntimeError("a claims phase begins only once it is due (_CellSink.claiming)")
        self.claiming.begun = True
        self.pending = "judge"

    def adopt(self, candidate: CandidateOutput) -> None:
        """Hold what the kind's ``invoke`` returned as the cell's candidate side.

        Any kind: once ``invoke`` returns, its output is the authority on what the candidate
        side spent, produced and failed at, and a cell cancelled while it is judged still has
        all of it — kept whole, so a field the completed record stores cannot be missing from
        the deadline's record for want of a second copy here.

        :param candidate: What the kind's ``invoke`` returned.
        """
        self.returned = candidate
        self.errors = _ErrorLedger.of(candidate)

    def side(self) -> CandidateOutput | None:
        """The candidate side as the cell left it: what ``invoke`` returned, else the kind's reading.

        Reads the kind's registered reading at most once, and only when ``invoke`` never
        returned — called by the deadline arm after the cancel has unwound, so what the unwind
        itself recorded is in it. ``None`` when the kind returned nothing and registered no
        reading: it reported nothing, which the record then says.

        :return: The candidate side, or ``None``.
        """
        if self.returned is not None:
            return self.returned
        if self._read is None and self.progress is not None:
            self._read = self.progress()
        return self._read

    @property
    def account_refusal(self) -> str | None:
        """What stops the run after this cell: a call the provider refused for the calling account.

        The candidate side and the simulator report through :attr:`errors`; a judge call reports
        on its outcome in :attr:`judged`, which is kept however the cell ended. Either way the
        cell is excluded, and every later cell would meet the same key. A claims call reports on the
        claims phase (:attr:`_ClaimsPhase.account_refusal`): its criterion is lost (``provider_error``)
        and the cell keeps its trial, but the run stops all the same.

        :return: The refusal's message, or ``None`` when no call of this cell was refused for the account.
        """
        if (refusal := self.errors.account_refusal) is not None:
            return refusal
        judged = [f"judge {dim_id}: {outcome.error}" for dim_id, outcome in self.judged if outcome.owner == "account"]
        if self.claiming is not None and self.claiming.account_refusal is not None:
            judged.append(f"judge claims: {self.claiming.account_refusal}")
        return "; ".join(judged) or None


@dataclass
class _CellTraceScopes:
    """The two trace-sink windows one cell opens, and the record they leave behind.

    **The runner owns the harvest and a kind owns only the extents**, and that split is the
    no-host-shapes rule made structural: the host-shaped span payload never crosses the
    candidate-kind seam (see :mod:`threetears.evals.kernel.candidate_kind`), while the decision of
    *where* each window opens stays with the code that knows which work is a turn and which
    is apparatus.

    This is the engine side of :class:`~threetears.evals.kernel.candidate_kind.CellSpanWindow`, which
    is the whole of what a kind is handed — structurally, so the two scopes are all a kind
    can reach, and the sink, the cell identity and the record stay on this side of the seam.

    Two scopes rather than one, and the difference between their extents is a measurement
    decision: identity covers the slot startup and teardown, because that work is the
    cell's; collection does not, because it is apparatus rather than a turn and belongs in
    no bucket the candidate is compared on.
    """

    #: The host's tracing, or ``None`` — a decision made at the call site, never a mechanism
    #: that stopped working. A sink that is present and broken is the other case entirely.
    sink: TraceSink | None
    #: The identity both scopes are opened against — one object per cell, handed to both.
    cell: CellIdentity
    #: The sink's record, once a collection window has opened and closed. Read through
    #: rather than checked: a sink yielding anything but the record is a programming error,
    #: and :attr:`harvested` is what separates that from nobody having watched.
    collected: CellTrace | None = None
    #: A collection window completed. ``False`` covers both "no sink" and "the kind opened
    #: none", and keeps either from being read as a sink that collected nothing.
    harvested: bool = False

    def identity(self) -> AbstractContextManager[None]:
        """Mark everything inside as this cell's work, apparatus included.

        :return: The sink's identity scope, or a no-op when nothing is watching.
        """
        return self.sink.cell_identity(self.cell) if self.sink is not None else nullcontext()

    @contextmanager
    def collecting(self) -> Iterator[None]:
        """Collect the spans the candidate's own work emits.

        The record is read after the scope closes, never inside it: the sink narrows to this
        cell as it exits, so reading early asks for an answer it has not worked out yet. A
        body that raises leaves :attr:`harvested` false and the cell recording no trace —
        the same answer as a cell that never ran its turns.

        :yield: Nothing. The record lands on :attr:`collected` once the window closes.
        """
        if self.sink is None:
            yield
            return
        with self.sink.cell_spans(self.cell) as collected:
            yield
        self.collected = collected
        self.harvested = True


def _candidate_kind_for(name: str, *, context: CellContext) -> CandidateKind:
    """Build the kind a template names — the table behind the seam's one dispatch.

    Every kind arrives as a factory on :attr:`RunnerOptions.candidate_kinds`, because the runner
    has no way to build a collaborator it has never heard of; the factory is handed the cell.

    :param name: ``template.candidate_kind`` — read at exactly one place, by the caller.
    :param context: The cell, carrying the run's options and so the kinds this host wired.
    :return: The kind to prepare and invoke.
    :raises UnknownCandidateKind: No kind by that name is wired on this host.
    """
    wired = context.options.candidate_kinds
    if (factory := wired.get(name)) is None:
        raise UnknownCandidateKind(name, known=list(wired))
    return factory(context)


def _busier_conditions_sample(previous: int | None, observed: int | None) -> int | None:
    """Keep the busier of two measurement-condition samples (R4).

    The runner samples around the kind and the kind samples through its own work, and the
    covariate is the high-water mark across all of it. ``None`` on either side is "nobody
    looked", which never displaces a real reading and never becomes one.

    :param previous: The busiest reading so far, or ``None``.
    :param observed: A further reading, or ``None``.
    :return: The busier of the two, or ``None`` when neither was measured.
    """
    if observed is None:
        return previous
    return observed if previous is None else max(previous, observed)


async def run_one_result(
    host: EvalHost,
    *,
    template: EvalTemplate,
    test_case: EvalTestCase,
    subject_id: str,
    model: str,
    k_iteration: int,
    eval_run_id: str,
    scope_id: str,
    judge_service: JudgeService | None,
    options: RunnerOptions,
    variant: DerivedVariantIdentity,
    cassettes: CassetteLane | None = None,
    subject_snapshot: SubjectSnapshot | None = None,
    judge_model: str | None = None,
    sink: _CellSink | None = None,
) -> CellOutcome:
    """Run one ``(test_case, model, k)`` and return the two documents it produced — see :func:`_run_one_result`.

    The cell runs inside its own slice of the run's metered-call ledger
    (:meth:`~threetears.evals.run.metering.MeteredCallLedger.cell`), opened here so the slice is the
    cell's own calls whether or not the run's other cells are calling beside it.

    **What a capture recorded is written here, once the cell has ended**, however it ended — returned, raised,
    or cut off by its deadline — and off the loop (:meth:`~threetears.evals.run.cassette_proxy.CassetteCell.flush`).
    Written before this returns, so the next cell of the case, which clears the case's recording when it opens,
    finds this one's session already written.
    """
    if sink is None:
        sink = _CellSink()
    if sink.cell is None:
        sink.cell = CellIdentity(
            run_id=eval_run_id,
            test_case_id=test_case.id,
            cell_id=str(uuid.uuid7()),
            subject_id=subject_id,
            k_iteration=k_iteration,
            variant_key=variant.variant_key,
        )
    # Bound for the whole cell, the cassette flush included, so the judge phase and the cell's own log lines
    # read the cell the way the kind's turn does. Re-binding the run loop's own binding is harmless.
    with bind_cell_identity(sink.cell):
        return await _run_one_result_and_flush(
            host,
            template=template,
            test_case=test_case,
            subject_id=subject_id,
            model=model,
            k_iteration=k_iteration,
            eval_run_id=eval_run_id,
            scope_id=scope_id,
            judge_service=judge_service,
            options=options,
            variant=variant,
            cassettes=cassettes,
            subject_snapshot=subject_snapshot,
            judge_model=judge_model,
            sink=sink,
        )


async def _run_one_result_and_flush(
    host: EvalHost,
    *,
    template: EvalTemplate,
    test_case: EvalTestCase,
    subject_id: str,
    model: str,
    k_iteration: int,
    eval_run_id: str,
    scope_id: str,
    judge_service: JudgeService | None,
    options: RunnerOptions,
    variant: DerivedVariantIdentity,
    cassettes: CassetteLane | None,
    subject_snapshot: SubjectSnapshot | None,
    judge_model: str | None,
    sink: _CellSink,
) -> CellOutcome:
    """:func:`_run_one_result_in_its_slice`, then the write of what the cell's capture recorded."""
    try:
        return await _run_one_result_in_its_slice(
            host,
            template=template,
            test_case=test_case,
            subject_id=subject_id,
            model=model,
            k_iteration=k_iteration,
            eval_run_id=eval_run_id,
            scope_id=scope_id,
            judge_service=judge_service,
            options=options,
            variant=variant,
            cassettes=cassettes,
            subject_snapshot=subject_snapshot,
            judge_model=judge_model,
            sink=sink,
        )
    finally:
        if sink.cassettes is not None:
            await _flush_cell_cassettes(host, sink.cassettes)


async def _flush_cell_cassettes(host: EvalHost, cell: CassetteCell) -> None:
    """End a cell's cassettes and write what its capture recorded, off the loop, even while the cell is cancelled.

    :raises asyncio.CancelledError: A cancellation arrived while the recordings were written; delivered once they are.
    """
    cell.close()
    flushing = asyncio.ensure_future(run_blocking(host.blocking_executor, cell.flush))
    try:
        cancelled = await wait_through_cancellation(flushing)
        flushing.result()
    finally:
        # it holds the flush's error, which raises through this frame: let go, or error -> traceback -> this frame ->
        # future -> error is a cycle only a full collection frees, with every local of every frame in it
        del flushing
    if cancelled:
        raise asyncio.CancelledError


async def _run_one_result_in_its_slice(
    host: EvalHost,
    *,
    template: EvalTemplate,
    test_case: EvalTestCase,
    subject_id: str,
    model: str,
    k_iteration: int,
    eval_run_id: str,
    scope_id: str,
    judge_service: JudgeService | None,
    options: RunnerOptions,
    variant: DerivedVariantIdentity,
    cassettes: CassetteLane | None,
    subject_snapshot: SubjectSnapshot | None,
    judge_model: str | None,
    sink: _CellSink,
) -> CellOutcome:
    """:func:`_run_one_result` inside the cell's slice of the run's metered-call ledger."""
    with options.metered_calls.cell() if options.metered_calls is not None else nullcontext() as meter:
        sink.meter = meter
        return await _run_one_result(
            host,
            template=template,
            test_case=test_case,
            subject_id=subject_id,
            model=model,
            k_iteration=k_iteration,
            eval_run_id=eval_run_id,
            scope_id=scope_id,
            judge_service=judge_service,
            options=options,
            variant=variant,
            cassettes=cassettes,
            subject_snapshot=subject_snapshot,
            judge_model=judge_model,
            sink=sink,
        )


async def _run_one_result(
    host: EvalHost,
    *,
    template: EvalTemplate,
    test_case: EvalTestCase,
    subject_id: str,
    model: str,
    k_iteration: int,
    eval_run_id: str,
    scope_id: str,
    judge_service: JudgeService | None,
    options: RunnerOptions,
    variant: DerivedVariantIdentity,
    cassettes: CassetteLane | None = None,
    subject_snapshot: SubjectSnapshot | None = None,
    judge_model: str | None = None,
    sink: _CellSink | None = None,
) -> CellOutcome:
    """Run one ``(test_case, model, k)`` and return the two documents it produced.

    Pure-function-style: no persistence here, caller decides when to save. Returns a
    :class:`CellOutcome` — the analysis record and its debug payload are separate
    documents, so a function that runs a cell hands back both rather than one object
    that pretends to be both.

    **The candidate is built and driven behind one seam**: this
    function dispatches on ``template.candidate_kind`` exactly once, and everything after
    that point — judging, goal-state recording, usage capture, the cell summary, storage —
    reads a :class:`~threetears.evals.kernel.candidate_kind.CandidateOutput` and knows nothing about
    subjects, simulators or worlds. That is what makes one refactor cover every kind of
    subject rather than one.

    The HOST half of the subject pair is not an argument here: a kind that needs the host's
    rich subject has it bound into its factory by the host that built it, once per run, so the
    engine never holds it.

    ``subject_snapshot`` is the ENGINE half of that pair — a key, a label and content
    hashes, and nothing else. ``None`` for a caller that resolved none, which is every
    direct and fixture invocation; the run loop passes the run's own. It is deliberately
    NOT the host's own record of its subject: a snapshot that retained what the candidate was
    made of would scale a run's retention with what it produced rather than with its
    matrix.

    ``subject_id`` is the run's subject key, passed separately rather than
    read off the host's subject — which rides on the run's optional host
    payload, and an ad-hoc run legitimately carries none, while the key is
    required and non-empty. Reading it off that payload stamped a blank
    subject onto results of runs that had one.

    ``cassettes`` is the run's cassette lane (:meth:`CassetteLane.for_run`), ``None`` for a run with
    cassettes off. The cell's own handle on it is handed to the kind's ``prepare``, which must wire
    its candidate's seams through it; a kind that does not is refused before ``invoke``, since its
    tools would run live under a replay. The kind's report of the background work the cell replayed
    is held to what the cell actually served.

    ``variant`` is this cell's resolved contestant identity, computed once per
    model by the caller (which holds the run) and stamped onto every result
    this function returns, successful or not. Required: every result carries the key
    (:func:`~threetears.evals.kernel.identity.resolve_variant_identity`).

    ``judge_model`` is the judge the run records, stamped onto the result on every exit. The run
    loop passes ``run.judge_model``, the one carrier of that fact; a direct caller passes the
    judge it wired, or ``None`` when nothing judges the cell.

    ``sink`` is the cell's :class:`_CellSink`, owned by the caller so it survives this function
    being cancelled: the run loop passes one, this function hands it to the kind's ``invoke``,
    and the run loop reads it when the cell's deadline strikes, which is the only way a
    cancelled cell's spend and pending work reach its record. ``None`` — a direct caller that
    bounds nothing — builds a fresh one. It is also how a refusal for the calling account
    (``CandidateOutput.account_refused``) reaches the run: the cell is recorded as any other
    apparatus fault is, and :func:`execute_run` reads ``sink.account_refusal`` after the
    cell however it ended.
    """
    if sink is None:
        sink = _CellSink()
    # 1. The cell's own bookkeeping, above the seam and independent of what kind of
    # candidate this is.
    # Attribution metadata: the REAL subject the run was launched
    # against rides on the result as metadata only — the candidate's runtime identity is
    # whatever the kind minted, and comes back on its output.
    #
    # Taken from the RUN's subject key, which is required and non-empty, rather than off the
    # subject recovered from the host payload — that payload is optional and yields an empty
    # snapshot for an ad-hoc or fixture run, so reading it stamped ``subject_id=""`` onto results
    # of a run that had a perfectly good key. Those results then fell out of every
    # subject-partitioned surface, and the counter that would have disclosed it is gone: a blank
    # subject is unrepresentable ON THE RUN, which is what retired the counter, and was not yet
    # unrepresentable on the RESULT.
    real_subject_id = subject_id
    # R4: measurement conditions are sampled around the work, not read off it afterwards —
    # by the time the result is built, a concurrent run that contended for the provider
    # quota may already have finished.
    concurrent_eval_jobs = _sample_concurrent_eval_jobs(options)

    def _excluded_cell(
        *, error: str, termination: CellTermination, preconditions: Sequence[PreconditionOutcome] = ()
    ) -> CellOutcome:
        """Record one cleanly-excluded cell for a fault that happened before any turn.

        Every fault that reaches this is a kind failing to PREPARE a candidate — for the
        conversational turn, the factory, either half of the seeding step, or a precondition
        that did not hold — and they share everything except which one it was. The
        ``termination`` the kind raised with is what tells an operator where to look, and
        telling them wrongly sends them to the wrong half of the apparatus.

        No candidate turn ran, but the CELL did — see :func:`_degraded_capture_fields` for why
        every capture field then says "measured nothing" rather than "not captured". Nothing was
        spent on any of these paths, so the sink holds nothing and the zero total is a real sum.

        :param error: The message, already prefixed with what kind of fault it was.
        :param termination: Which arm the kind named.
        :param preconditions: The t=0 assertion's outcomes, for the arm that has them.
        :return: The cell, with an empty trace.
        """
        result = EvalResult(
            id=cell_result_id(eval_run_id, test_case.id, model, k_iteration),
            scope_id=scope_id,
            eval_run_id=eval_run_id,
            test_case_id=test_case.id,
            model=model,
            # Stamped on the excluded arm too: a cell whose candidate could never be built is
            # still a cell of a run that knows which kind it was asking for. Read off the
            # dispatch's own local, which is bound before this closure's single call site.
            candidate_kind=candidate_kind_name,
            k_iteration=k_iteration,
            subject_id=real_subject_id,
            runner_error=error,
            infra_error=error,
            precondition_outcomes=list(preconditions),
            **_degraded_capture_fields(
                sink=sink,
                variant=variant,
                concurrent_eval_jobs=concurrent_eval_jobs,
                termination=termination,
                judge_model=judge_model,
                rate_table=options.external_rates,
            ),
        )
        return CellOutcome(result, _empty_trace(result_id=result.id, scope_id=scope_id, eval_run_id=eval_run_id))

    def _apparatus_cell(fault: ApparatusError, *, during: Literal["prepare", "invoke"]) -> CellOutcome:
        """Record one cell an apparatus fault ended: excluded, with what it had spent and why.

        The candidate side is whatever the kind had reported through the cell's sink when the fault
        unwound it — its reading registered with ``report_progress`` — so the spend already billed
        is on the record, and the fault is recorded through :meth:`_ErrorLedger.add_apparatus`,
        which excludes the cell and is what :func:`execute_run` reads to tell a rig that failed
        every cell from one that failed some.

        :param fault: What reached the engine.
        :param during: Which of the kind's operations raised it, for the operator's log line.
        :return: The cell, with whatever output the kind had produced as its trace.
        """
        log.warning(
            "Eval cell excluded: an apparatus fault reached the engine from %s's %s (test_case=%s model=%s k=%s "
            "run=%s): %s: %s",
            candidate_kind_name,
            during,
            test_case.id,
            model,
            k_iteration,
            eval_run_id,
            type(fault).__name__,
            fault,
        )
        errors = sink.errors = _ErrorLedger.of(sink.side())
        errors.add_apparatus(f"{type(fault).__name__}: {fault}")
        side = sink.side()
        return _cut_short_cell(
            sink=sink,
            scope_id=scope_id,
            eval_run_id=eval_run_id,
            test_case_id=test_case.id,
            model=model,
            k_iteration=k_iteration,
            subject_id=real_subject_id,
            variant=variant,
            concurrent_eval_jobs=_sample_concurrent_eval_jobs(options, concurrent_eval_jobs),
            termination="apparatus_failed",
            judge_model=judge_model,
            rate_table=options.external_rates,
            # The judge phase follows ``invoke``, so it never began; nothing is left unfinished.
            unfinished_judging=None,
            metered_calls_refused=_cell_metered_refusals(
                metered_cell_tally(options.metered_calls),
                side.telemetry.metered_calls_refused if side is not None else None,
            ),
        )

    # A NONCE rather than the cell's coordinates, and that is the whole point:
    # this run's own next model and next k iteration reuse the same
    # (run, test case) pair, so coordinates would pool a cell with its own
    # siblings exactly when a concurrent job keeps the shared buffer alive
    # across them. Minted per execution, so nothing else can carry it.
    trace_scopes = _CellTraceScopes(
        sink=host.trace_sink,
        cell=sink.cell
        or CellIdentity(
            run_id=eval_run_id,
            test_case_id=test_case.id,
            cell_id=str(uuid.uuid7()),
            subject_id=subject_id,
            k_iteration=k_iteration,
            variant_key=variant.variant_key,
        ),
    )

    # =========================================================================
    # 2. THE DISPATCH — the one site that reads ``template.candidate_kind``
    #
    # Everything above is the cell's own bookkeeping and everything below sees a
    # ``CandidateOutput``: an ``output`` to judge, ``mechanical_facts`` to record, and the
    # telemetry the cell measured. No code below this line drives a turn, builds a subject,
    # or reads a world — which is the property that makes one refactor cover every kind.
    #
    # **What a judge reads arrives the same way**: the subject, the case material and the
    # artifact are the kind's to render (``CandidateOutput.judge_evidence``), so the runner hands
    # them to the judge's context unread and holds no subject or transcript shape of its own.
    # =========================================================================
    # Read ONCE, into a name the rest of the cell uses: the seam's whole point is that
    # ``template.candidate_kind`` has exactly one reader, and a second read — even a log
    # line's — is a second place that knows what a subject is. ``test_candidate_kind.py``
    # caught exactly that when the no-window warning below reached for the template again.
    candidate_kind_name = template.candidate_kind
    kind = _candidate_kind_for(
        candidate_kind_name,
        context=CellContext(
            host=host,
            template=template,
            test_case=test_case,
            eval_run_id=eval_run_id,
            k_iteration=k_iteration,
            concurrent_eval_jobs=concurrent_eval_jobs,
            options=options,
        ),
    )
    sink.kind_name = candidate_kind_name
    # What a judge reads of this kind's output is the kind's own declaration, read before
    # ``prepare`` so a judged run of a kind no judge can read is refused before anything is
    # spent. Like an unknown kind, it would fail every cell identically.
    # A kind that omits the declaration would otherwise fail on a bare AttributeError here;
    # name the missing contract instead.
    judged_artifact = getattr(kind, "judged_artifact", None)
    if not isinstance(judged_artifact, JudgedArtifact):
        raise TypeError(
            f"candidate kind {candidate_kind_name!r} declares no judged_artifact (got {judged_artifact!r}); every "
            "CandidateKind states what a judge reads of it — JudgedArtifact.TRANSCRIPT, DOCUMENT or UNJUDGED"
        )
    # A kind graded by code has nothing for a rubric judge to read, but a template's claim criteria are graded by the
    # judge whatever the kind declares: the judge then reads the kind's claim evidence alone.
    if judge_service is not None and judged_artifact is JudgedArtifact.UNJUDGED and not template.claim_criteria:
        raise ValueError(
            f"candidate kind {candidate_kind_name!r} declares judged_artifact={judged_artifact.value!r}, so there is "
            "nothing for a judge to read, and this run wires a judge service; pass no judge service, or wire a kind "
            "that renders what a judge reads"
        )
    _refuse_claim_criteria_unjudged(
        template,
        judged=judge_service is not None,
        web=options.web_search,
        rates=options.external_rates,
        enforced=sink.judging_gate is not None,
    )
    # The width the run executes at was sized from what the kind's launcher said the kind declares
    # (``KindWiring.max_concurrent_cells``); the kind's own declaration is the authority on whether it is safe
    # there. Refused before ``prepare``, and the RUN rather than the cell, like an unknown kind: every cell would
    # be driven wider than its kind said it can be.
    declared_width = _declared_cell_width(kind)
    if declared_width is not None and declared_width < options.max_concurrent_cells:
        raise ValueError(
            f"candidate kind {candidate_kind_name!r} declares max_concurrent_cells={declared_width}, and this run "
            f"executes {options.max_concurrent_cells} cells at once; a kind is never driven wider than it declares it "
            "is safe at — its launcher hands the kind's own declaration to KindWiring.max_concurrent_cells, which "
            "sizes the run"
        )
    # This CELL's slice of the run's metered-call ledger is its meter, opened by ``run_one_result``
    # around the whole dispatch, ``prepare`` included, and read after the kind returns. It lives at the
    # dispatch site rather than inside a kind because the ledger belongs to the RUN: a kind that never
    # thought to count is the default case, and a per-kind count is a line every future kind has to
    # remember. ``ClassifierKind`` did not, and every classifier cell stored ``None`` under a ledger that
    # was in force — the value ``EvalResult.metered_calls_refused`` documents as meaning nobody counted.
    # The cell's handle on the run's cassette lane, already bound to its corpus, template and case,
    # so one kind instance can drive every cell without being told which it is driving.
    cell_cassettes = (
        cassettes.cell(template_id=template.id, test_case_id=test_case.id, model=model)
        if cassettes is not None
        else None
    )
    sink.cassettes = cell_cassettes
    # The cell's handle on the host's world, built here rather than by the kind so that what the
    # kind does to its world — the seed, the triggers, the end state — is on the sink whatever way
    # the cell ends. ``None`` for a host that declares no world. Built over the profile's registry, which
    # is the declaration; a host whose world is per-cell state binds this cell's own table on it
    # (``WorldSession.bind``) from ``prepare``, so no two cells — of this run or a concurrent one — share
    # a path to one world, and a host declaring ``binds_per_cell`` that forgets is refused at seed.
    # Commissioned whatever the run's stamp: the runner IS the rig, and the seed it applies through this
    # session is what arms the cell's events. A host grading a cell it witnessed builds its own session
    # with ``provenance="witnessed"``.
    # A template that declares preconditions has them asserted by the engine against the world at t=0 — read back
    # the moment the seed settles, before any turn (see below, after ``prepare``).
    world_session = (
        WorldSession(host.profile.world, provenance="commissioned", read_at_seed=bool(template.preconditions))
        if host.profile.world is not None
        else None
    )
    sink.world = world_session
    try:
        if cell_cassettes is not None:
            # The cassettes' one store read (a replay's recordings) or write (a capture's clear) before the cell,
            # off the loop: nothing the kind calls inside the cell reaches the store.
            await run_blocking(host.blocking_executor, cell_cassettes.open)
        # The subject arrives as a PAIR and the split is the point: the engine's snapshot is a
        # key, a label and content hashes, handed over here, while the host's rich object was
        # bound into the kind's factory by its host and is read by the kind alone.
        instance = await kind.prepare(
            subject_snapshot=subject_snapshot,
            variant_config=VariantConfig(candidate_model=model),
            world_seed=template.world_seed,
            # Every kind alike, and the reason this is an argument rather than something a
            # kind reaches for: the windows are this CELL's, minted above with its nonce, and
            # a kind wired for a whole run would otherwise have to be told which cell it is
            # driving to find them.
            span_window=trace_scopes,
            cassettes=cell_cassettes,
            world=world_session,
        )
    except CandidatePreparationFailed as failure:
        # A kind that cannot build its candidate records one cleanly excluded cell, under the
        # arm the kind itself named — because naming the wrong half of the apparatus sends an
        # operator to the wrong place, and only the kind knows which half it was.
        return _excluded_cell(
            error=failure.error,
            termination=failure.termination,
            preconditions=failure.preconditions,
        )
    except ReplayMiss:
        # A recording that cannot serve the run: the next cell reads the same recording, so it fails the run, its cell
        # recorded by the run's loop naming the call (owner ruling, #1162).
        raise
    except ApparatusError as fault:
        return _apparatus_cell(fault, during="prepare")
    if cell_cassettes is not None and not cell_cassettes.wired:
        # Refused before anything runs, and the RUN rather than the cell: a kind that does not wire
        # the handle it was given is the kind's own code, so every cell would do the same, and its
        # tools would run live under a replay, spending exactly what the replay exists not to spend.
        raise ValueError(
            f"candidate kind {candidate_kind_name!r} was handed this cell's cassettes in a "
            f"{cell_cassettes.mode} run and did not wire them; a kind wires its candidate's CassetteSeams "
            "through prepare's cassettes before returning, or the run launches with cassette_mode='off'"
        )
    if template.preconditions:
        # The engine asserts the template's presumptions itself, at t=0, for every kind — so a host whose kind forgets
        # cannot score a world that never held what the probe presumes as the subject's failure. A kind that asserts
        # them in ``prepare`` still may: a failure there excluded the cell above, and a pass is asked again here over
        # the same t=0 reading, which gives the same answer.
        failed = _failed_preconditions(template, test_case, world_session, world=host.profile.world)
        if failed is not None:
            error, outcomes = failed
            return _excluded_cell(error=error, termination="precondition_failed", preconditions=outcomes)
    # The candidate is what the cell now waits on; a kind refines this through the sink as its
    # work alternates with other components' — the conversational kind's with the simulator and the rig.
    sink.waiting_on("candidate")
    try:
        candidate = await kind.invoke(instance, test_case, sink)
        if world_session is not None and world_session.opened:
            # The world the cell LEFT, read back through every attached dimension's ``read`` handle once
            # ``invoke`` has returned — the reading the kind took to grade, if it took one, since the
            # session reads once. Here rather than in each kind, so a kind that never thought to read
            # its world still stores what its candidate left behind, and none can store the seed instead.
            sink.waiting_on("apparatus")
            # A perturbation schedule the kind never announced its turns for would leave a cell keyed as
            # perturbed with nothing perturbed: the kind's code, so refused here rather than recorded.
            world_session.require_schedule_announced(ran_its_course=_ran_its_course(candidate))
            await world_session.end_state()
    except ReplayMiss:
        # A recording that cannot serve the candidate: the next cell reads the same recording, so it fails the run
        # rather than reading on fewer cells in silence (owner ruling, #1162). The run's loop records the cell
        # ``apparatus_failed`` naming the call before it raises the miss.
        raise
    except ApparatusError as fault:
        # The rig broke under the candidate — a corrupt recording, a harness fault a kind's tool boundary
        # re-raised as the seam tells it to. That is THIS cell's exclusion, never the run's: every later
        # cell may meet a working rig. The cell's record is built from its sink, which closes the cassette
        # handle and folds its background work's spend.
        return _apparatus_cell(fault, during="invoke")
    finally:
        # However ``invoke`` ended — returned, raised, or cancelled by the deadline — the capture's
        # session ended here, and background work it left in flight is recorded as such. The
        # cut-short record closes it too (idempotently), for the exits that are built before this runs.
        if cell_cassettes is not None:
            cell_cassettes.close()
    sink.adopt(candidate)
    if cell_cassettes is not None:
        cell_cassettes.hold(candidate.async_deliveries, complete=True)
    # Held to the declaration before anything below reads the output — see :func:`hold_to_declaration`.
    hold_to_declaration(candidate_kind_name, judged_artifact, candidate)
    metered_cell = metered_cell_tally(options.metered_calls)

    # 3. Below the dispatch: ``output`` + ``mechanical_facts`` + telemetry, and nothing
    # kind-shaped. ``output`` is the judged artifact AND the stored transcript — one document,
    # because for every kind so far they are the same one.
    telemetry = candidate.telemetry
    # Held here so a kind that skipped a check is refused before the judge phase is paid for, and so the
    # judge reads the outcomes the cell will store; the assembly holds the output again, idempotently,
    # because it is what every completed cell — a witnessed one included — passes through.
    goal_outcomes = hold_to_goal_checks(candidate_kind_name, template.goal_state_checks, candidate)
    # Refused HERE, before the judge phase is paid for, though the rows are folded only when the
    # cell is assembled: a kind double-reporting its background work's spend is its own code, so
    # every cell would do it, and judging the cell first would spend on a record that cannot be built.
    refuse_inner_agent_usage(telemetry.usage)
    refuse_engine_derived_host_measures(candidate.host_measures)
    refuse_misfit_host_measures(candidate.host_measures, host.profile.measures)
    _hold_to_claim_criteria(candidate_kind_name, template, candidate)
    # Due before the dims are judged, so a cut striking while they are loses every criterion on the record, too.
    if (
        judge_service is not None
        and template.claim_criteria
        and candidate.claim_evidence is not None
        and _judgeable(candidate)
    ):
        sink.claiming = _ClaimsPhase(
            evidence=candidate.claim_evidence,
            criteria=tuple(criterion.name for criterion in template.claim_criteria),
            fingerprints=criterion_fingerprints(template, judge_service.default_client()),
        )

    # The trace sink's record of the candidate's own work, handed to the assembly whole: it reads
    # the spans and the three named latency buckets off it. ``None`` for a cell that wired no sink,
    # and for one whose kind opened no collection window.
    spans: CellTrace | None = None
    # Branching on whether a window CLOSED, not on what it yielded. ``collected is None``
    # would also be what a sink yielding None produces, and recording that as "nobody was
    # watching" would file a broken sink under the one state the design says must stay
    # distinguishable from it. Read through the record instead and let such a sink raise
    # where it can be attributed.
    if trace_scopes.harvested:
        collected = trace_scopes.collected
        if collected is None:
            raise TypeError(
                f"trace sink {type(host.trace_sink).__name__} closed a collection window having yielded "
                "None from cell_spans rather than a CellTrace"
            )
        spans = collected
        if collected.total_ms is None and host.trace_sink is not None:
            # The window opened, closed, and nothing the total is summed from landed in it.
            # The cell still leaves the cost-vs-latency comparison, so it is still disclosed —
            # separately, because the repair is the opposite one. "Opened no window" is fixed
            # by opening one; this is fixed on the candidate's own call path, which has to
            # emit the turn-root span the total is summed across (``summarize_span_durations_ms``
            # sums ``agent.invoke``). A kind driving a scripted client emits none by nature,
            # and that is a fixture reading an honest zero-coverage answer rather than a bug.
            log.warning(
                "Eval run %s: candidate kind %r opened a span collection window for test_case=%s and no "
                "turn-root span landed in it, so this cell reports no total latency and drops out of the "
                "cost-vs-latency comparison — the candidate's call path emits none",
                eval_run_id,
                candidate_kind_name,
                test_case.id,
            )
    elif host.trace_sink is not None and telemetry.untimed_reason is not None:
        # The kind SAYS there was nothing to time. The cell still leaves the latency axis — it
        # has no latency — but the warning below would blame the kind for an omission it did
        # not make, once per cell of every such run.
        log.info(
            "Eval run %s: candidate kind %r did no timed work for test_case=%s (%s); this cell reports no latency",
            eval_run_id,
            candidate_kind_name,
            test_case.id,
            telemetry.untimed_reason,
        )
    elif host.trace_sink is not None:
        # A sink was wired, the kind was handed this cell's windows, and none ever closed — so
        # the cell reports no latency at all, and `decompose_total_ms` and the frontier read
        # that as "timed nothing" and drop it from the axis every campaign compares cost
        # against. Said out loud because the alternative is a cell that silently leaves the
        # comparison. It is the kind's own omission, not a reach it lacks: the windows arrive
        # as ``prepare``'s ``span_window``, which every kind alike is given.
        log.warning(
            "Eval run %s: candidate kind %r opened no span collection window for test_case=%s, so this cell "
            "reports no latency at all and drops out of the cost-vs-latency comparison — every kind is handed "
            "this cell's windows as prepare's span_window and this one opened neither",
            eval_run_id,
            candidate_kind_name,
            test_case.id,
        )

    # 4. Judge — dual-score axes (transcript + outcome) are universal; per-dim
    # rubric scores only when the template declares dimensions. Judging needs a
    # judge service and a non-empty transcript under a served model; factory / immediate-error
    # slots (no trace) and a model the provider does not serve skip it and leave the scores None.
    judged = _unjudged_record()
    # Timed off a monotonic clock, not harvested: the judge emits no spans (llm.call
    # spans come from the candidate's own call path alone), and it runs after the harvest
    # closes, so it sits outside every turn-root span the total sums. None until the
    # phase actually runs — see LatencyMetrics.judge_ms.
    judge_ms: float | None = None
    # One gate whatever the kind (:func:`_judgeable`): empty output means nothing was produced to
    # judge, and a model the provider does not serve means what was produced is the setup's, not the
    # candidate's. Which axes are judged is the kind's declaration; what each reads is the evidence
    # the kind rendered, which the declaration check above guarantees is here.
    judge_evidence = candidate.judge_evidence
    if judge_service is not None and judge_evidence is not None and _judgeable(candidate):
        phase = _JudgePhase(
            judged_artifact=judged_artifact,
            evidence=judge_evidence,
            dims=tuple(scored_dim_ids([dim.name for dim in template.rubric], judged_artifact)),
            judge_config_ids=judge_service.judge_config_ids(template.rubric, judged_artifact=judged_artifact),
            boundary_dims=boundary_dim_names(template.rubric),
            **_unit_phase_fields(
                template,
                judge_service,
                candidate.claim_evidence,
                eval_run_id=eval_run_id,
                test_case_id=test_case.id,
            ),
        )
        sink.begin_judging(phase)
        judged, judge_ms = await _run_judge_phase(
            phase,
            template=template,
            test_case=test_case,
            judge_service=judge_service,
            goal_outcomes=goal_outcomes,
            concurrency=options.judge_concurrency,
            settled=sink.judged,
            eval_run_id=eval_run_id,
            sink=sink,
            gate=sink.judging_gate,
            awaiting_room=sink.wait_for_room,
            judge_billed=sink.judge_billed,
        )
    # 4b. Claims — each claim criterion the template declares, after the dims and on the same judge, over the claim
    # evidence the kind rendered, whatever the kind declares a judge reads (a kind graded by code included). A
    # criterion's every failure is its own loss, so nothing here moves the dims' scores or the trial's pass.
    claiming = sink.claiming
    if judge_service is not None and claiming is not None:
        sink.begin_claims()
        claims_ms = await _run_claims_phase(
            claiming,
            template=template,
            test_case=test_case,
            judge_service=judge_service,
            eval_run_id=eval_run_id,
            sink=sink,
            gate=sink.judging_gate,
            awaiting_room=sink.wait_for_room,
            judge_billed=sink.judge_billed,
            derivations=claim_derivations(host.profile),
            set_aside=judged.set_aside,
            web=options.web_search,
            rates=options.external_rates,
        )
        judged = _with_claims(judged, claiming, outcomes=sink.judged)
        judge_ms = claims_ms if judge_ms is None else judge_ms + claims_ms

    # Second (and final) conditions sample — see _sample_concurrent_eval_jobs. Taken after
    # the judging that closes the cell, so the whole window is covered. The assembly folds
    # in the busiest count the kind itself observed.
    concurrent_eval_jobs = _sample_concurrent_eval_jobs(options, concurrent_eval_jobs)

    # 5. Build the EvalResult and its trace — through the one assembly every completed cell takes,
    # the host-observed ones (:func:`~threetears.evals.run.witnessed.record_witnessed_cell`) included. The id is the
    # cell's own, derived from its coordinates so the cell has one row whichever holding of the run writes it; it is
    # the one thing, with the stamp, that a host recording a cell after the fact supplies instead.
    return assemble_completed_cell(
        scope_id=scope_id,
        eval_run_id=eval_run_id,
        test_case_id=test_case.id,
        model=model,
        candidate_kind=candidate_kind_name,
        k_iteration=k_iteration,
        subject_id=real_subject_id,
        variant=variant,
        judge_model=judge_model,
        output=candidate,
        measures=host.profile.measures,
        goal_checks=template.goal_state_checks,
        judged_artifact=judged_artifact,
        rate_table=options.external_rates,
        result_id=cell_result_id(eval_run_id, test_case.id, model, k_iteration),
        scored_at=utc_now_iso(),
        judged=judged,
        judge_ms=judge_ms,
        spans=spans,
        concurrent_eval_jobs=concurrent_eval_jobs,
        metered_cell=metered_cell,
        world_events=sink.world_events,
        end_state=sink.end_state,
    )


async def _run_judge_phase(
    phase: _JudgePhase,
    *,
    template: EvalTemplate,
    test_case: EvalTestCase,
    judge_service: JudgeService,
    goal_outcomes: list[GoalStateOutcome],
    concurrency: int,
    settled: list[tuple[str, JudgeOutcome]],
    eval_run_id: str,
    sink: CellSink | None,
    gate: _JudgingGate | None = None,
    awaiting_room: Callable[[bool], None] | None = None,
    judge_billed: Callable[[], float] | None = None,
) -> tuple[_JudgeRecord, float]:
    """Run one cell's judge phase and fold what it left, however it ended: the one judge phase a completed cell takes.

    The runner's cells and a judged witnessed cell (:func:`judge_witnessed_output`) both come through
    here, so a host-observed cell is scored by exactly the calls, the context and the fold a run's is.

    :param phase: What the judge reads and the dims it asks.
    :param template: The template whose intent and rubric the judge reads.
    :param test_case: The case the cell answered.
    :param judge_service: The judge.
    :param goal_outcomes: The cell's goal-state outcomes, which the judge reads beside the evidence.
    :param concurrency: Judge calls in flight at once.
    :param settled: A caller-owned list each returned call is appended to, so a caller whose deadline
        cancels the phase still holds what was paid for.
    :param eval_run_id: The run, for the log line a judge failure writes.
    :param sink: The cell's sink, which keeps each call in the cell's spend; ``None`` for a witnessed cell,
        which no run's cap bounds.
    :param gate: What admits the phase against the run's cost cap before any call is paid for
        (:class:`_JudgingGate`); a phase it sets aside asks nothing, and each of its dims names the cap. ``None``
        when no enforcing cap bounds the cell.
    :param awaiting_room: Told ``True`` as the phase starts waiting for the gate and ``False`` once admitted or set
        aside, so a deadline striking during the wait is read as the cap's, not the judge's.
    :param judge_billed: What the cell has been billed for judging so far, which the phase's hold counts its calls'
        bills against.
    :return: What the phase leaves on the result, and its wall clock in milliseconds.
    :raises CompletionProtocolDefect: A judge completion does not meet the protocol. Every other failure of the phase
        is folded into the record but the next; this one is the host's code, which every cell would meet, so it fails
        the run.
    :raises ApparatusError: The rig could not serve a judge call (a replayed judge's miss): it fails the run too.
    """
    judge_started = time.monotonic()
    context = build_judge_context(
        template=template,
        test_case=test_case,
        goal_outcomes=goal_outcomes,
        judged_artifact=phase.judged_artifact,
        judge_evidence=phase.evidence,
    )
    hold: _JudgeHold | None = None
    try:
        if gate is not None:
            ceiling = await _judging_ceiling(template, judge_service, context, phase.asked_units)
            if awaiting_room is not None:
                awaiting_room(True)
            hold = await gate.admit(ceiling, judge_billed)
            # Not in a ``finally``: a cancel during the wait leaves it set, for the deadline's arm to read.
            if awaiting_room is not None:
                awaiting_room(False)
        if gate is not None and hold is None:
            # Nothing was asked, so nothing was paid for and no dim carries a score: the cell is set aside.
            judged = _judge_record(phase, settled, unfinished=_JUDGING_SET_ASIDE, set_aside=True)
        elif hold is not None and hold.usd is None:
            judged = await _judge_one_call_at_a_time(
                phase, hold, template=template, judge_service=judge_service, context=context, settled=settled, sink=sink
            )
        else:
            outcomes = await judge_dims(
                template=template,
                judge_service=judge_service,
                concurrency=concurrency,
                settled=settled,
                sink=sink,
                context=context,
                units=phase.asked_units,
            )
            judged = _judge_record(phase, outcomes)
    except CompletionProtocolDefect:
        # The host's completion type breaks the protocol: not a judging outcome, and every cell would meet it,
        # so it fails the run (as a kind's defect does) instead of becoming an error on each dimension.
        log.error("Eval run %s: a judge completion breaks the protocol; the run fails", eval_run_id)
        raise
    except ApparatusError as fault:
        # The rig could not serve a judge call (a replayed judge's recording holds none for its prompt): no judging
        # outcome, and excluding the cell would let a replay read on fewer judgments in silence, so it fails the run
        # naming the call (owner ruling, #1162).
        log.error("Eval run %s: the judge's rig could not serve a call; the run fails: %s", eval_run_id, fault)
        raise
    except Exception as e:  # prawduct:ok-broad-except — judge boundary; a judge failure must not wedge the slot
        # NOSILENT: the judge record names every dim the phase did not finish as failed with this cause.
        contain(e, log=log, what=f"Judge service failed during eval run {eval_run_id}", level="error")
        # The calls that returned before it raised were paid for and keep their scores; the
        # rest are named as failed with the cause.
        judged = _judge_record(phase, settled, unfinished=f"the judge phase raised {type(e).__name__}: {e}")
    finally:
        # Released on every exit, a cancel's included: what the phase spent is on the cell's sink by now, which the
        # gate counts until the cell is recorded.
        if hold is not None:
            hold.release()
        # Stamped on the way out of EVERY exit, not just the scoring one. A judge
        # that raised after two minutes spent those two minutes, and leaving the
        # phase untimed there would file real wall-clock under the same absence as
        # a run that never had a judge at all — judge_error is what says it failed.
        judge_ms = (time.monotonic() - judge_started) * 1000.0
    return judged, judge_ms


async def _judge_one_call_at_a_time(
    phase: _JudgePhase,
    hold: _JudgeHold,
    *,
    template: EvalTemplate,
    judge_service: JudgeService,
    context: JudgeContext,
    settled: list[tuple[str, JudgeOutcome]],
    sink: CellSink | None,
) -> _JudgeRecord:
    """Judge a phase the judge cannot price, holding the run's judging alone: one call at a time, each sent only
    while the run is within its cap, so the run passes its cap by the last call at most.

    :param phase: What the judge reads and the dims it asks.
    :param hold: The phase's hold, which holds the run's judging alone.
    :param template: The run's template.
    :param judge_service: The judge.
    :param context: What every call reads.
    :param settled: The caller-owned list each returned call is appended to.
    :param sink: The cell's sink, which keeps each call in the cell's spend.
    :return: The phase's record; a dim not asked because the cap was reached names it.
    """
    unit_calls = phase.unit_calls
    for dim in (*phase.dims, *unit_calls):
        # A dim the judge already failed makes the cell the judge's fault, which a re-judge recovers; it is excluded
        # as that, never filed under the cap, though the cap keeps the dims after it unasked and names itself on them.
        # A unit's failed call is the unit's alone, and faults no cell.
        judge_faulted = bool(fold_judge_outcomes([pair for pair in settled if pair[0] not in unit_calls]).errors)
        # A refusal on a unit call sets the cell aside only when nothing of it was judged yet (a template of unit
        # dimensions alone, refused before its first unit); otherwise it is the units', as a criterion's is.
        if not hold.may_send(judge_faulted=judge_faulted, counts_cell=dim not in unit_calls or not settled):
            return _judge_record(phase, settled, unfinished=_JUDGING_SET_ASIDE, set_aside=not judge_faulted)
        await judge_dims(
            template=template,
            judge_service=judge_service,
            context=context,
            concurrency=1,
            only=frozenset({dim}),
            settled=settled,
            sink=sink,
            units=phase.asked_units,
        )
    return _judge_record(phase, settled)


class _ClaimsClient:
    """The judge's client as one claim criterion's calls see it: each completion billed to the cell, and each call
    sent only within the criterion's hold against the run's cost cap.

    A priced hold sends a call only while what the criterion has billed and the call's own ceiling fit the ceiling it
    was admitted at, so the criterion never spends past what the cap set aside for it; a call that would is refused,
    and the criterion is lost as ``hold_exceeded``: the ceiling was priced from what each step's reply may echo
    (:func:`~threetears.evals.kernel.claims.extraction.echo_chars`), and a reply that outgrew it is the pricing's miss,
    never the cap's. A hold the judge could not price sends a call only while the run is within its cap
    (:meth:`_JudgeHold.may_send`), as a dimension's call under such a hold is, and its refusal is the cap's
    (``cost_cap``). Either refusal is :class:`~threetears.evals.kernel.claims.failures.ClaimGradingFailed`, which a
    ground call's loss keeps to groundedness and every other call's makes the criterion's.

    Each completion is billed once, as it is read: its spend and, where its client reports them, the settings it was
    sent with. A completion whose ``sent_settings`` is the wrong type is billed for its spend alone and refused here
    (:class:`~threetears.evals.schema.completion.CompletionProtocolDefect`), so no later fold of the cell's judge rows
    reads it again: what it cost is counted wherever the cell is recorded, and the step that asked meets the defect.

    A call the provider refused **for the calling account** (the host's describer says so: out of credit, the key
    refused) is recorded on the phase (:attr:`_ClaimsPhase.account_refusal`) before it is raised to the step that
    asked, whichever step that is, so the run stops after the cell as it does on a dimension's refusal: every later
    call meets the same key.
    """

    def __init__(
        self,
        inner: Any,
        *,
        phase: _ClaimsPhase,
        sink: CellSink | None,
        hold: _JudgeHold | None,
        criterion: str,
        web: WebSearch | None = None,
        query_price: tuple[float | None, str | None] = (None, None),
        failure_describer: ProviderFailureDescriber | None = None,
    ) -> None:
        """Bind the judge's client, the phase that keeps its completions, the cell's sink and the criterion's hold.

        :param inner: The judge's client, which names its model.
        :param phase: The cell's claims phase, which keeps every completion for the cell's judge rows.
        :param sink: The cell's sink, which counts each completion in its judge spend; ``None`` for a witnessed cell.
        :param hold: The criterion's hold against the run's cost cap; ``None`` when no enforcing cap bounds the cell.
        :param criterion: The criterion's name, for a refusal.
        :param web: The run's web search, which :meth:`search` sends to; ``None`` when the run has none.
        :param query_price: What one search is billed, and where that figure comes from (:func:`query_price`).
        :param failure_describer: The judge's reading of what the client raises, which says whether a refusal was the
            calling account's; ``None`` reads none.
        """
        self._inner = inner
        self._phase = phase
        self._sink = sink
        self._hold = hold
        self._criterion = criterion
        self._web = web
        self._query_price = query_price
        self._failure_describer = failure_describer
        self._billed: float | None = 0.0
        #: Whether the run's cost cap refused a call (rather than the criterion's own hold), so no later criterion asks.
        self.refused_by_cap = False
        self.model_name: str = getattr(inner, "model_name", "")

    async def aclose(self) -> None:
        """Release nothing: the judge's client is the judge service's, which releases it with the run."""

    async def __aenter__(self) -> _ClaimsClient:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, Any] | None = None
    ) -> CompletionResult:
        """Send one call within the criterion's hold, and bill what it returns.

        :raises ClaimGradingFailed: The run's cap has too little left for the call (``cost_cap``), or the call would
            spend past the ceiling the criterion was held at (``hold_exceeded``).
        :raises CompletionProtocolDefect: The completion's ``sent_settings`` is the wrong type; its spend is billed.
        """
        if self._hold is not None:
            self._admit(system=system, user=user, response_format=response_format)
        try:
            completion: CompletionResult = await self._inner.generate(
                system=system, user=user, response_format=response_format
            )
        except ApparatusError:
            # A replay's miss is the rig's, never the provider's answer about the account.
            raise
        except Exception as refused:  # prawduct:ok-broad-except — provider boundary; read for the account, re-raised
            self._note_account_refusal(refused)
            raise
        try:
            read = CallUsage.of(completion)
        except CompletionProtocolDefect:
            self._bill(CallUsage.billed(completion))
            raise
        self._bill(read)
        return completion

    def _note_account_refusal(self, refused: Exception) -> None:
        """Record on the phase a refusal the host's describer charges to the calling account; read nothing else.

        :param refused: What the call raised.
        """
        if self._failure_describer is None or self._phase.account_refusal is not None:
            return
        failure = describe_failure(
            self._failure_describer, refused, logger=log, where=f"claim criterion {self._criterion!r}'s call"
        )
        if failure.owner == "account":
            self._phase.account_refusal = f"{self._criterion}: {failure.description}"

    def _bill(self, usage: CallUsage) -> None:
        """Count one call's spend in the criterion's hold and the cell's, and keep it for the cell's judge rows."""
        self._phase.billed.append(usage)
        self._billed = None if self._billed is None or usage.cost_usd is None else self._billed + usage.cost_usd
        if self._sink is not None:
            self._sink.add_spend("judge", usage.cost_usd)

    async def search(self, query: str) -> WebSearchResult:
        """Send one search to the run's web port within the criterion's hold, and bill it, answered or not
        (:func:`~threetears.evals.kernel.claims.web.send_search`): at what its result reports it cost, else at the
        query price (:func:`~threetears.evals.kernel.claims.web.query_price`).

        A search is admitted at its query price, before its cost is known, and billed at what its result reports. A
        port that reports more than that price spends past the criterion's hold by that one search alone: its bill is
        counted before anything else is admitted, so the next call or search is refused (``hold_exceeded``) and the
        claims left read ``skipped_cap``. The overshoot is at most one search's excess over its price, per criterion.

        :param query: The search, as the judge wrote it.
        :return: Its result.
        :raises ClaimGradingFailed: The run's cap has too little left for it (``cost_cap``), it would spend past the
            ceiling the criterion was held at (``hold_exceeded``), or the port failed it (``port_error``): each the web
            step's to read, never the criterion's loss.
        :raises ApparatusError: The port could not serve it from its recording (a replay's miss); nothing is billed.
        """
        web = self._web
        if web is None:
            raise RuntimeError("a claims client was asked to search with no web port bound")
        if self._hold is not None:
            self._admit_amount(self._query_price[0], what="its next search")
        return await send_search(web, query, criterion=self._criterion, bill=self._bill_search)

    def _bill_search(self, reported: float | None, searched: bool) -> None:
        """Count one search's price in the criterion's hold and the cell's, and keep it for the cell's judge rows.

        :param reported: What the port reported the search cost, which wins over the query price; None when it
            reported nothing.
        :param searched: Whether the port sent a search; an answer it served without one is billed no query.
        """
        assert self._web is not None
        bill = search_bill(self._web, reported, self._query_price, searched=searched)
        self._phase.searched.append(bill)
        self._billed = None if self._billed is None or bill.cost_usd is None else self._billed + bill.cost_usd
        if self._sink is not None:
            self._sink.add_spend("judge", bill.cost_usd)

    def _admit(self, *, system: str, user: str, response_format: dict[str, Any] | None) -> None:
        """Refuse a call the criterion's hold has no room for.

        :raises ClaimGradingFailed: It has none (``cost_cap`` or ``hold_exceeded``, :meth:`_admit_amount`).
        """
        hold = self._hold
        assert hold is not None
        ceiling = (
            call_ceiling(self._inner, system=system, user=user, response_format=response_format)
            if hold.usd is not None and self._billed is not None
            else None
        )
        self._admit_amount(ceiling, what="its next call")

    def _admit_amount(self, ceiling: float | None, *, what: str) -> None:
        """Refuse a call or search, of at most ``ceiling``, the criterion's hold has no room for.

        :raises ClaimGradingFailed: It would spend past the ceiling the criterion was priced and held at
            (``hold_exceeded``: its price assumed less of it than it came to, which is no cost cap), or the run's cap
            has too little left for it (``cost_cap``).
        """
        hold = self._hold
        assert hold is not None
        if hold.usd is not None and self._billed is not None:
            if ceiling is not None:
                if self._billed + ceiling <= hold.usd:
                    return
                raise ClaimGradingFailed(
                    f"claim criterion {self._criterion!r} has billed {self._billed} of the {hold.usd} its hold set "
                    f"aside, and {what} would cost up to {ceiling}, more than the hold has left for it: the ceiling it"
                    " was priced at assumed less of it than it came to",
                    loss="hold_exceeded",
                )
        if not hold.may_send(counts_cell=False):
            self.refused_by_cap = True
            raise ClaimGradingFailed(
                f"the run's cost cap had too little left for claim criterion {self._criterion!r}'s {what.removeprefix('its ')}",
                loss="cost_cap",
            )


async def _settle_pending_claims(
    host: EvalHost, run: EvalRun, template: EvalTemplate, *, through_epoch: int, lose_untraced: bool = True
) -> None:
    """Settle the run's rows pending their trace, written at or before ``through_epoch``, off the loop
    (:func:`~threetears.evals.run.rejudge.settle_pending_claims`); a store that cannot list them is logged, never
    raised, since the cells it would settle are already written and each row records its own pending state."""
    if not template.claim_criteria:
        return
    try:
        await run_blocking(
            host.blocking_executor,
            partial(
                settle_pending_claims,
                host.storage,
                run.id,
                run.scope_id,
                template,
                through_epoch=through_epoch,
                lose_untraced=lose_untraced,
                derivations=claim_derivations(host.profile),
            ),
        )
    except StorageError as unlisted:
        # NOSILENT: every row it would settle records itself pending; a later holding or a re-judge settles it.
        log.error("Eval run %s: its rows pending their trace could not be settled: %s", run.id, unlisted)


async def _run_claims_phase(
    phase: _ClaimsPhase,
    *,
    template: EvalTemplate,
    test_case: EvalTestCase,
    judge_service: JudgeService,
    eval_run_id: str,
    sink: CellSink | None,
    derivations: Mapping[str, ClaimDerivation],
    gate: _JudgingGate | None = None,
    awaiting_room: Callable[[bool], None] | None = None,
    judge_billed: Callable[[], float] | None = None,
    set_aside: bool = False,
    web: WebSearch | None = None,
    rates: ExternalRateTable | None = None,
) -> float:
    """Grade a cell under each claim criterion its template declares, in order, each under its own hold.

    Run after the rubric dimensions, on the same judge, so the dims' hold is released before the first criterion is
    admitted and each criterion's before the next. A criterion is admitted against the run's cost cap on its own
    ceiling (:func:`~threetears.evals.kernel.claims.grading.criterion_ceiling`), and one the cap sets aside is lost to
    it (``cost_cap``) with every criterion after it, since spend only grows: the dims' scores stand. Each criterion's
    outcome lands on ``phase`` as it is decided, so a deadline striking inside one keeps the rest.

    A criterion with a web budget checks the claims nominated for it on ``web``, each search billed to the cell's
    judge role at :func:`_query_price` and held to the criterion's hold like a call.

    **Every way a criterion fails is its own loss, never a judge error**: a step's reply cut short, unreadable or past
    its repairs, the cap, the provider failing a call (``provider_error``) and a grade over the trace's cap. A lost
    ground step costs only groundedness, and a failed web step (the port failing a search, ``port_error``, never
    retried; or any of the above in a web call) only the web's decisions, each riding on the tally while truth stands.
    A cost-cap refusal inside the web step is no loss: the claims it left unchecked read ``skipped_cap``. The cell
    keeps its pass, its rubric scores and every other criterion. A lost ground step costs only groundedness, and rides
    on the tally. Raised instead, as the dims' phase raises them, and failing the run: a completion that breaks the
    protocol in the extraction or a truth call, and a call the rig could not serve (a replay's miss).

    :param phase: The cell's claims phase, which each criterion's outcome lands on.
    :param template: The template, whose claim criteria are graded.
    :param test_case: The case, whose reference key's facts are case evidence.
    :param judge_service: The judge, whose default client the calls are sent on.
    :param eval_run_id: The run, for the log line a failure writes.
    :param sink: The cell's sink, which counts each call in the cell's spend; ``None`` for a witnessed cell.
    :param gate: What admits each criterion against the run's cost cap; ``None`` when no enforcing cap bounds the
        cell.
    :param awaiting_room: Told ``True`` as a criterion starts waiting for the gate and ``False`` once admitted or set
        aside, so a deadline striking during the wait is read as the cap's.
    :param judge_billed: What the cell has been billed for judging so far, which each hold counts its calls against.
    :param set_aside: Whether the cap already set the cell's dims aside: then no criterion is asked, and each is lost
        to the cap.
    :param web: The run's web search; ``None`` when it has none, which launch refuses for a criterion with a web
        budget.
    :param rates: The run's rate table, which may price the port's queries.
    :param derivations: The host's readings of each criterion (``claim_derivations(profile)``), made with its tally.
    :return: The phase's wall clock in milliseconds.
    :raises CompletionProtocolDefect: A completion in the extraction or a truth call breaks the protocol.
    :raises ApparatusError: The rig could not serve a call.
    """
    started = time.monotonic()
    try:
        criteria = {criterion.name: criterion for criterion in template.claim_criteria}
        client = judge_service.default_client()
        price = query_price(web, rates) if web is not None else (None, None)
        capped = set_aside
        if _over_the_trace(
            phase.evidence,
            eval_run_id=eval_run_id,
            test_case_id=test_case.id,
            loses="every claim criterion is lost as evidence_over_cap",
        ):
            # The evidence alone outgrows the trace: no grade could be stored beside it, so none is asked, and the
            # evidence is not stored either. Each criterion is lost to the cap, which the kind's own truncation avoids.
            phase.stored = False
            phase.failures.update(dict.fromkeys(phase.criteria, "evidence_over_cap"))
            return 0.0
        for name in phase.criteria:
            criterion = criteria[name]
            if not phase.evidence.segments:
                # The candidate said nothing: the criterion asks nothing, so it is neither admitted against the cap nor
                # lost to it, and its grade lists no claim (a silent tally, no loss).
                silent = await grade_criterion(
                    criterion,
                    phase.evidence,
                    key=test_case.reference,
                    client=client,
                    graded=phase.grades,
                    derivation=derivations.get(name),
                    cut=None,
                )
                phase.grades[name] = silent.grade
                phase.tallies[name] = silent.tally
                continue
            if capped:
                phase.failures[name] = "cost_cap"
                continue
            hold: _JudgeHold | None = None
            if gate is not None:
                ceiling: float | None
                try:
                    await refresh_prices(client)
                    ceiling = criterion_ceiling(
                        criterion, phase.evidence, key=test_case.reference, client=client, query_usd=price[0]
                    )
                except (
                    Exception
                ) as e:  # prawduct:ok-broad-except — judge boundary; an unpriced criterion is admitted alone
                    # NOSILENT: the criterion is admitted unpriced, one call at a time, each only within the cap.
                    contain(
                        e,
                        log=log,
                        what=f"Claim criterion {name} for case={test_case.id} could not be priced",
                        level="warning",
                    )
                    ceiling = None
                if awaiting_room is not None:
                    awaiting_room(True)
                hold = await gate.admit(ceiling, judge_billed, counts_cell=False, criterion=name)
                # Not in a ``finally``: a cancel during the wait leaves it set, for the deadline's arm to read.
                if awaiting_room is not None:
                    awaiting_room(False)
                if hold is None:
                    capped = True
                    phase.failures[name] = "cost_cap"
                    continue
            # The phase owns the sink, so whatever ends the grade (a loss raised past it, or the deadline's cancel), the
            # calls made before it stay on the phase that every ending's record reads.
            calls_made = phase.sinks[name] = ClaimCallSink()
            claims_client = _ClaimsClient(
                client,
                phase=phase,
                sink=sink,
                hold=hold,
                criterion=name,
                failure_describer=judge_service.failure_describer,
                web=web,
                query_price=price,
            )
            try:
                graded = await grade_or_loss(
                    criterion,
                    phase.evidence,
                    key=test_case.reference,
                    client=claims_client,
                    graded=phase.grades,
                    what=f"Eval run {eval_run_id}: claim criterion {name} for case={test_case.id}",
                    derivation=derivations.get(name),
                    # Graded now, under its own evidence's cut.
                    cut=None,
                    truth_kept=partial(phase.provisional.__setitem__, name),
                    search=claims_client.search if web is not None and criterion.web is not None else None,
                    sink=calls_made,
                )
            except CompletionProtocolDefect:
                log.error("Eval run %s: a claims completion breaks the protocol; the run fails", eval_run_id)
                raise
            except ApparatusError as fault:
                log.error(
                    "Eval run %s: the judge's rig could not serve a claims call; the run fails: %s", eval_run_id, fault
                )
                raise
            else:
                if isinstance(graded, CriterionLoss):
                    phase.failures[name] = graded.loss
                    if graded.step is not None:
                        phase.failure_steps[name] = graded.step
                else:
                    phase.grades[name] = graded.grade
                    phase.tallies[name] = graded.tally
                if not isinstance(graded, CriterionLoss) and graded.ground_failure is not None:
                    # Recorded on the grade and its tally; logged so an operator sees which step was lost and why.
                    log.warning(
                        "Eval run %s: claim criterion %s lost its ground step case=%s (%s): %s",
                        eval_run_id,
                        name,
                        test_case.id,
                        graded.tally.ground_loss,
                        graded.ground_failure,
                    )
                if not isinstance(graded, CriterionLoss) and graded.web_failure is not None:
                    log.warning(
                        "Eval run %s: claim criterion %s lost its web step case=%s (%s); truth stands: %s",
                        eval_run_id,
                        name,
                        test_case.id,
                        graded.tally.web_loss,
                        graded.web_failure,
                    )
            finally:
                if hold is not None:
                    hold.release()
                # The run's cap refused a call: spend only grows, so no later criterion is asked, nor counted again.
                capped = capped or claims_client.refused_by_cap
            # Decided, so what its truth step kept is no longer what a deadline would fall back on. Not in the
            # ``finally``: a deadline's cancel unwinds through that, and the deadline's arm reads what was kept.
            phase.provisional.pop(name, None)
    finally:
        elapsed = (time.monotonic() - started) * 1000.0
    return elapsed


def _with_claims(
    judged: _JudgeRecord, phase: _ClaimsPhase, *, outcomes: list[tuple[str, JudgeOutcome]]
) -> _JudgeRecord:
    """A cell's judge record with what its claim criteria left: their tallies and losses, and their calls and searches
    folded into the judge rows beside the dims'.

    :param judged: What the dims' phase left, or the unjudged record.
    :param phase: The claims phase, finished: what it left, every completion its calls returned and every search.
    :param outcomes: The dims' calls that returned, whose rows the record's usage is folded from again.
    :return: The record.
    """
    folded = fold_judge_outcomes(outcomes, also_billed=phase.billed, also_searched=phase.searched)
    return judged._replace(usage=folded.usage, claims=phase.record())


def _refuse_claim_criteria_unjudged(
    template: EvalTemplate,
    *,
    judged: bool,
    web: WebSearch | None = None,
    rates: ExternalRateTable | None = None,
    enforced: bool = False,
) -> None:
    """Refuse a run whose template's claim criteria nothing would grade, or would grade otherwise than declared.

    A claim criterion is graded by the run's judge, so a run of a template declaring one needs a judge, whatever its
    kind declares a judge reads; without one its criteria would grade nothing and say nothing. A criterion with a web
    budget checks its nominated claims on the run's web search, so it needs one: run without, it would grade every
    nominated claim ``unverifiable`` under a fingerprint that says the web was asked. Under an enforcing cost cap the
    search must be priced, by a rate the run declares for ``(identity, "query")`` or by the port's own
    ``price_ceiling``: an unpriced search could spend past what the cap set aside.

    :param template: The run's template.
    :param judged: Whether the run has a judge.
    :param web: The run's web search, or ``None``.
    :param rates: The run's rate table, or ``None``.
    :param enforced: Whether an enforcing cost cap bounds the run.
    :raises ValueError: The template declares claim criteria or unit dimensions and the run has no judge; a criterion
        declares a web budget and the run has no web search, or one with no identity; the port's ceiling is no amount;
        or the search is unpriced under an enforcing cap.
    """
    if template.unit_rubric and not judged:
        raise ValueError(
            f"template {template.name!r} declares unit dimensions "
            + ", ".join(repr(dim.name) for dim in template.unit_rubric)
            + ", which the run's judge asks once per unit, and this run has no judge; build its judge "
            "(build_judge_service) for the kind"
        )
    if not template.claim_criteria:
        return
    if not judged:
        raise ValueError(
            f"template {template.name!r} declares claim criteria "
            + ", ".join(repr(criterion.name) for criterion in template.claim_criteria)
            + ", which the run's judge grades, and this run has no judge; build its judge (build_judge_service) for "
            "the kind, whatever it declares a judge reads"
        )
    refuse_web_without_search(
        template.claim_criteria,
        template=template.name,
        web=web,
        rates=rates,
        enforced=enforced,
    )


def _hold_to_claim_criteria(kind_name: str, template: EvalTemplate, output: CandidateOutput) -> None:
    """Refuse output a template's claim criteria cannot grade.

    A template that declares claim criteria owes them the kind's claim evidence for every output it produced, whatever
    the kind declares a judge reads: without it the criteria would grade nothing and say nothing, and no reader could
    tell a kind that forgot from a candidate that said nothing. A candidate that said nothing in an output holding
    other parties' lines is evidence with no segment, which is graded with no call and read as silent. Evidence that
    declares no documents under a criterion naming ``grounded_in`` is graded too: its ground step alone is lost
    (``documents_undeclared``), and truth stands. An empty output owes none: nothing was produced, and nothing is
    graded.

    :param kind_name: The kind, for the refusal's message.
    :param template: The template, whose claim criteria the output is held to.
    :param output: What the kind produced.
    A template's unit dimensions are owed the same evidence, whose segments are the units they are asked once each,
    and the kind's judge evidence, whose case material each unit is read against.

    :raises ValueError: The output is not empty and carries no claim evidence, or (under unit dimensions) no judge
        evidence.
    """
    if not output.output:
        return
    if template.unit_rubric and (output.claim_evidence is None or output.judge_evidence is None):
        missing = " and ".join(
            name
            for name, present in (("claim_evidence", output.claim_evidence), ("judge_evidence", output.judge_evidence))
            if present is None
        )
        raise ValueError(
            f"candidate kind {kind_name!r} produced output and rendered no {missing}, and template {template.name!r} "
            "declares unit dimensions "
            + ", ".join(repr(dim.name) for dim in template.unit_rubric)
            + "; each is asked once per unit of the kind's claim evidence, each unit read against its judge evidence's "
            "case material"
        )
    if not template.claim_criteria:
        return
    evidence = output.claim_evidence
    if evidence is None:
        raise ValueError(
            f"candidate kind {kind_name!r} produced output and rendered no claim_evidence, and template "
            f"{template.name!r} declares claim criteria "
            + ", ".join(repr(criterion.name) for criterion in template.claim_criteria)
            + "; the kind renders its output's segments and documents for them, with no segment where the candidate "
            "said nothing"
        )


async def judge_witnessed_output(
    *,
    template: EvalTemplate,
    test_case: EvalTestCase,
    output: CandidateOutput,
    goal_outcomes: list[GoalStateOutcome],
    judged_artifact: JudgedArtifact,
    judge_service: JudgeService,
    concurrency: int,
    eval_run_id: str,
    settled: list[tuple[str, JudgeOutcome]] | None = None,
    kind_name: str = "the witnessed cell's kind",
    claims_billed: list[object] | None = None,
    web_search: WebSearch | None = None,
    external_rates: ExternalRateTable | None = None,
    enforced: bool = False,
    claims_searched: list[SearchBill] | None = None,
    derivations: Mapping[str, ClaimDerivation] = MappingProxyType({}),
) -> tuple[_JudgeRecord, float] | tuple[None, None]:
    """Judge a host-observed cell's output through the runner's own judge phase, and its claims through the runner's
    own claims phase, as the runner gates them.

    The gate is the runner's (:func:`_judgeable`): an output with nothing in it, or whose candidate's model the
    provider does not serve, is not judged. Its dims are judged when it rendered judge evidence, and its template's
    claim criteria graded when it rendered claim evidence, after the dims, whatever the kind declares a judge reads.
    Used by :func:`~threetears.evals.run.witnessed.record_witnessed_cell` for a judged witnessed run.

    **A criterion with a web budget checks its nominated claims on ``web_search``**, as a run's cell does: refused
    before any call by the run's own rule (no search, a search with no identity, a ceiling that is no amount, or an
    unpriced search under an enforced ceiling), each search billed to the cell's judge role at what it reports, else
    the declared rate, else its ceiling, and bounded by the criterion's web budget. A failed web step is its own loss
    (``web_loss``) and a web check the budget left reads ``skipped_cap``; truth stands either way. A witnessed cell is
    held to its run's ceiling between cells, not inside one, so nothing inside its claims phase is refused by a cap.

    :param template: The template whose intent and rubric the judge reads.
    :param test_case: The case the observation answers.
    :param output: What the candidate produced.
    :param goal_outcomes: The goal-check outcomes the cell will store (:func:`hold_to_goal_checks`), which
        the judge reads.
    :param judged_artifact: What the kind declares a judge reads.
    :param judge_service: The judge, built from the run's recorded apparatus.
    :param concurrency: Judge calls in flight at once.
    :param eval_run_id: The run.
    :param settled: A caller-owned list each returned call is appended to, the defect's billed call included,
        so a caller the phase raised to still holds what was paid for; ``None`` when it keeps none.
    :param kind_name: The kind the run recorded the cell under, for a refusal's message.
    :param claims_billed: A caller-owned list each claims call's completion is appended to as it is billed, the
        defect's included, so a caller the phase raised to still counts what its claims calls were paid; ``None`` when
        it keeps none.
    :param web_search: The web search a criterion with a web budget checks its nominated claims on; ``None`` when the
        host hands none, which refuses such a criterion.
    :param external_rates: The rate table that may price the search's queries, ``(identity, "query")``; ``None`` for
        none.
    :param enforced: Whether the run's judging is held to an enforced ceiling, under which every search must be
        priced.
    :param claims_searched: A caller-owned list each search is appended to as it is billed, so a caller the phase
        raised to still counts what its searches cost; ``None`` when it keeps none.
    :param derivations: The host's readings of each claim criterion (``claim_derivations(profile)``), made with each
        criterion's tally; empty for a host that derives none. A witnessed cell's recording passes its host's.
    :return: What the phases left and their wall clock; ``(None, None)`` when the output gave them nothing to judge.
    :raises CompletionProtocolDefect: A judge completion does not meet the protocol — the host's defect, never a
        judge error on the cell.
    :raises ApparatusError: The rig could not serve a call or a search (a replay's miss).
    :raises ValueError: The template declares claim criteria the output cannot be graded on
        (:func:`_hold_to_claim_criteria`), or one with a web budget that could not search as declared.
    """
    _refuse_claim_criteria_unjudged(template, judged=True, web=web_search, rates=external_rates, enforced=enforced)
    _hold_to_claim_criteria(kind_name, template, output)
    claims_due = bool(template.claim_criteria) and output.claim_evidence is not None
    if not _judgeable(output) or (output.judge_evidence is None and not claims_due):
        return None, None
    outcomes = settled if settled is not None else []
    judged: _JudgeRecord = _unjudged_record()
    judge_ms: float | None = None
    if output.judge_evidence is not None:
        phase = _JudgePhase(
            judged_artifact=judged_artifact,
            evidence=output.judge_evidence,
            dims=tuple(scored_dim_ids([dim.name for dim in template.rubric], judged_artifact)),
            judge_config_ids=judge_service.judge_config_ids(template.rubric, judged_artifact=judged_artifact),
            boundary_dims=boundary_dim_names(template.rubric),
            **_unit_phase_fields(
                template,
                judge_service,
                output.claim_evidence,
                eval_run_id=eval_run_id,
                test_case_id=test_case.id,
            ),
        )
        judged, judge_ms = await _run_judge_phase(
            phase,
            template=template,
            test_case=test_case,
            judge_service=judge_service,
            goal_outcomes=goal_outcomes,
            concurrency=concurrency,
            settled=outcomes,
            eval_run_id=eval_run_id,
            sink=None,
        )
    if claims_due and output.claim_evidence is not None:
        claiming = _ClaimsPhase(
            evidence=output.claim_evidence,
            criteria=tuple(criterion.name for criterion in template.claim_criteria),
            fingerprints=criterion_fingerprints(template, judge_service.default_client()),
            billed=claims_billed if claims_billed is not None else [],
            searched=claims_searched if claims_searched is not None else [],
        )
        claims_ms = await _run_claims_phase(
            claiming,
            template=template,
            test_case=test_case,
            judge_service=judge_service,
            eval_run_id=eval_run_id,
            sink=None,
            web=web_search,
            rates=external_rates,
            derivations=derivations,
        )
        judged = _with_claims(judged, claiming, outcomes=outcomes)
        judge_ms = claims_ms if judge_ms is None else judge_ms + claims_ms
    assert judge_ms is not None
    return judged, judge_ms


#: The exclusions that are a fault the harness recorded on the cell (``infra_error``), which a run whose every cell
#: met one measured nothing from: the rig's, and a model the provider does not serve. Neither a judge call's error
#: alone (a re-judge recovers it) nor judging the cost cap set aside (a re-judge recovers that too) nor a cut-off judge
#: reply nor a "can't tell".
_RECORDED_FAULTS: frozenset[ExclusionCause | None] = frozenset({"infra", "model_unserved"})


def _judgeable(output: CandidateOutput) -> bool:
    """Whether a cell's output is the candidate's to judge: it produced something, under a model its provider serves.

    A model the provider does not serve (``CandidateOutput.model_unserved``) gates the judge whatever ``output``
    holds. A conversing kind goes on past a failed call, so its transcript is not empty: it holds the simulated
    user's lines and turns with no reply, and judging those scores the setup as the candidate's failure, a paid
    judge call per cell.

    :param output: What the kind returned.
    :return: True when the judge phase may run on it.
    """
    return bool(output.output) and not output.model_unserved


def hold_to_declaration(kind_name: str, judged_artifact: JudgedArtifact, output: CandidateOutput) -> None:
    """Refuse output that contradicts the kind's own declaration of what a judge reads.

    A judge reads nothing but the evidence the kind renders — the engine has no transcript or
    subject renderer to fall back on — so a judged kind owes it for every output it produced, and an
    unjudged kind rendering some is contradicting its own declaration. An EMPTY output owes none
    whatever the kind: it is a cell that produced nothing, and nothing is judged.

    One check for both callers that record a completed cell: the runner, before its judge phase
    reads the output, and :func:`~threetears.evals.run.witnessed.record_witnessed_cell`, whose host declares the same
    thing for the kind that produced what it observed.

    :param kind_name: The kind, for the refusal's message.
    :param judged_artifact: What the kind declares a judge reads.
    :param output: What the kind produced.
    :raises CandidateKindDefect: The output contradicts the declaration.
    """
    has_evidence = output.judge_evidence is not None
    if judged_artifact is JudgedArtifact.UNJUDGED:
        contradicts = has_evidence
    else:
        contradicts = bool(output.output) and not has_evidence
    if contradicts:
        raise CandidateKindDefect(kind_name, declared=judged_artifact, has_evidence=has_evidence)


#: The stop causes of a conversation that ran to its own end, past any turn it would announce; with no stop
#: cause (a kind that does not converse), a clean cell ran its course too (:func:`_ran_its_course`).
_RAN_ITS_COURSE_STOP_CAUSES = frozenset({ConversationStopCause.MAX_TURNS})


def _ran_its_course(output: CandidateOutput) -> bool:
    """Whether a cell ran to its own end, so it must have announced a turn under a perturbation schedule.

    No error on the output, and a conversation — if the kind held one —
    that stopped on its turn budget. Every other ending may have come before turn 1
    (:meth:`~threetears.evals.kernel.world_session.WorldSession.require_schedule_announced`).

    :param output: What the kind returned.
    :return: ``True`` when the cell ran its course.
    """
    if output.infra_errors or output.candidate_errors:
        return False
    return output.stop_cause is None or output.stop_cause in _RAN_ITS_COURSE_STOP_CAUSES


def hold_to_goal_checks(kind_name: str, goal_checks: Sequence[str], output: CandidateOutput) -> list[GoalStateOutcome]:
    """The mechanical facts a completed cell stores, held to grading every goal check its template declares.

    The engine knows the set — ``template.goal_state_checks`` — and a kind grades it
    (:func:`grade_goal_checks`); nothing else notices a kind that grades a subset or none. Unnoticed,
    its cells carry no outcome for the checks it skipped, and every per-check rate is computed over
    the cells that happened to grade them while reading as though it covered the run.

    - **An excluded cell** (any ``infra_errors``) is in no rate
      (:func:`~threetears.evals.kernel.result_condition.counted_goal_verdicts`), so what it graded is stored as
      reported.
    - **A failed candidate** (any ``candidate_errors``) may stop before its kind grades anything. A candidate
      failure counts every check as failed — but only the checks a result carries — so each check it did
      not grade is carried here as failed and not evaluated, the rule a candidate-charged deadline already
      follows (:func:`_unevaluated_goal_checks`).
    - **Otherwise** the kind graded the checks it chose to, which is the kind's own code and so every cell
      would do the same: refused, naming what it did not grade.

    A kind's own facts ride beside the checks untouched: only the template's expressions are counted, so
    ``field_accuracy >= 0.92`` neither covers a check nor needs one.

    :param kind_name: The kind, for the refusal's message.
    :param goal_checks: The template's goal checks, in order.
    :param output: What the kind returned.
    :return: The facts to store: ``output.mechanical_facts``, plus an unevaluated, failed outcome per check a
        failed candidate's kind did not grade.
    :raises ValueError: A cell with neither error graded fewer of the template's goal checks than it declares.
    """
    facts = list(output.mechanical_facts)
    if output.infra_errors:
        return facts
    ungraded = Counter(goal_checks) - Counter(fact.expression for fact in facts)
    if not ungraded:
        return facts
    if output.candidate_errors:
        detail = "not evaluated: the candidate failed before its kind graded this check, which fails the candidate"
        # In the template's order: one per ungraded occurrence, so a check written twice is carried twice.
        for expression in goal_checks:
            if ungraded[expression] > 0:
                ungraded[expression] -= 1
                facts.append(GoalStateOutcome(expression=expression, passed=False, detail=detail))
        return facts
    raise ValueError(
        f"candidate kind {kind_name!r} completed a cell without grading the template's goal check(s) "
        f"{', '.join(map(repr, ungraded.elements()))}; a kind grades every one of template.goal_state_checks "
        "through grade_goal_checks (construct it with the template's checks), or every per-check rate is "
        "computed over cells that never graded the check"
    )


def refuse_inner_agent_usage(usage: Sequence[RoleUsage]) -> None:
    """Refuse a kind's telemetry that reports its background work's spend a second time.

    Background work reports its spend on its :class:`~threetears.evals.schema.models.AsyncDelivery`,
    which the engine folds (:func:`_candidate_side_usage`); a kind reporting ``inner_agent`` rows of
    its own would be counted beside it. Its own function so the runner can refuse before its judge
    phase pays for anything, while the fold itself happens once, when the cell is assembled.

    :param usage: The rows the kind reported on its telemetry.
    :raises ValueError: The kind reported ``inner_agent`` rows on its telemetry.
    """
    if any(row.role == "inner_agent" for row in usage):
        raise ValueError(
            "a candidate kind reported inner_agent usage on its telemetry; background work reports its spend on "
            "its AsyncDelivery entry (cost_usd, tokens, llm_calls, external_spend), which the runner folds — "
            "reporting it on the telemetry too would count it twice"
        )


def refuse_engine_derived_host_measures(host_measures: Mapping[str, bool | float | str]) -> None:
    """Refuse a kind's ``host_measures`` that land a measure the engine derives.

    ``accuracy`` is derived from each observation's ``match``
    (:data:`~threetears.evals.kernel.metrics.ACCURACY_MEASURE`); a kind landing it too would put a
    second producer of one reading beside the engine's, and which one a surface reported would depend
    on the walk's precedence rather than on what was measured. Called by the runner before its judge
    phase pays for anything, and by the assembly every completed cell takes, a witnessed one included.

    **Every other engine-owned name is refused too**
    (:func:`~threetears.evals.kernel.metrics.undeclarable_host_measures`): a core measure (``cost_usd``,
    ``score`` …) or a name in a namespace the engine mints (``goal_state:…``, ``classifier:…``). A host
    cannot declare one, so a kind landing it reports a value no host described, and the analysis walk would pool it into
    the engine's own observations of that name with ``n`` inflated. Refused rather than dropped: a kind's measures are
    its own code, so every cell would carry the same key, and a run whose numbers silently lost a measure the kind
    meant to report is worse than one that stops before paying for a judge. The classifier track's own keys
    (``match``, ``confusion_cell``) are the one legitimate core-named write. A result stored before its name
    became engine-owned is held to the same rule where it is read: the walk drops the key and names it as
    unreported.

    :param host_measures: What the kind measured, by name.
    :raises ValueError: ``host_measures`` names ``accuracy`` or any other engine-owned measure.
    """
    if ACCURACY_MEASURE in host_measures:
        raise ValueError(
            f"a candidate kind landed {ACCURACY_MEASURE!r} on host_measures, which the engine derives from each "
            f"observation's {MATCH_MEASURE!r}; land the bool {MATCH_MEASURE!r} and the engine reports "
            f"{ACCURACY_MEASURE!r} from it"
        )
    if taken := undeclarable_host_measures(host_measures):
        raise ValueError(
            f"a candidate kind landed {', '.join(repr(name) for name in taken)} on host_measures, which only the "
            "engine measures — a host cannot declare a measure so named, and its values would pool into the "
            "engine's own observations of it; declare the host's measure under a name of its own"
        )


def refuse_misfit_host_measures(host_measures: Mapping[str, bool | float | str], measures: MeasureRegistry) -> None:
    """Refuse a kind's ``host_measures`` whose value contradicts the data type its measure declares.

    Each name resolves as the analysis resolves it (:func:`~threetears.evals.kernel.metrics.describe_measure`), so the
    descriptor held here is the one the bundle would read the value under, and the type rule is the bundle's own
    (:func:`~threetears.evals.kernel.metrics.measure_value_misfit`). Nothing is coerced: a ``1.0`` under a boolean
    measure is refused, never read as ``True``. Refused rather than dropped, for
    :func:`refuse_engine_derived_host_measures`'s reason: a kind's measures are its own code, so every cell would carry
    the misfit, and a stored misfit is dropped from every statistic of its measure. Called by the runner before its
    judge phase pays for anything, by a witnessed cell's recording before its judge does, and again by
    :func:`assemble_completed_cell`, which every completed cell passes through. A name no registry
    describes (neither a data type nor a family) declares nothing and passes; the analysis names a number under one as
    an undescribed measurement and leaves text alone, as an identifier. A described measure declaring no data type is
    read as numeric, so text or a ``bool`` under one is refused: no bundle reports such a measure, but the run's
    summary states it as a mean and range of numbers, which a ``bool`` or text would misstate.

    :param host_measures: What the kind measured, by name.
    :param measures: The host's measure registry.
    :raises ValueError: A value's type contradicts its measure's declared data type, or it lands a measure derived from
        a claim criterion, which only the claims phase reads; the message names each such measure and why.
    """
    misfits = [
        f"{name!r} ({misfit})"
        for name, value in sorted(host_measures.items())
        if name.strip()
        and _described(descriptor := describe_measure(name, measures))
        and (
            misfit := (
                f"derived from claim criterion {descriptor.derived_from!r}: the engine reads it from the criterion's "
                "grade, through the host's claim reader, and stores it with the criterion's tally"
                if descriptor.derived_from is not None
                else measure_value_misfit(descriptor, value)
            )
        )
        is not None
    ]
    if misfits:
        raise ValueError(
            f"a candidate kind landed {', '.join(misfits)} on host_measures; a measure's value is typed by its "
            "declared data type and is never coerced: a bool for a boolean measure, a number for a numeric one, a "
            "string for a categorical or text one"
        )


def _described(descriptor: MetricDescriptor) -> bool:
    """Whether a descriptor describes anything: a data type or a family, which an unclassified name has neither of."""
    return descriptor.data_type is not None or descriptor.family is not None


def _unjudged_record() -> _JudgeRecord:
    """The record of a cell nothing judged: every score absent, nothing failed.

    A function rather than a constant so no two cells share its lists.

    :return: The record.
    """
    return _JudgeRecord(
        transcript_score=None,
        outcome_score=None,
        rubric_scores=[],
        judge_reasoning="",
        judge_config_ids={},
        judge_error=None,
        judge_cannot_tell={},
        judge_cannot_tell_boundary=[],
        usage=[],
        judge_cut_short={},
    )


def assemble_completed_cell(
    *,
    scope_id: str,
    eval_run_id: str,
    test_case_id: str,
    model: str,
    candidate_kind: str,
    k_iteration: int,
    subject_id: str,
    variant: DerivedVariantIdentity,
    judge_model: str | None,
    output: CandidateOutput,
    measures: MeasureRegistry,
    goal_checks: Sequence[str],
    judged_artifact: JudgedArtifact,
    rate_table: ExternalRateTable | None,
    result_id: str,
    scored_at: str,
    judged: _JudgeRecord | None,
    judge_ms: float | None,
    spans: CellTrace | None,
    concurrent_eval_jobs: int | None,
    metered_cell: MeteredCallTally | None,
    world_events: list[WorldEvent] | None,
    end_state: dict[str, Any] | None,
) -> CellOutcome:
    """Build one completed cell's :class:`EvalResult` and :class:`EvalTrace` from what its candidate produced.

    **The one assembly path a completed cell takes**, whoever ran it: :func:`run_one_result` calls it
    once its judge phase is over, and :func:`~threetears.evals.run.witnessed.record_witnessed_cell` calls it for a cell
    a host observed rather than ran. Everything derived from the output — the candidate side's usage rows with its
    background work folded in, the error taxonomy, the blended cost, the covariates, the latency record,
    the trace document's id — is derived here and nowhere else, so a host-recorded cell and a run's cell
    over the same output are the same record. Pure: it persists nothing, and mints nothing — the ids and
    the timestamp are the caller's.

    :param scope_id: The run's partition.
    :param eval_run_id: The run.
    :param test_case_id: The case.
    :param model: The candidate model.
    :param candidate_kind: The kind that produced the output.
    :param k_iteration: The repeat.
    :param subject_id: The run's subject key.
    :param variant: The run's resolved contestant identity.
    :param judge_model: The judge the run records, or ``None``.
    :param output: What the candidate produced.
    :param measures: The host's measure registry, which types each of the output's ``host_measures``.
    :param goal_checks: The template's goal checks the cell is held to (:func:`hold_to_goal_checks`), so the
        stored result carries a failed, not-evaluated outcome for each one a failed candidate's kind
        never graded; empty for a cell no template set.
    :param judged_artifact: What the kind declares a judge reads, kept on the trace beside the evidence.
    :param rate_table: The run's rate table, which prices external calls.
    :param result_id: The result's id; the trace's id is derived from it.
    :param scored_at: When the result was recorded.
    :param judged: What the judge phase left, or ``None`` for a cell nothing judged.
    :param judge_ms: The judge phase's wall clock, or ``None`` when it did not run.
    :param spans: The trace sink's record of the candidate's own work, or ``None`` when nothing was collected.
    :param concurrent_eval_jobs: The busiest count of concurrent eval jobs the caller sampled; the kind's
        own is folded in here.
    :param metered_cell: The cell's slice of the run's metered-call ledger, or ``None`` when nothing counted.
    :param world_events: What moved the cell's world, or ``None`` when no world was opened.
    :param end_state: The world the cell left, or ``None`` when it was never read.
    :return: The cell.
    :raises ValueError: The output lands a measure the engine derives or a value its measure's declared data type
        does not fit, or a clean cell left one of ``goal_checks`` ungraded.
    """
    if judged is None:
        judged = _unjudged_record()
    refuse_engine_derived_host_measures(output.host_measures)
    refuse_misfit_host_measures(output.host_measures, measures)
    # Held HERE, the one point every completed cell passes through, so what is STORED counts a failed
    # candidate against every check its template declares: a per-check rate counts a candidate failure
    # only over the checks a result carries, so a cell that failed before its kind graded anything would
    # otherwise drop out of every rate and inflate it.
    goal_outcomes = hold_to_goal_checks(candidate_kind, goal_checks, output)
    telemetry = output.telemetry
    trace = output.output
    async_deliveries = output.async_deliveries
    # The candidate side's rows: the kind's own, and what its background work spent.
    candidate_usage = _candidate_side_usage(telemetry.usage, async_deliveries, rate_table=rate_table)
    concurrent_eval_jobs = _busier_conditions_sample(concurrent_eval_jobs, telemetry.concurrent_eval_jobs)
    # The ledger the kind's report amounts to — the same one the runner's sink built on ``adopt``, and
    # the same convention: "candidate details first, then infra" is the order an operator reads
    # ``runner_error`` in, and it is one convention in one place.
    errors = _ErrorLedger.of(output)

    # Span-derived latency buckets, read off the trace sink's record by this module, from the
    # record's named fields, rather than splatting whatever mapping a sink chose to return:
    # LatencyMetrics ignores unknown keys with no log, so one host misspelling a bucket would store
    # a measured cell as unmeasured.
    otel_spans: list[dict[str, Any]] = spans.spans if spans is not None else []
    spans_ms: dict[str, float | None] = (
        {"total_ms": spans.total_ms, "llm_ms": spans.llm_ms, "tool_ms": spans.tool_ms} if spans is not None else {}
    )
    # Built here rather than from the harvest alone because not every source is a span: the
    # drain wait falls between spans and the judge phase runs after them, so a cell whose
    # spans never arrived can still have measured both. Any one measured COMPONENT is
    # enough — discarding a real measurement for want of a span would defeat the point of
    # timing the windows nothing else covers.
    #
    # The test is on the values, not on whether a span was harvested, and the difference
    # is a fact rather than a style: a harvest can return spans that land in no bucket at
    # all (a background tool's enqueue, its background task's own root), and summarizing those yields the three keys with
    # every value None. Building on that would persist a carrier whose every field is
    # unmeasured — a record asserting a measurement happened, on which the documented
    # reading of `latency is None` ("this cell timed nothing whatever") would be a
    # one-way claim rather than the contract callers are told to check.
    latency: LatencyMetrics | None = None
    measured = {name: value for name, value in spans_ms.items() if value is not None}
    if measured or telemetry.async_wait_ms is not None or judge_ms is not None:
        latency = LatencyMetrics(**spans_ms, async_wait_ms=telemetry.async_wait_ms, judge_ms=judge_ms)

    # ``usage`` is a list on EVERY exit of a running cell — never None, which means no observation
    # was made at all. It holds a row per (role, model, provider, unit) actually observed. An external
    # row reports call volume, plus the provider's own units and dollars when the run resolved a rate
    # for them; `cost_usd` below stays the authoritative blended spend either way.
    #
    # The candidate's own rows came back on its telemetry, already folded across its roles
    # and its metered third-party calls — that arithmetic belongs where the ledgers are.
    # What is added here is the one role the candidate did not incur: scoring it.
    usage: list[RoleUsage] = [*candidate_usage, *judged.usage]
    # The total is derived from the rows, never reported beside them: one statement of the spend,
    # and an unpriced call in it makes the total unknown rather than quietly smaller.
    cost_roles = blended_cost_roles(rate_table)
    _warn_on_unreported_async_spend(async_deliveries, eval_run_id=eval_run_id)
    result = EvalResult(
        id=result_id,
        scope_id=scope_id,
        eval_run_id=eval_run_id,
        test_case_id=test_case_id,
        model=model,
        # Stamped from the dispatch's single read rather than from the template: a template is
        # store-mastered, so a reader following this cell back to one would get whatever the
        # kind field says TODAY.
        candidate_kind=candidate_kind,
        # The host's own mechanical grade, carried verbatim and interpreted nowhere here: the
        # measure registry is what knows a name's population, range and merit axis, and the
        # analysis bundle reads these through it. ``{}`` from a kind that graded nothing is
        # "measured none", which the bundle treats as the empty set and not as a gap.
        host_measures=output.host_measures,
        k_iteration=k_iteration,
        candidate_instance_id=output.candidate_instance_id,
        subject_id=subject_id,
        goal_state_outcomes=goal_outcomes,
        rubric_scores=judged.rubric_scores,
        transcript_score=judged.transcript_score,
        outcome_score=judged.outcome_score,
        judge_config_ids=judged.judge_config_ids,
        judge_reasoning=judged.judge_reasoning,
        judge_model=judge_model,
        cost_usd=cell_cost(usage, async_deliveries=async_deliveries, rate_table=rate_table),
        cost_roles=list(cost_roles),
        usage=usage,
        # The cell-level half of the ceiling's disclosure. Zero and None say different
        # things — "the ceiling was in force and never bound here" versus "nothing
        # counted" — so the None is carried through rather than coerced.
        metered_calls_refused=_cell_metered_refusals(metered_cell, telemetry.metered_calls_refused),
        latency=latency,
        covariates=derive_covariates(
            usage=usage,
            concurrent_eval_jobs=concurrent_eval_jobs,
            dropped_tool_calls=count_dropped_tool_calls(trace),
            refused_tool_attaches=count_refused_tool_attaches(trace),
            truncated_rounds=count_truncated_rounds(trace),
            turns_ended_by_budget=telemetry.turns_ended_by_budget,
        ),
        phase_timings=telemetry.phase_timings,
        async_deliveries=async_deliveries,
        # The kind's own report, stored verbatim: nothing below the dispatch reads inside it.
        kind_payload=output.kind_payload,
        world_events=world_events,
        runner_error=errors.combined,
        candidate_error=errors.candidate_error,
        candidate_code_raised=True if errors.code_raised and errors.candidate_error is not None else None,
        infra_error=errors.infra_error,
        judge_error=judged.judge_error,
        judge_cannot_tell=judged.judge_cannot_tell,
        judge_cannot_tell_boundary=judged.judge_cannot_tell_boundary,
        judge_cut_short=judged.judge_cut_short,
        judging_set_aside=judged.set_aside,
        claim_tallies=dict(judged.claims.tallies) if judged.claims is not None else {},
        claim_failures=dict(judged.claims.failures) if judged.claims is not None else {},
        claim_failure_steps=dict(judged.claims.failure_steps) if judged.claims is not None else {},
        claim_fingerprints=dict(judged.claims.fingerprints) if judged.claims is not None else {},
        claim_cut=judged.claims.cut if judged.claims is not None else None,
        unit_scores=dict(judged.unit_scores),
        variant_key=variant.variant_key,
        identity_version=variant.identity_version,
        # Reached the end of the cell. Stated on the success path too, and not only on the
        # exits that lost something, because the point of the field is that "nothing was
        # cancelled" is an answer rather than the absence of one. It says nothing about whether
        # the cell ERRORED: a candidate whose LLM
        # failed still completed, and the error taxonomy above is what carries that.
        termination="completed",
        # Why the conversation inside it stopped, as the kind reported it — a separate fact
        # from termination, and None from a kind that does not converse.
        stop_cause=output.stop_cause,
        # Counted, never inferred: what tells a model failure after delivered turns from a refusal.
        turns_delivered=count_delivered_turns(trace, reported=telemetry.turns_delivered),
        scored_at=scored_at,
    )
    judge_evidence = output.judge_evidence
    return CellOutcome(
        result,
        EvalTrace(
            id=eval_trace_doc_id(result.id),
            scope_id=scope_id,
            result_id=result.id,
            eval_run_id=eval_run_id,
            trace=trace,
            otel_trace=otel_spans,
            # What the judge reads, kept with the declaration that picked its axes, so a re-judge
            # sends the same evidence rather than re-rendering it through a kind that may have
            # changed since. ``None`` for both on an unjudged kind's cell and on an empty output.
            judge_evidence=judge_evidence,
            judged_artifact=judged_artifact if judge_evidence is not None else None,
            # What the candidate did, as the kind recorded it — the input a re-check re-grades from.
            call_ledger=output.call_ledger,
            # What the world held when the cell ended — the other input a re-check re-grades from.
            end_state=end_state,
            # What the claim criteria read, and each one's grade: what a re-grade and every claim reading rest on.
            # The unit dimensions read the same evidence, so a cell judged on units keeps it though no criterion graded.
            claim_evidence=judged.claims.evidence if judged.claims is not None else judged.unit_evidence,
            claim_grades=dict(judged.claims.grades) if judged.claims is not None else {},
            claim_losses=dict(judged.claims.losses) if judged.claims is not None else {},
        ),
    )


def _empty_trace(*, result_id: str, scope_id: str, eval_run_id: str) -> EvalTrace:
    """The trace document for a cell that recorded no turns and harvested no spans.

    Built rather than returning ``None`` so every exit of ``run_one_result`` answers the
    same shape; :meth:`EvalStorage.save_eval_result` is the one place that decides an
    empty payload is not worth a row.
    """
    return EvalTrace(
        id=eval_trace_doc_id(result_id),
        scope_id=scope_id,
        result_id=result_id,
        eval_run_id=eval_run_id,
    )


def _cut_short_cell(
    *,
    sink: _CellSink,
    scope_id: str,
    eval_run_id: str,
    test_case_id: str,
    model: str,
    k_iteration: int,
    subject_id: str,
    variant: DerivedVariantIdentity,
    concurrent_eval_jobs: int | None,
    termination: CellTermination,
    judge_model: str | None,
    rate_table: ExternalRateTable | None,
    unfinished_judging: str | None,
    ungraded_goal_checks: Sequence[GoalStateOutcome] = (),
    metered_calls_refused: int | None = None,
    judging_set_aside: bool = False,
    unfinished_claims: KnownClaimLoss | None = None,
) -> CellOutcome:
    """The two documents of a cell cut off before :func:`run_one_result` returned them.

    Its deadline, its run's cancel and an apparatus fault all end a cell this way, and all three
    build its record from the one thing that survives the cut: the cell's sink. The candidate side
    and its spend are :func:`_degraded_capture_fields`'s; the errors are whatever the caller put on
    ``sink.errors``, its own charge included; and a judge phase the cut struck keeps everything it
    had — the evidence on the trace, so a re-judge can send it again, the scores that came back,
    and each dim that did not finish named on ``judge_error`` with ``unfinished_judging`` as its
    cause. That is the state a re-judge repairs: the candidate's finished, paid-for work is not
    thrown away for want of a judge's reply.

    :param sink: The cell's sink, its ``errors`` already holding the cut's own charge where it has one.
    :param scope_id: The run's scope.
    :param eval_run_id: The run.
    :param test_case_id: The cell's case.
    :param model: The cell's candidate model.
    :param k_iteration: Which repetition.
    :param subject_id: The run's subject key.
    :param variant: The cell's resolved contestant identity.
    :param concurrent_eval_jobs: The cell's measurement-conditions sample.
    :param termination: How the cell ended.
    :param judge_model: The judge the run pins, or ``None``.
    :param rate_table: The run's rate card, or ``None``.
    :param unfinished_judging: Why a judge dim that did not return did not finish — the cut's own
        message — or ``None`` for a cut that cannot strike the judge phase.
    :param ungraded_goal_checks: See :func:`_degraded_capture_fields`.
    :param judging_set_aside: Whether the cut struck while the judge phase waited for the cost cap's room, so the
        cap, not the judge, left the dims unasked (``EvalResult.judging_set_aside``).
    :param metered_calls_refused: The cell's refused metered calls, where the caller still holds the
        dispatch's baseline; ``None`` where it does not.
    :param unfinished_claims: The loss of each claim criterion the cut left unfinished; ``None`` reads it off the
        cut: ``cost_cap`` while the judging waited for the cap's room, else ``deadline``.
    :return: The result and its trace.
    """
    # A cut striking inside the claims phase struck after the dims had all returned: the wait it struck in, if any,
    # was a criterion's, and the dims were not set aside.
    claims = (
        sink.claiming.record(unfinished=unfinished_claims or ("cost_cap" if judging_set_aside else "deadline"))
        if sink.claiming is not None
        else None
    )
    judged = (
        _judge_record(
            sink.judging,
            sink.judged,
            unfinished=unfinished_judging,
            set_aside=judging_set_aside and (sink.claiming is None or not sink.claiming.begun),
        )
        if sink.judging is not None
        else None
    )
    errors = sink.errors
    side = sink.side()
    judge_fields: dict[str, Any] = (
        {
            "transcript_score": judged.transcript_score,
            "outcome_score": judged.outcome_score,
            "rubric_scores": judged.rubric_scores,
            "judge_reasoning": judged.judge_reasoning,
            "judge_config_ids": judged.judge_config_ids,
            "judge_error": judged.judge_error,
            "judge_cannot_tell": judged.judge_cannot_tell,
            "judge_cut_short": judged.judge_cut_short,
            "judging_set_aside": judged.set_aside,
            "unit_scores": dict(judged.unit_scores),
        }
        if judged is not None
        else {}
    )
    claim_fields: dict[str, Any] = (
        {
            "claim_tallies": dict(claims.tallies),
            "claim_failures": dict(claims.failures),
            "claim_failure_steps": dict(claims.failure_steps),
            "claim_fingerprints": dict(claims.fingerprints),
            "claim_cut": claims.cut,
        }
        if claims is not None
        else {}
    )
    result = EvalResult(
        id=cell_result_id(eval_run_id, test_case_id, model, k_iteration),
        scope_id=scope_id,
        eval_run_id=eval_run_id,
        test_case_id=test_case_id,
        model=model,
        k_iteration=k_iteration,
        subject_id=subject_id,
        candidate_kind=sink.kind_name,
        runner_error=errors.combined,
        candidate_error=errors.candidate_error,
        candidate_code_raised=True if errors.code_raised and errors.candidate_error is not None else None,
        infra_error=errors.infra_error,
        metered_calls_refused=metered_calls_refused,
        **judge_fields,
        **claim_fields,
        **_degraded_capture_fields(
            sink=sink,
            variant=variant,
            concurrent_eval_jobs=concurrent_eval_jobs,
            termination=termination,
            judge_model=judge_model,
            rate_table=rate_table,
            ungraded_goal_checks=ungraded_goal_checks,
        ),
    )
    # The output the cell delivered before it was cut, for whoever reads why; empty when it was
    # cut before any, which storage declines to write. The judge's evidence rides with it once the
    # judge phase began.
    trace = EvalTrace(
        id=eval_trace_doc_id(result.id),
        scope_id=scope_id,
        result_id=result.id,
        eval_run_id=eval_run_id,
        trace=list(side.output) if side is not None else [],
        judge_evidence=sink.judging.evidence if sink.judging is not None else None,
        judged_artifact=sink.judging.judged_artifact if sink.judging is not None else None,
        # Read only once ``invoke`` returned, so a cell cut off before that stores none; one cut off
        # while judged keeps what was read.
        end_state=sink.end_state,
        # The claim criteria already graded keep their grades, beside the evidence every criterion read.
        claim_evidence=(
            claims.evidence if claims is not None else judged.unit_evidence if judged is not None else None
        ),
        claim_grades=dict(claims.grades) if claims is not None else {},
        claim_losses=dict(claims.losses) if claims is not None else {},
    )
    return CellOutcome(result, trace)


def metered_cell_tally(
    ledger: MeteredCallLedger | None,
    baseline: MeteredCallTally | None = None,
) -> MeteredCallTally | None:
    """One cell's slice of the run's metered-call tally, or ``None`` when nothing counted.

    Inside a cell the runner is running, the slice is the cell's own meter
    (:meth:`~threetears.evals.run.metering.MeteredCallLedger.cell`), which credits each call to the
    cell that made it as the ledger decides it — exact whether the run's cells execute serially or
    side by side, and still one ledger, so a per-run ceiling cannot become a per-cell one N times larger.
    Outside one, the difference between ``baseline`` and the ledger's tally now is the slice, which
    holds only while nothing else of the run calls between the two.

    ``None`` when the run carries no ledger (every caller that built its own
    ``RunnerOptions``, and every non-eval path), which the caller must not read as
    zero: it means nobody counted, where zero would mean the ceiling was in force and
    this cell never touched it.

    The runner reads it for the cell's refusal count, and a kind that settles its own usage
    rows reads it for :func:`fold_metered_cell`; both ask here so the two cannot disagree
    about what one cell metered.

    :param ledger: The run's ledger, or ``None``.
    :param baseline: The tally taken at the top of this cell, read only outside a metered cell; ``None``
        there means nothing counted.
    :return: The cell's slice, or ``None``.
    """
    if ledger is None:
        return None
    if (meter := ledger.open_cell()) is not None:
        return meter.tally()
    if baseline is None:
        return None
    return ledger.tally().delta_from(baseline)


def fold_metered_cell(external_usage: RoleUsageLedger, cell: MeteredCallTally | None) -> None:
    """Fold one cell's action-seam tally into the external role's rows.

    The tally's per-provider spends go in one at a time rather than summed: two providers'
    weighted units are not one quantity, so the row keying is what keeps them apart.

    **A tool that named no provider still made its calls**, and they land in a row of their
    own rather than disappearing. The tally counts every metered call in ``calls`` but only
    an attributed one produces a spend entry, so folding the spends alone would drop those
    calls out of ``usage`` silently — a cell that made ten unattributable metered calls
    would read as having made none. A tool should declare its provider; this is what keeps the
    volume honest when one does not, and it is a function rather than an inline block so a
    test can drive the real fold instead of asserting a copy of it.

    The runner's fold rather than the metering module's: metering counts calls and knows
    nothing about role rows, and folding a tally into one is the eval accumulation layer's
    work. Engine API: a kind that builds its own usage rows calls it with its external ledger
    when it settles.

    :param external_usage: The cell's external-role ledger.
    :param cell: This cell's slice of the run tally, or ``None`` when nothing counted.
    """
    if cell is None or not cell.calls:
        return
    for spend in cell.spends:
        external_usage.add_external_unpriced(spend)
    attributed = sum(spend.calls for spend in cell.spends)
    if attributed < cell.calls:
        external_usage.add_external_unpriced(ExternalSpend(provider=None, calls=cell.calls - attributed))


def _cell_metered_refusals(cell: MeteredCallTally | None, reported: int | None) -> int | None:
    """This cell's refused metered calls: the runner's own count, plus anything a kind added.

    The runner's slice is the authority, because the ledger being refused against is the
    RUN's and the dispatch site is the only place that holds it. A kind reports here only
    what that ledger could not see — a provider it meters itself — so the two are added
    rather than one winning: dropping either would publish a refusal count lower than what
    happened.

    ``None`` from both means nobody counted, which is not zero. Zero means the ceiling was
    in force and never bound this cell, and ``EvalResult.metered_calls_refused`` says the
    two are never collapsed — so a present count on either side makes the answer a number,
    and only a total absence stays absent.

    :param cell: This cell's slice of the run's ledger, or ``None`` when the run carries none.
    :param reported: What the kind counted itself, or ``None`` when it counted nothing.
    :return: The cell's refusals, or ``None`` when neither side counted.
    """
    if cell is None and reported is None:
        return None
    return (cell.refused if cell is not None else 0) + (reported or 0)


def _degraded_capture_fields(
    *,
    sink: _CellSink,
    variant: DerivedVariantIdentity,
    concurrent_eval_jobs: int | None,
    termination: CellTermination,
    judge_model: str | None,
    rate_table: ExternalRateTable | None,
    ungraded_goal_checks: Sequence[GoalStateOutcome] = (),
) -> dict[str, Any]:
    """Capture fields for a cell that did not reach the end of :func:`run_one_result`.

    A subject-factory failure, an apparatus fault seeding the world, an unmet
    precondition, an apparatus fault out of the kind, a cell timeout and a cancel all build their
    result here, and all must say what they captured the same way — because every tri-state here
    reads its empty arm and its absent arm differently:

    - ``usage`` is always a list: the rows the cell's candidate side reported plus the judge
      calls that returned, which is ``[]`` when capture ran and attributed no roles. ``None``
      means no per-role observation exists at all, so handing it to a cell that DID run would
      report the apparatus as never having looked.
    - ``covariates`` is a real (if sparse) mapping for the same reason, and it is worth
      having: a cell that failed or timed out under concurrent load is exactly the
      observation an operator wants to stratify.
    - ``phase_timings`` is what the candidate side reported — ``{}`` when it reported none, as
      distinct from nobody looking.
    - the variant is stamped even here: the cell still observed a specific contestant, and
      dropping the key would bias any grouping toward the cells that succeeded.
    - ``judge_model`` is stamped for the same reason: a blank on this field means the run
      pinned no judge, and every surface reads it that way. This is what the cell WOULD have
      been judged by; that no judging happened is carried by the scores being absent, not by
      pretending nobody pinned a judge.

    Collected in one place so the contract has a single definition rather than one copy per
    degraded exit — a new capture field added to only some of them is the silent failure.

    **Every exit reads the cell's sink, so the dollars and the rows are derived, not chosen**.
    The candidate side is :meth:`_CellSink.side`: what ``invoke`` returned, else the
    reading the kind registered, else nothing. The pre-turn exits have nothing, so their total
    is a real zero over the run's roles. A cell timeout holds what its kind had reported when
    the deadline struck — for the conversational kind the turns and deliveries recorded and the
    simulator's replies, for the reporter the generator calls that returned — plus the judge
    calls that returned, because :func:`execute_run` owns the sink and reads it after the
    cancel, rather than taking the record from a frame the cancel destroyed. Any kind
    alike: the sink is on the seam. ``cost_roles`` therefore names the run's roles on every
    exit, timeout included: they are the roles the total sums. What a timed-out total cannot
    hold is the call that was in flight when the deadline struck, whose spend no response ever
    reported — for a single-call kind that is the whole of it; ``termination`` is what tells a
    reader the total stops there.

    **Once the kind's ``invoke`` has returned, its whole output is the candidate side's record**
    (:attr:`_CellSink.returned`): a deadline in judging keeps the goal-state facts, host
    measures, stop cause, instance id, kind payload, phase timings, async deliveries and conditions sample
    the completed record would have stored, read from the same object. A reading taken
    mid-``invoke`` is read the same way, except for the goal state: graded only at the end of
    ``invoke``, so before that the record carries ``ungraded_goal_checks``. ``latency`` is not
    rebuilt — the span record and the judge's clock lived in the cancelled frame.

    **``metered_calls_refused`` is deliberately NOT here.** Its baseline is the dispatch
    site's, taken around ``prepare`` and ``invoke``, and none of these exits reaches the
    line that reads it: a factory or seed failure in the kind's preparation precedes any turn, so
    there was no call for a ceiling to refuse, and a timed-out cell's count is the gap this
    leaves. **A kind's own ``prepare`` refusing** (:exc:`CandidatePreparationFailed`) is
    the one where "precedes any turn" is one kind's shape standing in for every kind's: a
    kind that meters inside ``prepare`` and then refuses records ``None`` while its calls are
    in the run's ledger. No kind in the tree does, so this is stated rather than fixed. The
    run-level record (``EvalRun.metered_calls_refused``) is unaffected either way — the
    ledger belongs to the run, not to the cell.

    ``termination`` is the branch the caller took, recorded because the record cannot
    recover it. It was once a parallel ``spend_measured`` boolean from which the cost arm
    was derived; with every exit summing what its sink holds, no arm is derived from it any more.

    ``rate_table`` is the run's rate card, and it is required rather than defaulted: which
    roles the run's totals sum is a property of the run, so a degraded exit that omitted it
    would quietly file a priced run's dead cell under the unpriced composition.

    :param sink: The cell's sink — holding nothing on a pre-turn exit.
    :param variant: The cell's resolved contestant identity.
    :param concurrent_eval_jobs: The cell's measurement-conditions sample.
    :param termination: How the cell ended.
    :param judge_model: The judge the run pins, or ``None``.
    :param rate_table: The run's rate card, or ``None`` when it priced nothing.
    :param ungraded_goal_checks: What the goal state reads as when the cell ended before its kind's
        ``invoke`` returned — the template's checks, failed and unevaluated, for a deadline
        charged to the candidate (:func:`_unevaluated_goal_checks`); nothing on every other exit.
        Ignored once ``invoke`` has returned, since the kind's own checks are then the record.
    :return: The keyword arguments every degraded ``EvalResult`` spreads.
    """
    side = sink.side()
    judged = fold_judge_outcomes(
        sink.judged,
        also_billed=sink.claiming.billed if sink.claiming is not None else (),
        also_searched=sink.claiming.searched if sink.claiming is not None else (),
    )
    if sink.cassettes is not None:
        # The cell ended here, wherever it was — inside ``prepare`` included, which the close after
        # ``invoke`` never reaches. Idempotent, so a cell already closed is unchanged.
        sink.cassettes.close()
    if side is None:
        # The kind reported nothing: a pre-turn exit, or a kind cut off inside the one call it
        # makes. Every tri-state reads its empty arm — see the list above.
        usage: list[RoleUsage] = [*judged.usage]
        async_deliveries: list[AsyncDelivery] | None = []
        phase_timings: dict[str, float] = {}
        trace: list[dict[str, Any]] = []
    else:
        if sink.cassettes is not None:
            sink.cassettes.hold(side.async_deliveries, complete=False)
        usage = [
            *_candidate_side_usage(side.telemetry.usage, side.async_deliveries, rate_table=rate_table),
            *judged.usage,
        ]
        async_deliveries = side.async_deliveries
        phase_timings = dict(side.telemetry.phase_timings)
        trace = side.output
        concurrent_eval_jobs = _busier_conditions_sample(concurrent_eval_jobs, side.telemetry.concurrent_eval_jobs)
    returned = sink.returned
    cost_roles = blended_cost_roles(rate_table)
    return {
        "usage": usage,
        "cost_usd": cell_cost(usage, async_deliveries=async_deliveries, rate_table=rate_table),
        # ``{}`` when the kind reported none: the host's grader never ran.
        "host_measures": dict(side.host_measures) if side is not None else {},
        "goal_state_outcomes": list(returned.mechanical_facts) if returned is not None else list(ungraded_goal_checks),
        "stop_cause": side.stop_cause if side is not None else None,
        # What the kind had delivered when the cell ended, as it counted or stamped it; None when nothing
        # counted — a pre-turn exit, or a kind cut off before it reported anything.
        "turns_delivered": count_delivered_turns(
            trace, reported=side.telemetry.turns_delivered if side is not None else None
        ),
        "candidate_instance_id": side.candidate_instance_id if side is not None else None,
        "kind_payload": side.kind_payload if side is not None else None,
        # What fired before the cell ended, from the session the engine owns — so a cut-off cell
        # keeps it, as it keeps its spend.
        "world_events": sink.world_events,
        "cost_roles": list(cost_roles),
        "covariates": derive_covariates(
            usage=usage,
            concurrent_eval_jobs=concurrent_eval_jobs,
            dropped_tool_calls=count_dropped_tool_calls(trace),
            refused_tool_attaches=count_refused_tool_attaches(trace),
            truncated_rounds=count_truncated_rounds(trace),
            turns_ended_by_budget=side.telemetry.turns_ended_by_budget if side is not None else None,
        ),
        "phase_timings": phase_timings,
        "async_deliveries": async_deliveries,
        "variant_key": variant.variant_key,
        "identity_version": variant.identity_version,
        "judge_model": judge_model,
        "termination": termination,
    }


def _candidate_side_usage(
    usage: Sequence[RoleUsage],
    async_deliveries: Sequence[AsyncDelivery] | None,
    *,
    rate_table: ExternalRateTable | None,
) -> list[RoleUsage]:
    """The candidate side's rows: the kind's own, plus what its background work spent.

    Background work reports its spend on its :class:`~threetears.evals.schema.models.AsyncDelivery`,
    so the runner folds it (:func:`~threetears.evals.kernel.usage_capture.async_delivery_usage`)
    rather than each kind — work still in flight when the cell ended included, and a substituted
    entry, which can report none, contributing nothing. That is the one path such spend takes: a kind
    reporting ``inner_agent`` rows of its own would be counted beside it, so it is refused. The
    dollars are not summed here: the cell's cost is derived from these rows once, by
    :func:`~threetears.evals.kernel.usage_capture.cell_cost`.

    :param usage: The rows the kind reported on its telemetry.
    :param async_deliveries: The kind's background work.
    :param rate_table: The run's rate table, which prices the work's external calls.
    :return: The rows.
    :raises ValueError: The kind reported ``inner_agent`` rows on its telemetry.
    """
    refuse_inner_agent_usage(usage)
    return [*usage, *async_delivery_usage(async_deliveries, rate_table=rate_table)]


def _warn_on_unreported_async_spend(async_deliveries: list[AsyncDelivery] | None, *, eval_run_id: str) -> None:
    """Log when background work that delivered from a model reported nothing it spent.

    A live entry — not substituted — that delivered and names the model its work ran on necessarily
    spent on that model, so one reporting no tokens, no calls and no dollars is a kind that forgot to
    carry its spend, not work that spent nothing; the cell's production-replicating cost is then short
    by it. Work that failed or was still in flight may honestly have spent nothing yet, so it is not
    held to this — a detector that cries wolf trains its reader to ignore it. A log rather
    than a raise: ``None`` is also an honest "the tool could not say", and a cell that produced real
    scores must not be failed over its telemetry.
    """
    if async_deliveries is None:
        return
    # ``model is not None`` already excludes a substituted entry: AsyncDelivery refuses one that names a model.
    silent = [
        entry
        for entry in async_deliveries
        if entry.status == "delivered" and entry.model is not None and not entry.reported_spend
    ]
    if not silent:
        return
    log.warning(
        "Eval run %s: %d live async delivery(ies) ran on a model and report no spend at all — the kind is likely "
        "not carrying its background work's spend on AsyncDelivery, and this cell's cost is short by it",
        eval_run_id,
        len(silent),
    )


def _sample_concurrent_eval_jobs(options: RunnerOptions, previous: int | None = None) -> int | None:
    """Sample how much eval work is executing beside this cell, keeping the busiest observation so far (R4).

    The count is the larger of the eval jobs executing (the probe, this one included) and the run's own
    cell width (:attr:`RunnerOptions.max_concurrent_cells`): a run executing its cells concurrently has
    that many of its own cells contending for the same provider and the same box, which corrupts a
    latency pool exactly as a second job does, so its every cell reads ``execution_mode = "concurrent"``.

    ``None`` when no probe is wired and the run's cells are serial — recorded as no ``execution_mode`` at
    all rather than as "serial", because nothing looked. Sampling repeatedly through the cell and keeping
    the max is what makes the covariate honest across a cell that runs for minutes: a
    second job starting halfway through contaminated this measurement just as surely as
    one that was already running, and boundary samples alone would report it as clean.

    The reading is still a floor, not a guarantee: a job that starts and ends entirely
    between two samples is invisible. Sampling every turn narrows that window to a turn;
    closing it entirely would need the job manager to push, not the cell to poll.

    The probe is caller-supplied, so it is a boundary: a raising one degrades this covariate
    to unmeasured rather than taking the cell down. That matters most at the cell-timeout
    call site, whose entire purpose is preserving a degraded observation — losing the
    result to a telemetry probe would destroy the very evidence the timeout path exists to
    keep. The failure is logged, never swallowed silently, and :func:`execute_run` writes each distinct one on
    its run's ``error_details`` as its loop ends, with how many samples it cost.
    """
    # The run's own width is known, not sampled: a concurrent run is concurrent for every cell it records.
    own = options.max_concurrent_cells if options.max_concurrent_cells > 1 else None
    if options.concurrent_eval_jobs_probe is None:
        return _busiest(previous, own)
    try:
        observed = options.concurrent_eval_jobs_probe()
    except (
        Exception
    ) as unprobed:  # prawduct:ok-broad-except — caller-supplied probe; a telemetry read must not fail a cell
        contain(
            unprobed,
            log=log,
            what="Concurrent-eval-job probe raised; recording execution_mode as unmeasured",
            level="error",
        )
        return _busiest(previous, own)
    return _busiest(_busiest(previous, observed), own)


#: Where an ``error_details`` entry for a raising concurrency probe says its error happened.
_PROBE_FAILED = (
    "concurrency probe (RunnerOptions.concurrent_eval_jobs_probe) raised, so the cells it was sampled for read "
    "execution_mode as unmeasured"
)


def _counting_failures(probe: Callable[[], int], failures: Counter[str]) -> Callable[[], int]:
    """``probe``, each failure counted in ``failures`` by its :func:`fault_entry` before it is re-raised."""

    def counted() -> int:
        try:
            return probe()
        except Exception as raised:
            failures[fault_entry(_PROBE_FAILED, raised)] += 1
            raise

    return counted


def _probe_fault_entries(failures: Counter[str]) -> list[str]:
    """One ``error_details`` entry per distinct probe failure, saying how many samples it cost."""
    return [f"{entry} ({count} sample{'s' if count != 1 else ''})" for entry, count in failures.items()]


async def _record_contained_faults(host: EvalHost, run: EvalRun, faults: list[str]) -> None:
    """Write the errors the loop contained on the run's ``error_details``; a write that fails is logged, never raised.

    Run as the loop ends, however it ends, so it must not replace what ended it: a failed write is logged at ERROR
    with every entry it was carrying, which are the errors themselves.
    """
    try:
        outcome = await run_blocking(
            host.blocking_executor, record_run_faults, host.storage, run.id, run.scope_id, faults
        )
    # prawduct:ok-broad-except — the loop's own ending is what the caller must see; this is logged with every entry
    except Exception as unwritten:
        contain(
            unwritten,
            log=log,
            what=(
                f"eval.run run={run.id} scope={run.scope_id}: the errors its loop contained could not be "
                f"written on the run: {faults}"
            ),
            level="error",
        )
        return
    if outcome in ("missing", "refused"):
        log.error(
            "eval.run run=%s scope=%s: the errors its loop contained could not be written on the run (%s): %s",
            run.id,
            run.scope_id,
            outcome,
            faults,
        )


def _busiest(a: int | None, b: int | None) -> int | None:
    """The larger of two conditions samples, either of which may be absent."""
    if a is None:
        return b
    return a if b is None else max(a, b)


def assert_preconditions(
    template: EvalTemplate, test_case: EvalTestCase, seeded: Mapping[str, Any], *, world: WorldRegistry | None
) -> list[PreconditionOutcome]:
    """Assert at t=0 that the world this template presumes actually holds.

    A precondition is runnable, so the moment the world is seeded is the moment to ask. What comes
    back is empty when every presumption held — which is the common case and the one that must
    cost nothing on the record — and the WHOLE set when any did not, because an exclusion is read
    by asking what was presumed and which part of it the world failed.

    **Evaluated against the same state the goal judge reads**, and against the world at t=0 rather
    than at the end: this is the question of whether the subject was ever placed in the state the
    probe was written for, and asking it after the run would ask whether the subject left it.

    **An expression that cannot be evaluated counts as not holding.** The alternative is to treat
    an unevaluable presumption as satisfied, which scores a cell whose world nobody checked — the
    missing-value semantics this whole contract exists to end. Parse errors cannot reach here
    (``Precondition`` refuses them where the template is written) and a path naming no declared
    dimension cannot either (``resolve_preconditions`` refuses that where the template is used),
    so what is left is a genuine evaluation fault and it belongs on the excluded record. **A
    presumption that is not established — one resting on a value the seeded world does not hold —
    does not hold either**, negated or not: the DSL keeps an unknown unknown through ``not``, so
    ``not state.x == "y"`` over a world holding no ``x`` is not a presumption the world satisfied.

    **The engine calls it for every cell** (:func:`run_one_result`), after ``prepare`` returns and before
    the first turn, against the world its session read back when the seed settled — so no kind has to
    remember to, and a failed presumption is excluded rather than scored as the subject's failure. It
    stays engine API for a kind that wants to refuse earlier, inside its own ``prepare``
    (:exc:`~threetears.evals.kernel.candidate_kind.CandidatePreparationFailed` with
    ``termination="precondition_failed"``): the assertion is pure over the t=0 world, so asking it twice
    gives one answer.

    :param template: The template whose presumptions these are.
    :param test_case: The case, for its variation parameters — an expression may read
        ``variation.tone`` beside the world.
    :param seeded: The seeded world, immediately after seeding and before any turn, keyed by declared
        dimension name — read back through the dimensions' ``read`` handles, or named from the
        seed by :meth:`~threetears.evals.kernel.host.world.WorldRegistry.named`. Read with an
        empty call ledger: at t=0 the candidate has made no call, and no tool has refused one.
    :param world: The host's world registry (``profile.world``), so a path reads the dimension the
        authoring gate resolved it to.
    :return: Every outcome when at least one did not hold; empty when they all did.
    """
    outcomes: list[PreconditionOutcome] = []
    for precondition in template.preconditions:
        try:
            held, detail = evaluate_with_detail(
                precondition.expression,
                end_state=seeded,
                ledger=CallLedger(refused=[]),
                world=world,
                variation=dict(test_case.variation_params),
            )
        # prawduct:ok-broad-except — DSL evaluation boundary; an unevaluable presumption excludes
        except Exception as e:
            contain(e, log=log, what=f"a precondition could not be evaluated: {e}")
            held, detail = False, f"<error: {e}>"
        outcomes.append(
            PreconditionOutcome(
                expression=precondition.expression, presumes=precondition.presumes, held=held, detail=detail
            )
        )
    return outcomes if any(not outcome.held for outcome in outcomes) else []


def _failed_preconditions(
    template: EvalTemplate,
    test_case: EvalTestCase,
    session: WorldSession | None,
    *,
    world: WorldRegistry | None,
) -> tuple[str, list[PreconditionOutcome]] | None:
    """The engine's own t=0 assertion of a template's preconditions: the exclusion it makes, or None when they held.

    Asserted against the world the cell's session read back the moment its seed settled
    (:attr:`~threetears.evals.kernel.world_session.WorldSession.seeded_state`). A cell whose kind never seeded
    through its session has no t=0 world the engine saw, so its presumptions are asserted against an empty one,
    where none is established — excluded rather than scored, since a presumption nobody checked is not one that
    held (:func:`assert_preconditions`).

    :param template: The template whose presumptions to assert.
    :param test_case: The case, for its variation parameters.
    :param session: The cell's world session, or None for a host that declares no world.
    :param world: The host's world registry.
    :return: ``(runner_error, outcomes)`` for an excluded cell, or None when every presumption held.
    """
    opened = session is not None and session.opened
    seeded = session.seeded_state if session is not None and opened else None
    outcomes = assert_preconditions(template, test_case, seeded or {}, world=world)
    if not outcomes:
        return None
    error = f"precondition: {precondition_failure_text(outcomes)}"
    if not opened:
        error += (
            " — the cell's world was never seeded through the engine's world session, so the engine had no world at "
            "t=0 to assert the template's preconditions against"
        )
    return error, outcomes


def precondition_failure_text(outcomes: Sequence[PreconditionOutcome]) -> str:
    """One line naming what was presumed and what the world held instead.

    Engine API beside :func:`assert_preconditions`, for the same reason: the outcome is the
    engine's ``PreconditionOutcome``, and every world-bearing kind that excludes a cell on a
    failed presumption reports it in this one form.

    :param outcomes: The t=0 outcomes, including the ones that held.
    :return: The text for ``runner_error`` / ``infra_error``. Names only the presumptions that FAILED —
        the satisfied ones are on the record for a reader who wants them, and repeating them in a
        one-line summary would bury the ones that matter.
    """
    return "; ".join(
        f"{outcome.presumes!r} did not hold ({outcome.expression} — {outcome.detail})"
        for outcome in outcomes
        if not outcome.held
    )


class GoalCheckUnevaluable(RuntimeError):
    """A goal check raised while being evaluated — a fault of the rig, not a verdict on the candidate.

    The check is a claim about the world, and a check that cannot be evaluated has made no claim.
    Scoring it as failed would put a harness or DSL fault on the candidate's record, so a kind that
    catches it raises :class:`~threetears.evals.kernel.host.ApparatusError` from ``invoke``, which
    the runner records as an apparatus fault that excludes the cell.

    Engine API beside :func:`evaluate_goal_state`, which raises it: a kind catches it to tell a
    rig fault from a verdict, whichever kind evaluates the template's goal checks.
    """

    def __init__(self, expression: str, error: BaseException) -> None:
        """Name the expression that could not be evaluated and why.

        :param expression: The goal check's text.
        :param error: What its evaluation raised.
        """
        super().__init__(f"goal check {expression!r} could not be evaluated: {type(error).__name__}: {error}")
        self.expression = expression


def evaluate_goal_state(
    *,
    template: EvalTemplate,
    test_case: EvalTestCase,
    ledger: CallLedger,
    end_state: Mapping[str, Any],
    fired: Firings | None,
    world: WorldRegistry | None,
) -> list[GoalStateOutcome]:
    """Run every expression in ``template.goal_state_checks`` and capture outcomes.

    **Engine API, for every kind that leaves a world behind.**
    ``goal_state_checks`` is a field of the engine's own template, read by the engine's DSL
    against the engine's world state, so any kind that leaves a world behind grades it here rather
    than re-implementing the evaluation and the rig-fault rule beside itself.

    :param template: The template whose goal checks to run.
    :param test_case: The case, for its variation parameters.
    :param ledger: The calls the candidate made that succeeded.
    :param end_state: The world the cell left behind, keyed by declared dimension name.
    :param fired: What fired (:attr:`WorldSession.fired`), or ``None`` when no world events were recorded.
    :param world: The host's world registry (``profile.world``).
    :return: One outcome per goal check, in the template's order.
    :raises GoalCheckUnevaluable: An expression raised while being evaluated.
    """
    return grade_goal_checks(
        template.goal_state_checks,
        ledger=ledger,
        end_state=end_state,
        fired=fired,
        variation=test_case.variation_params,
        world=world,
    )


def grade_goal_checks(
    expressions: Sequence[str],
    *,
    ledger: CallLedger,
    end_state: Mapping[str, Any],
    fired: Firings | None,
    variation: Mapping[str, Any],
    world: WorldRegistry | None,
) -> list[GoalStateOutcome]:
    """Grade goal checks against a call ledger, an end state and what fired: the one evaluation every caller uses.

    **Callable by every kind.** A kind fills a :class:`~threetears.evals.schema.call_ledger.CallLedger`
    as its candidate acts, reads its end state, and grades here; :func:`evaluate_goal_state` is the
    same call over a template's checks. The check-controls gate
    (:mod:`threetears.evals.run.check_controls`) grades a template's control end states through here,
    so a check proven to discriminate at authoring is proven under the rule a run will grade it by.

    :param expressions: The goal checks, in order.
    :param ledger: The calls the candidate made that succeeded, and those a tool refused — a cell's, or a control's
        stated calls.
    :param end_state: The world to read, keyed by declared dimension name — a cell's end state, or a
        control end state.
    :param fired: What fired, read by ``fired()`` and ``fired_armed()`` — a cell's
        (:attr:`~threetears.evals.kernel.world_session.WorldSession.fired`), a stored result's
        (:meth:`~threetears.evals.schema.world_events.Firings.of` its world events), or a control's.
        Required rather than defaulted: ``None`` says no world events were recorded, and a check
        reading either then raises rather than scoring "nothing fired" for a cell nobody watched.
    :param variation: The case parameters a check may read as ``variation.*``.
    :param world: The host's world registry (``profile.world``), so a path reads the dimension the
        authoring gate resolved it to.
    :return: One outcome per expression, in order. A check whose value rests on something the end state
        does not hold is *not established* — never a pass, negated or not — and is recorded failed
        with a detail starting :data:`~threetears.evals.kernel.dsl.NOT_ESTABLISHED` that names
        the paths that resolved to nothing, so a reader can tell it from a check that evaluated False.
    :raises GoalCheckUnevaluable: An expression raised while being evaluated.
    """
    outcomes: list[GoalStateOutcome] = []
    for expr in expressions:
        try:
            passed, detail = evaluate_with_detail(
                expr, end_state=end_state, ledger=ledger, world=world, variation=dict(variation), fired=fired
            )
        except Exception as e:  # prawduct:ok-broad-except — DSL evaluation boundary; re-raised as a named rig fault
            log.warning("Goal-state expression failed to evaluate: %r → %s", expr, e)
            raise GoalCheckUnevaluable(expr, e) from e
        outcomes.append(GoalStateOutcome(expression=expr, passed=passed, detail=detail))
    return outcomes


def _unevaluated_goal_checks(template: EvalTemplate, *, waiting_on: str) -> list[GoalStateOutcome]:
    """The template's goal-state checks, as a candidate-charged deadline leaves them: unevaluated, failed.

    A deadline that strikes while the candidate's turn or its background work is pending cancels
    the cell before the goal state is graded, and fails the candidate (``_DEADLINE_CHARGE``). A
    candidate failure counts every goal-state check as failed, and
    :func:`~threetears.evals.kernel.result_condition.counted_goal_verdicts` is where every per-check rate
    applies that — but only to the checks a result carries. Carrying them here is what puts this
    cell in those rates; left empty, an arm whose candidate keeps hitting its deadline would show
    per-check pass rates over only the cells it finished, while pass^k counted it as failing.

    ``passed`` is ``False`` because nothing held: no check was evaluated, and ``detail`` says so.

    :param template: The scenario the cell ran, whose checks are the ones a finished cell grades.
    :param waiting_on: What the deadline struck while waiting on, as ``_DEADLINE_CHARGE`` names it.
    :return: One failed, unevaluated outcome per ``template.goal_state_checks`` entry, in order.
    """
    detail = f"not evaluated: the cell's deadline struck while waiting on {waiting_on}, which fails the candidate"
    return [GoalStateOutcome(expression=expr, passed=False, detail=detail) for expr in template.goal_state_checks]


def build_judge_context(
    *,
    template: EvalTemplate,
    test_case: EvalTestCase,
    goal_outcomes: list[GoalStateOutcome],
    judged_artifact: JudgedArtifact,
    judge_evidence: JudgeEvidence,
) -> JudgeContext:
    """The evidence a result's judge reads, built from the cell's own records.

    One construction shared by the cell's judge phase and a later re-judge, so a re-score
    is handed exactly the inputs the phase was: the template's intent, the case's
    variation, the goal-state outcomes, and the kind's declaration and rendered evidence —
    which the re-judge reads back off the cell's stored trace.

    :param template: The run's template, which supplies the intent.
    :param test_case: The case the cell ran.
    :param goal_outcomes: The cell's goal-state outcomes.
    :param judged_artifact: The kind's declaration, which picks the axes.
    :param judge_evidence: What the kind rendered for its judge.
    :return: The context every judge call for the result shares.
    """
    return JudgeContext(
        case_id=test_case.id,
        intent=template.intent,
        variation=dict(test_case.variation_params),
        goal_outcomes=goal_outcomes,
        judged_artifact=judged_artifact,
        judge_evidence=judge_evidence,
    )


def judge_requests(
    *,
    template: EvalTemplate,
    judge_service: JudgeService,
    context: JudgeContext,
    only: frozenset[str] | None = None,
    units: ClaimEvidence | None = None,
) -> list[JudgeRequest]:
    """The judge calls one result's judging consists of, built and not sent, in dimension order.

    The one decision of which calls there are — :func:`judge_dims` sends exactly these, and a caller
    that must price a result's judging before paying for it (a judge repeat) prices exactly these. The
    order is the transcript axis, the outcome axis, then ``template.rubric`` in declaration order; a
    document candidate has no turns and no goal, so the two conversation axes are absent for one.

    :param template: The run's template, whose ``rubric`` names the per-dim calls.
    :param judge_service: The judge that builds each call.
    :param context: The evidence every call reads.
    :param only: Restrict the calls to these keys (a dim's id, or a unit call's :func:`unit_call_key`); ``None``
        builds every call.
    :param units: The cell's claim evidence: with it, each of ``template.unit_rubric`` is asked once per unit after the
        rubric (:meth:`JudgeService.unit_requests`); ``None`` asks no unit.
    :return: Each call as it would be sent.
    """
    conversational = context.judged_artifact is JudgedArtifact.TRANSCRIPT
    requests = [
        *(
            [judge_service.transcript_request(context), judge_service.outcome_request(context)]
            if conversational
            else []
        ),
        *[judge_service.dimension_request(dim, context) for dim in template.rubric],
        *(
            judge_service.unit_requests(
                template.unit_rubric,
                context,
                {unit: unit_judge_evidence(context.judge_evidence, units, unit) for unit in cut_units(units)},
            )
            if units is not None and template.unit_rubric
            else []
        ),
    ]
    return [request for request in requests if only is None or call_key(request) in only]


def call_key(request: JudgeRequest) -> str:
    """The key a judge call's outcome is settled under: its dimension's id, or for a unit call its
    :func:`unit_call_key`.

    :param request: The call.
    :return: The key.
    """
    return request.dim_id if request.unit is None else unit_call_key(request.dim_id, request.unit)


async def judge_dims(
    *,
    template: EvalTemplate,
    judge_service: JudgeService,
    context: JudgeContext,
    concurrency: int = DEFAULT_JUDGE_CONCURRENCY,
    only: frozenset[str] | None = None,
    settled: list[tuple[str, JudgeOutcome]] | None = None,
    sink: CellSink | None = None,
    units: ClaimEvidence | None = None,
) -> list[tuple[str, JudgeOutcome]]:
    """Make the judge calls for one result and return each outcome, in dimension order.

    The one place that decides which calls a result's judging consists of, shared by the
    cell's judge phase (:func:`run_one_result`) and by a later re-judge of the dims whose
    judging failed, so a re-score asks exactly the question the phase asked.

    **The calls run concurrently, bounded by ``concurrency``, and nothing in the result
    depends on which finished first.** Each call is one prompt scoring one dimension and
    no call reads another's output. The judge client builds each request locally, which
    is what makes gathering on the one client the service caches per ``(model,
    temperature)`` sound; the port states the requirement
    (:class:`~threetears.evals.schema.completion.CompletionClient`). ``concurrency=1`` reproduces a
    serial phase exactly.

    The order is DIMENSION order — transcript axis, outcome axis, then ``template.rubric``
    in declaration order — never completion order: ``gather`` returns positionally.

    The transcript and outcome axes are conversation-shaped: a document candidate
    (``context.judged_artifact`` is ``DOCUMENT``) has no turns to read for the first and no goal
    to have reached for the second, so they are not called for one and are absent from the
    return.

    A call that RAISES (a client factory refusing, a prompt builder failing) is caught per
    dimension and returned as an outcome carrying the exception's type as its error, so one
    dimension's crash does not discard the scores its siblings paid for. **Except a host's
    completion breaking the protocol** (:class:`~threetears.evals.schema.completion.CompletionProtocolDefect`):
    that is the host's code, which every call would meet, so it is raised — what its calls were billed counted in
    the cell's spend, every sibling call still in flight cancelled — and fails whatever is judging, a run included.
    **Nor a call the rig could not serve** (:class:`~threetears.evals.kernel.host.apparatus.ApparatusError`: a replayed
    judge's recording holding no call for the prompt): it is no judging outcome, so it is raised the same way and fails
    whatever is judging (a run, a re-judge, a second judge, a quick judged eval), naming the call, rather than letting
    a replay read on fewer judgments.

    :param template: The run's template, whose ``rubric`` names the per-dim calls.
    :param judge_service: The judge; one cached client per ``(model, temperature)``.
    :param context: The finished transcript and its evidence, shared by every call.
    :param concurrency: Calls in flight at once.
    :param only: Restrict the calls to these keys (:func:`call_key`); ``None`` makes every call.
    :param settled: A caller-owned list each call's outcome is appended to as it returns, in
        completion order — so a caller whose deadline cancels this phase still holds the
        calls already paid for, which the return value cannot give it.
    :param sink: The cell's sink when the calls are a cell's, which keeps each one in the cell's spend: what a
        call cost is added (:meth:`~threetears.evals.kernel.candidate_kind.CellSink.add_spend`) when it returns.
        Nothing is refused here: a cell's phase is admitted against the run's cost cap before this is called.
        ``None`` for calls no run's cap bounds (a re-judge, whose calls are priced out of run).
    :param units: The cell's claim evidence, whose units each unit dimension asks once each after the rubric; its
        calls' outcomes are keyed by :func:`unit_call_key`. ``None`` asks no unit.
    :return: ``(key, outcome)`` for every call made, in dimension order: a dim's id, or a unit call's key.
    :raises CompletionProtocolDefect: A judge completion does not meet the protocol; the other calls are cancelled
        first.
    :raises ApparatusError: The rig could not serve a judge call (a replay's miss); the other calls are cancelled
        first.
    """
    gate = asyncio.Semaphore(concurrency)

    async def _judge_one(request: JudgeRequest) -> JudgeOutcome:
        dim_id = call_key(request)
        async with gate:
            try:
                if sink is not None:
                    await refresh_prices(judge_service.client_for(request))
            except Exception as e:  # prawduct:ok-broad-except — judge boundary; pricing builds the dim's client, whose refusal is this dim's alone
                # NOSILENT: this call's outcome is unscored with this error, which the result carries: a dim's in its
                # judge errors, a unit call's on its unit in ``unit_scores``.
                contain(
                    e,
                    log=log,
                    what=f"Judge dim={dim_id} could not be priced for case={context.case_id}",
                    level="error",
                )
                outcome = JudgeOutcome(score=None, error=f"{type(e).__name__}: {e}")
            else:
                try:
                    outcome = await judge_service.score_request(request, case_id=context.case_id)
                except CompletionProtocolDefect as defect:
                    # The host's completion type, not this dim's luck: every call would meet it, so it fails
                    # the run rather than this dim. What its calls were billed is settled into the cell's spend
                    # and handed to the caller's record as this dim's outcome, so the run's spend still sums it.
                    billed = defect_usage(defect)
                    if sink is not None and billed is not None:
                        sink.add_spend("judge", billed.cost_usd)
                    if settled is not None:
                        settled.append(
                            (
                                dim_id,
                                JudgeOutcome(
                                    score=None, config_id=request.judge_config_id, error=str(defect), usage=billed
                                ),
                            )
                        )
                    raise
                except ApparatusError:
                    # The rig could not serve the call (a replay's miss): it fails the run, never this dim alone.
                    raise
                except (
                    Exception
                ) as e:  # prawduct:ok-broad-except — judge boundary; one dim's crash must not discard its siblings
                    # NOSILENT: this call's outcome is unscored with this error, which the result carries: a dim's in its
                    # judge errors, a unit call's on its unit in ``unit_scores``.
                    contain(
                        e,
                        log=log,
                        what=f"Judge dim={dim_id} raised for case={context.case_id}",
                        level="error",
                    )
                    outcome = JudgeOutcome(score=None, error=f"{type(e).__name__}: {e}")
                if sink is not None:
                    # What the cell's judge spend is summed from: the outcome's usage, every attempt in it. A call that
                    # returned nothing at all reported no usage, and counts nothing, as the judge fold reads it. A
                    # cancel — the cell's deadline, or its run's — unwinds past this and counts nothing.
                    sink.add_spend("judge", outcome.usage.cost_usd if outcome.usage is not None else 0.0)
        if settled is not None:
            settled.append((dim_id, outcome))
        return outcome

    requests = judge_requests(template=template, judge_service=judge_service, context=context, only=only, units=units)
    # ``return_exceptions`` stays False on purpose: every other Exception is caught per call above, so
    # anything that reaches gather is a BaseException — a cell timeout's cancellation — or a host's
    # protocol defect, and must propagate, not be recorded as a score. Each call is a task of its own so
    # that, when one raises, the rest are cancelled and waited for (each releasing what it held) rather
    # than left running behind a phase that has already failed.
    calls = [asyncio.ensure_future(_judge_one(request)) for request in requests]
    try:
        outcomes = await asyncio.gather(*calls)
    except BaseException:
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        raise
    return [(call_key(request), oc) for request, oc in zip(requests, outcomes, strict=True)]


def _refusal(breach: CapBreach, pending: float | None, refused: _RefusedHold) -> HoldRefusal:
    """The refusal of ``refused`` by ``breach``, which counted ``pending`` beside what had landed, as the run's cost-cap
    record keeps it: its cause, and the hold and what was left where they mean something for that cause.

    :param breach: The cap's reading that refused it.
    :param pending: What the breach counted beside what had landed, the hold included when ``refused.counted``; None
        when it could not be priced.
    :param refused: The hold refused.
    :return: The refusal.
    """
    cause: HoldRefusalCause
    left: float | None = None
    if _unpriced_recorded(breach, pending):
        # An unpriced recorded result refuses every hold, whatever is left: no figure left would mean anything.
        cause = "unpriced_result"
    elif pending is None:
        cause = "unpriced_running"
    elif not refused.counted:
        cause = "unpriced_phase"
    else:
        cause = "short"
        assert refused.usd is not None
        # The hold was part of what the breach counted, so what was left for it is the cap less everything else.
        left = max(breach.max_cost_usd - (breach.accumulated_usd - refused.usd), 0.0)
    phase: HoldRefusalPhase = "rubric_dims" if refused.criterion is None else "claim_criterion"
    return HoldRefusal(phase=phase, criterion=refused.criterion, cause=cause, hold=refused.usd, left=left)


def _unpriced_recorded(breach: CapBreach, pending: float | None) -> int:
    """The recorded results whose spend could not be priced when ``breach`` was read: the cap counts an unpriced pending
    amount among them, so it is taken off (as the stop record's own count is)."""
    return breach.unpriced_results - (1 if pending is None else 0)


def _refusal_sentence(refusal: HoldRefusal, unpriced_results: int) -> str:
    """A refusal in one clause, for the log: the hold asked for and why the cap refused it.

    :param refusal: The refusal.
    :param unpriced_results: The recorded results whose spend could not be priced when it was refused.
    :return: The clause.
    """
    subject = "the cell's rubric dims" if refusal.criterion is None else f"claim criterion {refusal.criterion!r}"
    held = None if refusal.hold is None else f"${round_half_even(refusal.hold, 4)}"
    if refusal.cause == "short":
        assert refusal.left is not None
        return (
            f"{subject} asked the cap to hold {held}, the most it can cost, and the cap had "
            f"${round_half_even(refusal.left, 4)} left for it"
        )
    asked = f"{subject} asked the cap to hold {held}" if held is not None else f"{subject} could not be priced"
    if refusal.cause == "unpriced_phase":
        sent = "a call or bill of it could not be priced" if held is not None else "it was sent one call at a time"
        return f"{asked}, {sent}, and the run's spend reached the cap"
    if refusal.cause == "unpriced_running":
        return f"{asked}, and the running cells' spend could not be priced, so the cap could count nothing beside it"
    return (
        f"{asked}, and {unpriced_results} recorded result(s) spent what could not be priced, which refuses every hold"
    )


@dataclass(frozen=True)
class _CeilingReached:
    """One per-run ceiling the landed amount had reached when the run decided to start no new cell.

    The half of a :class:`~threetears.evals.schema.models.BudgetStop` that is known at the stop; the other half
    (what had landed once the running cells finished) is read when they have.

    :ivar currency: What the ceiling counts.
    :ivar ceiling: The ceiling, in the currency.
    :ivar landed_at_stop: What had landed when the stop was decided.
    :ivar unpriced_results: Recorded results whose spend could not be priced (``cost_usd`` only).
    :ivar cells_in_flight: Cells running when the stop was decided.
    """

    currency: BudgetStopCurrency
    ceiling: int | float
    landed_at_stop: int | float
    unpriced_results: int
    cells_in_flight: int


@dataclass
class _RunStop:
    """What stops a run, once one of its cells decided it — the first decision wins.

    A run executing its cells side by side cannot stop by raising from the cell that decided: the
    cells already running beside it have spent, and are recorded, saved and reported first. So the
    decision is held here, every cell not yet begun sees it and never starts, and
    :func:`execute_run` raises it once the last running cell has ended. A serial run reaches the same
    raise one cell sooner than it used to be raised, with nothing run in between.
    """

    #: The per-run ceilings the landed amounts had reached, when they stopped the run — every one that had,
    #: never only the first checked.
    ceilings: list[_CeilingReached] = field(default_factory=list)
    #: The provider's refusal of the calling account, when that stopped it.
    refusal: str | None = None
    #: The last cell's answer that the provider does not serve the run's model, when that stopped it.
    unserved: str | None = None

    @property
    def decided(self) -> bool:
        """Whether a cell has stopped the run."""
        return bool(self.ceilings) or self.refusal is not None or self.unserved is not None

    def budget(self, reached: list[_CeilingReached]) -> None:
        """Stop the run on the ceilings its landed amounts had reached, unless something stopped it first."""
        if not self.decided:
            self.ceilings = list(reached)

    def exhausted(self, refusal: str) -> None:
        """Stop the run on its account's refusal, unless something stopped it first."""
        if not self.decided:
            self.refusal = refusal

    def model_unserved(self, unserved: str) -> None:
        """Stop the run on its model not being served, unless something stopped it first."""
        if not self.decided:
            self.unserved = unserved


@dataclass
class RunCallbacks:
    """Optional progress / persistence hooks for the run loop."""

    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    on_result: Callable[[EvalResult], Awaitable[None]] | None = None


@dataclass(frozen=True, slots=True)
class StoredCell:
    """What a run taken up again keeps of one stored row: the scalars its take-up and its run loop read, never the row.

    A stored row carries its judge's reasoning, its kind's payload and its world events, so a take-up that held every
    row of a large run would hold the run's whole volume. The take-up reads the rows a page at a time
    (:mod:`~threetears.evals.kernel.run_pages`) and keeps this of each.

    :ivar summary: The row as the run loop counts a cell (:meth:`~threetears.evals.kernel.scoring.CellSummary.from_result`,
        persisted): its id, its cell, its outcome, its termination and its cost.
    :ivar infra_error: The harness fault it recorded, if any.
    :ivar exclusion: Why it is left out of the measures that need every rubric dimension
        (:func:`~threetears.evals.kernel.result_condition.trial_exclusion`), or ``None``.
    :ivar superseded_spend_usd: What the attempts it was written over spent (``EvalResult.superseded_spend_usd``).
    :ivar metered_calls: The metered calls it landed (``EvalResult.metered_calls``).
    :ivar metered_calls_refused: The metered calls it was refused (``EvalResult.metered_calls_refused``).
    :ivar written_over: What it was itself written over (``EvalResult.written_over``), which the row written over it
        carries on.
    """

    summary: CellSummary
    infra_error: str | None
    exclusion: ExclusionCause | None
    superseded_spend_usd: float | None
    metered_calls: int | None
    metered_calls_refused: int | None
    written_over: WrittenOver | None = None

    @classmethod
    def from_result(cls, row: EvalResult) -> StoredCell:
        """Keep what a take-up reads of a stored row.

        :param row: The row, as stored.
        :return: Its scalars.
        """
        return cls(
            summary=CellSummary.from_result(row, persisted=True),
            infra_error=row.infra_error,
            exclusion=trial_exclusion(row),
            superseded_spend_usd=row.superseded_spend_usd,
            metered_calls=row.metered_calls,
            metered_calls_refused=row.metered_calls_refused,
            written_over=row.written_over,
        )


@dataclass(frozen=True)
class StoredCells:
    """What a run taken up again already holds of its matrix: the cells it does not run again, and the rows it
    writes over, each kept as a :class:`StoredCell` rather than the row itself.

    :ivar done: The stored rows that count as done. Their cells are not run again, and the run's progress, its
        completeness and its every-cell checks count them beside the cells this holding runs.
    :ivar replaced: ``(case id, k)`` → the stored row of a cell this holding runs again. The cell is written under
        that row's id, over the row (a later epoch replaces an earlier one's row), so the cell keeps one row whatever
        id an older build gave it; and what the row's attempts spent moves onto the row written over it
        (``EvalResult.superseded_spend_usd``, and its metered calls into ``EvalResult.metered_calls``), so the run's
        cost cap and metered-call ceiling still count it.
    """

    done: tuple[StoredCell, ...] = ()
    replaced: Mapping[tuple[str, int], StoredCell] = field(default_factory=dict)


def cell_execution_order(
    run: EvalRun,
    test_cases: list[EvalTestCase],
    *,
    rng: random.Random | None = None,
    seed: str | None = None,
    case_order: Sequence[str] | None = None,
) -> list[tuple[int, EvalTestCase]]:
    """The order a run's cells are executed in — the full matrix, shuffled.

    Cells run one after another over hours, and the box they run on does not hold
    still: another job starts, a provider slows down, a leak degrades the process.
    Executed in nested ``k -> test case`` order, every such drift lands on the
    matrix as *structure* — the last case measured always sits later in the
    degradation than the first, so a case-level comparison silently carries the clock.
    Shuffling turns that same drift into noise spread across the coordinates, which
    is the difference between a confound and a wider error bar. It cannot remove
    the drift, and nothing here claims to: what it removes is the alignment between
    drift and the thing being compared.

    **The order is derived from the run's own id, so it is recorded by
    construction** — a run document is all anyone needs to reproduce which cell ran
    when, with no extra stored field to keep in sync. Note precisely what that
    reproducibility is: *this run document* always yields *this* order. Re-launching
    the same matrix mints a new run with a new id and therefore a new order, which
    is the point — two runs of one configuration should not share a position
    effect.

    **The seed is deliberately NOT part of the measurement-context key.** The
    context key names the conditions two runs must share to pool as repetitions,
    and this shuffle exists precisely so that cell position stops being one of
    them. Hashing a per-run-unique value would give every run a unique key and make
    nothing comparable with anything — inverting the key's purpose to record a
    quantity the shuffle was added to render irrelevant.

    :param run: The run whose matrix is being ordered; supplies ``k_runs`` and the id the
        order is derived from.
    :param test_cases: The resolved cases, one per matrix column.
    **An order shared across runs.** The arms of an interleaved launch run their cells in turn, case by case, so a
    provider's bad minute lands on every arm alike; for that turn to pair the arms by case it must also pair them
    in time, which needs every arm to play its cases in one order. ``seed`` (the launch group's id) gives that
    order: each cell is placed by a digest of the seed, its repeat and its case's id, so two runs sharing cells
    play them in the same relative order whatever order their case lists came in, and a run's cells another run
    does not have fall in among them.

    :param run: The run whose matrix is being ordered; supplies ``k_runs`` and the id the
        order is derived from.
    :param test_cases: The resolved cases, one per matrix column.
    :param rng: Generator to shuffle with. ``None`` derives the order from ``seed``, or from ``run.id``.
    :param seed: What to derive an order shared with other runs from; ignored beside ``rng``.
    :param case_order: Play the cases case by case in this order, each case's repeats in turn, in place of the
        shuffle (``RunnerOptions.case_order``); ``rng`` and ``seed`` are then unread.
    :return: Every ``(k_iteration, test_case)`` cell exactly once, in the order the run will
        execute them. Every cell is at the run's one candidate model.
    """
    if case_order is not None:
        # Case by case in the committed order, every repeat of a case before the next: a case's arms and repeats run
        # together in time, so a drift lands on all of them alike, which is what pairing them needs, and the cases
        # stand in an order fixed before any answer, so drift is still spread across the cases rather than aligned
        # with any one of them. A case the order does not name runs after, in the list's order.
        placed = {case: place for place, case in enumerate(case_order)}
        ordered = sorted(enumerate(test_cases), key=lambda item: (placed.get(item[1].id, len(placed)), item[0]))
        return [(k, tc) for _, tc in ordered for k in range(1, run.k_runs + 1)]
    cells = [(k, tc) for k in range(1, run.k_runs + 1) for tc in test_cases]
    if rng is None and seed is not None:
        # A digest rather than a shuffle: a shuffle's permutation depends on the list's length and order, so two
        # arms' lists that differed in either would not line up case for case.
        def place(cell: tuple[int, EvalTestCase]) -> bytes:
            return hashlib.sha256(f"{seed}\x00{cell[0]}\x00{cell[1].id}".encode()).digest()

        return sorted(cells, key=place)
    # The package's own generator, seeded off the run id as ``random.Random(run.id)`` seeds (a hash of the string
    # that does not depend on PYTHONHASHSEED), so the same run id gives the same order in every process, and the
    # order reads nothing but the id.
    (rng or SeededDraw(run.id)).shuffle(cells)
    return cells


async def execute_run(
    host: EvalHost,
    *,
    run: EvalRun,
    template: EvalTemplate,
    test_cases: list[EvalTestCase],
    judge_service: JudgeService | None,
    options: RunnerOptions,
    callbacks: RunCallbacks | None = None,
    budget_gate: Callable[[float | None], CapBreach | None] | None = None,
    on_cost: Callable[[float | None], None] | None = None,
    cell_sink: list[CellSummary] | None = None,
    stored: StoredCells | None = None,
) -> list[CellSummary]:
    """Execute an entire :class:`EvalRun` end-to-end.

    Produces one :class:`EvalResult` per ``(test_case × model × k_iteration)``.
    Persists each via ``host.storage.save_eval_result``; the run document is
    *not* mutated here — the job manager owns status transitions — save for one
    append: an error this loop contained so it could not fail a cell (a capture
    recording that could not be written, a concurrency probe that raised) is
    written on the run's ``error_details`` as the loop ends, however it ends,
    where an operator reads it rather than only in the log. Each cell runs
    under ``host.cell_timeout``, its spans go to ``host.trace_sink``, and its
    write runs on ``host.blocking_executor``.

    Cells are executed in the shuffled order :func:`cell_execution_order` derives
    from the run's id, not in nested ``k × model × test case`` order. The produced set is
    the identical matrix; only the sequence moves, so that drift over the run's duration
    spreads across the coordinates instead of aligning with one of them.

    **Serial or concurrent.** ``options.max_concurrent_cells`` cells run at once through
    ``options.cell_executor`` (:mod:`threetears.evals.run.executor`), starting in that order;
    ``1`` — what a launch declaring latency under test sets — runs each to its end before the
    next begins. A run executing its cells concurrently stamps every cell ``execution_mode =
    "concurrent"``, so the latency it recorded is kept out of every comparison. Each cell is
    the same work either way: its own sink, its own slice of the metered-call ledger, its own
    cassette handle, world session and trace windows. Two cells of one case do not capture at
    once, because a capture clears the case's previous recording as it starts.

    Returns one :class:`CellSummary` per cell, **not** the results themselves.
    Storage is where a result lives; a caller wanting a transcript, scores or
    spans loads them back by ``result_id``, having checked ``persisted``.
    Accumulating the full records here as well made a run's peak memory scale
    with its total trace volume, which is unbounded in the matrix size — a
    large sweep could exhaust the container before it finished. Callers that
    need each result *as it lands* have ``callbacks.on_result``, which sees the
    whole record and retains nothing.

    Every candidate kind arrives as a factory on ``options.candidate_kinds``, with whatever
    collaborators it needs bound by the host that built it, so this loop takes no subject
    factory and no simulator of its own. ``judge_service`` is the stateless single-dim judge;
    ``None`` skips all scoring (results carry empty score lists / None axes).

    ``cell_sink`` is the same list this returns, handed in by a caller that needs
    to see what was delivered even when this function does not return at all.
    Every way a run stops early destroys the frame before the ``return``: the
    cost cap raises, the job timeout cancels, an operator's cancel cancels. A
    caller owing a record of the run's shortfall — which is exactly the situation
    where there IS one — cannot get it from a return value that never arrives, so
    it passes a list, reads it in its own ``finally``, and this loop appends to it
    rather than to one of its own. Omitted, the loop keeps its own list and
    behaves as before.

    Per-run ceilings: the cost cap (``budget_gate``) and the metered-call ledger's ceiling are checked BEFORE
    each cell, against what has LANDED: the spend and the metered calls of the cells already recorded
    (``on_cost``, :meth:`~threetears.evals.run.metering.MeteredCallLedger.land`). When either has been reached
    (the gate returns a :class:`~threetears.evals.run.budget.CapBreach`: this run's accumulated cost has
    exceeded its cap, or a result's spend could not be priced), no new cell starts. The cells already
    running are neither asked nor refused anything: they finish whole, are recorded, and the loop then raises
    :class:`~threetears.evals.run.budget.BudgetStoppedError`, carrying a
    :class:`~threetears.evals.schema.models.BudgetStop` for EVERY ceiling reached at that boundary, each with
    the counters' numbers: the ceiling, what had landed at the stop and once the running cells finished, how
    many were running, how many never started and how many ran but were not judged. **A candidate's calls are
    never refused inside a cell**: a refusal there contaminated whichever cell asked after the ceiling was spent,
    so identical runs at width above 1 contaminated different cells, and a run may land past a ceiling by what its
    running cells' candidates go on to spend. A cell that loops is bounded by the cell timeout, not by a ceiling.
    A host whose metered tools are declared absent (``none_declared``) is the one in-cell refusal of a candidate's
    call left, at dispatch, and it is no budget.

    **The judge phase is admitted against the cost cap.** Judging is the engine's own spend, and a cell running
    when the cap was crossed would otherwise judge on past it. Before any judge call of a cell is paid for, the
    phase's summed price ceiling must fit what the run has spent (landed and running) beside the ceilings the
    phases already admitted hold; it waits while one holds, and is set aside once none does and it still does not
    fit. A set-aside cell asks the judge nothing, is marked (``EvalResult.judging_set_aside``) and left out of the
    judged readings under its own cause (``cost_cap``), its other readings counting it, its dims' judge errors naming
    the cap (a re-judge takes it up from the evidence it stored), and stops the run: no new cell starts, the run ends
    ``budget_stopped``, and its cost-cap record counts the cell (``BudgetStop.cells_not_judged``). The record is kept
    when the account's refusal or the unserved-model circuit stopped the run first: it rides that error, and the run,
    ``exhausted``, carries it. A cell whose deadline strikes while its judging waits for room is marked set aside the
    same way, but the record does not count it and it stops nothing: it waited on a hold that might have billed less,
    so the cap's shortage was never established; its mark is its count (the summary's ``n_not_judged``). A phase the
    judge cannot price holds the run's judging alone and sends one call at a time while the run is within its cap; when
    the cap refuses its next call after the judge failed it on a dim, the cell is the judge's fault, not a set-aside.
    So judging stays within the cost cap wherever its price ceiling bounds what its calls are billed, and passes it
    by one call at most when the judge cannot price its calls. No gate (``budget_gate`` ``None``, or one that admits any amount) asks nothing.

    Every already-run cell is saved before its successor's check, so nothing
    produced is lost; the job manager translates the raise into the
    ``budget_stopped`` status and records the stops on the run. ``on_cost`` is invoked with each saved result's
    ``cost_usd`` so the cap accumulates this run's spend in memory and trips on
    the next cell once it's over — ``None`` for a result whose spend went unpriced, which
    the cap counts as such. Both default ``None`` (no gating / no
    recording) — the pure-function contract for tests and cap-disabled contexts.

    Apparatus faults: a cell an :class:`~threetears.evals.kernel.host.apparatus.ApparatusError`
    out of its kind's ``prepare`` or ``invoke`` ended is recorded excluded and the loop goes on. A replay miss
    (:class:`~threetears.evals.kernel.host.apparatus.ReplayMiss`: a recording that cannot serve the run, wherever it
    is met) is not,
    nor any rig fault out of a judge call, in its judge phase or out of a judge kind's ``invoke``
    (:class:`JudgeCallUnserved`): the cell is recorded ``apparatus_failed`` naming the call, and the fault fails the
    run, as a judge completion breaking the protocol does. Only when EVERY cell of the run ended that
    way does the loop raise :class:`EveryCellApparatusFailedError`, after the last cell is saved:
    the rig never worked, so the run measured nothing, and the job manager files it ``failed``. When every
    cell was excluded for an ``infra`` fault the harness recorded on it but not all by the rig (a provider that
    declined every call, say), it raises :class:`NothingMeasuredError` the same way. A cell lost to a judge call's
    error alone does not count toward it: a re-judge recovers that cell.

    **A run taken up again** (``stored``) runs only the cells it does not already hold: the run's whole order, with
    its done cells left out, never an order of the rest, which would be another order (a shuffle's permutation
    depends on the list it shuffles). Its done cells count as they would have, had the run never stopped: its
    progress starts from them over the whole matrix, they are in what this returns (so in its completeness), and
    the every-cell checks below count them. A cell it runs again over a stored row is written under that row's id.

    Cancellation: a cancel that lands while a cell runs is delivered once that cell is recorded —
    excluded under the ``cancelled`` termination, with the spend its sink holds — and saved, so
    the money a cancelled run spent on its last cell is on the record with the rest.

    Account exhaustion: when a cell's candidate, simulator or judge call was refused for the
    calling ACCOUNT (``_CellSink.account_refusal`` — out of credit, or the key refused), that
    cell is saved and reported like any other, and then the loop stops by raising
    :class:`~threetears.evals.run.budget.AccountExhaustedError` once the cells still running have ended:
    every model behind the key would get the same answer, so no further cell is launched. The error carries how far the
    run got and what its delivered results cost, summed from the cells this loop recorded; the job manager
    translates it into the ``exhausted`` status. Unlike the cost cap this needs no caller wiring —
    the refusal is observed, not configured.

    A model not served: when the provider answers that it does not serve the model the run's candidate names (a
    retired model, a model id it does not know: ``CandidateOutput.model_unserved``), the cell is lost to the test setup
    and never judged. Once three cells in a row (``_UNSERVED_CIRCUIT_CELLS``) have met that answer the loop stops as it
    does for the account, raising :class:`~threetears.evals.run.budget.ModelUnservedError` once the cells still running
    have ended; a cell whose model was served in between starts the count again. A run whose matrix ran out first,
    holding any such cell, raises it too, after its last cell: a run ends ``completed`` holding no cell its model was
    not served for. The job manager files it ``exhausted``, naming the model and the provider's words, and a take-up
    once the model is served runs those cells again.

    :raises ValueError: ``judge_service`` and ``run.judge_model`` disagree about whether this run is
        judged — one is set and the other is not. Refused before any cell runs, so nothing
        has been spent.
    :raises BudgetStoppedError: A per-run ceiling (the cost cap, the metered-call ceiling, or both) had been
        reached before a cell would start, or the cost cap set a cell's judging aside.
    :raises AccountExhaustedError: A cell's call was refused for the calling account.
    :raises ModelUnservedError: The provider does not serve the run's model, as the circuit counts it.
    :raises EveryCellApparatusFailedError: An apparatus fault excluded every cell the run produced.
    :raises ApparatusError: A replay miss wherever it is met (:class:`~threetears.evals.kernel.host.apparatus.ReplayMiss`),
        or a judge call the rig could not serve (the run's scoring judge's or a judge kind's judge under test's),
        naming the call; its cell is recorded first.
    :raises NothingMeasuredError: Every cell was excluded for an ``infra`` fault the harness recorded on it, not every
        one by an apparatus fault.
    :raises asyncio.CancelledError: The run was cancelled; the cell it struck is recorded first, unless the run is
        no longer this holding's (below).
    :raises JobFenced: A cell's write found the run no longer this holding's — written lost, or held at a later lease
        epoch — so nothing was written of it, and the run's work stopped there.
    """
    # Every result is stamped with ``run.judge_model``, and every read surface takes a blank there
    # to mean "this run was not judged". So a judged run with no judge model would file its scores
    # with their judge lost, and an unjudged run naming one claims a judge that scored nothing. The launch that resolves the judge
    # lives with the host, so the runner is the one point every host's judged run passes through,
    # and the one place the pairing can be held.
    if (judge_service is None) != (run.judge_model is None):
        raise ValueError(
            "a judged run must name its judge and an unjudged run must name none: "
            f"judge_service is {'set' if judge_service is not None else 'None'} but "
            f"run.judge_model is {run.judge_model!r}. Record on the run the model the judge service "
            "scores with, or pass no judge service."
        )

    # Refused before any cell runs, so nothing has been spent: a template's claim criteria are the judge's to grade,
    # and one with a web budget checks claims on the run's web search, priced wherever a cost cap is enforced. A gate
    # that admits any amount enforces nothing, as the judging gate below reads it.
    _refuse_claim_criteria_unjudged(
        template,
        judged=judge_service is not None,
        web=options.web_search,
        rates=options.external_rates,
        enforced=budget_gate is not None and budget_gate(math.inf) is not None,
    )

    # A check the grammar refused at launch is graded on no cell, so a template stored before a grammar rule
    # does not turn every cell into a rig fault; the run names the check and why (`EvalRun.refused_goal_checks`).
    template = template_as_graded(template, run.refused_goal_checks)
    callbacks = callbacks or RunCallbacks()
    stored = stored if stored is not None else StoredCells()
    total = len(test_cases) * run.k_runs
    done = len(stored.done)
    # Each cell an apparatus fault excluded, by its fault — see the check after the loop.
    apparatus_failures: list[str] = [
        cell.infra_error or "an apparatus fault"
        for cell in stored.done
        if cell.summary.termination == "apparatus_failed"
    ]
    # Each cell excluded for a fault the harness recorded on it, by its error — see the check after the loop.
    infra_exclusions: list[str] = [
        cell.infra_error for cell in stored.done if cell.exclusion in _RECORDED_FAULTS and cell.infra_error
    ]
    # The cells that found the run's model not served, in a row as the loop records them, which the circuit reads, and
    # the last one's message, which the check after the loop reads. A take-up runs a stored unserved cell again, so no
    # done cell is one.
    unserved_in_a_row = 0
    last_unserved: str | None = None
    # How many of this holding's cells found the model not served, which a cap stop names beside its record.
    unserved_cells = 0
    # The caller's list when it supplied one, so what it can read mid-flight is
    # the identical object this returns — never a copy that could disagree.
    summaries: list[CellSummary] = cell_sink if cell_sink is not None else []
    summaries.extend(cell.summary for cell in stored.done)

    # One lane for the whole run, so every cell records into — or replays — the one corpus the run
    # names: its own id for a capture, the capture it names for a replay. ``None`` with cassettes off.
    cassettes = CassetteLane.for_run(run, host.storage)
    # A caller-supplied probe that raises degrades its covariate to unmeasured (``_sample_concurrent_eval_jobs``),
    # logged there; each distinct failure is also counted here, to be written on the run as the loop ends.
    probe_failures: Counter[str] = Counter()
    if (probe := options.concurrent_eval_jobs_probe) is not None:
        options = replace(options, concurrent_eval_jobs_probe=_counting_failures(probe, probe_failures))

    # The variant is the resolved contestant stack, which a run holds fixed — it is one
    # arm — so resolve it once rather than per cell. Every result the loop produces carries it, timeouts and stubs
    # included: a cell that failed still observed a specific variant, and
    # dropping the key there would silently bias any grouping toward successes.
    #
    # READ from what the launch stamped on the run, never derived a second time here. The run
    # carries the lever map its own launch resolved, and digesting that map is what makes this
    # loop's keys the same keys the run says it has. A second independent derivation would agree
    # today and is exactly the drift this pre-image was added to remove: two readers of one
    # question, authored apart, where either can move without the other hearing about it. The
    # run is authoritative; a run that carries no map (one its host assembled without the launch)
    # falls through to the derivation inside.
    variant = resolve_variant_identity(run=run, profile=host.profile)
    model = run.candidate_model
    # The holding of the run every cell is written under: its lease's epoch, stamped on each result so the store
    # writes the cell only while this holding is the run's (``save_eval_result``'s cell rule). 0 for a run held under
    # no lease.
    lease_epoch = run.lease.epoch if run.lease is not None else 0
    if stored.done or stored.replaced:
        # Taken up: a row an earlier holding left pending its trace is recovered now from its stored grade, with no
        # call, before this holding runs a cell. Never lost here: that holder's trace write is not fenced by its lease
        # and may still land, so only this holding's end loses a row whose trace is absent.
        await _settle_pending_claims(host, run, template, through_epoch=lease_epoch - 1, lose_untraced=False)

    # Shuffled rather than nested k -> model -> test case: within-run drift
    # (a box that slows, a neighbouring job, a leak) would otherwise land on the
    # matrix aligned with the coordinate being compared. See
    # :func:`cell_execution_order` for the order's derivation and why its seed is
    # not a measurement condition. Cells START in this order however many run at once.
    order = cell_execution_order(
        run, test_cases, rng=options.cell_order_rng, seed=options.cell_order_seed, case_order=options.case_order
    )
    if stored.done:
        # Filtered after it is ordered, never ordered after it is filtered: the run's own order with its done cells
        # left out is the order an uninterrupted run would have run the rest in.
        held = {(cell.summary.test_case_id, cell.summary.k_iteration) for cell in stored.done}
        order = [(k, tc) for k, tc in order if (tc.id, k) not in held]
    # The run's width, narrowed to its own matrix: a run of one cell is serial whatever was asked, and
    # its cells say so (``execution_mode`` reads the width off these options).
    width = min(options.max_concurrent_cells, max(len(order), 1))
    if width != options.max_concurrent_cells:
        options = replace(options, max_concurrent_cells=width)
    executor = options.cell_executor if options.cell_executor is not None else InProcessCellExecutor()
    # The sinks of the cells running now, which the stop record counts when a ceiling stops the run.
    in_flight: list[_CellSink] = []
    # How many cells started, so the cells a stop kept from starting are counted rather than inferred. A count,
    # never the sinks: a finished cell's sink holds its output, and keeping every one would hold the run's whole
    # trace volume until it ends.
    cells_started = 0
    # What stops the run, once a cell decided it. Later cells see it and never start; the cells
    # already running finish, are saved and reported, and the stop is raised once they all have.
    stop = _RunStop()
    # Callbacks are awaited one at a time, so a host's progress write (a read-modify-write on the run)
    # never races another cell's.
    reporting = asyncio.Lock()
    # A capture clears the case's previous recording as its cell wires up, so two cells of one case
    # capturing at once would interleave their writes. They take turns; cells of different cases do not.
    case_turns: dict[str, asyncio.Lock] | None = {} if run.cassette_mode == "capture" and width > 1 else None

    # The cells whose judging the cost cap refused, and the stop the first of them decided: the cost cap's own reading
    # at that moment, kept as the run's cost-cap record however the run came to stop. A cell whose deadline struck
    # while its judging waited for room is marked set aside on its row, and is neither counted here nor a stop.
    cells_not_judged = 0
    judging_stop: _CeilingReached | None = None
    # The first hold the cap refused, with what it had left for it, which the run's cost-cap record states.
    first_refusal: HoldRefusal | None = None

    def running_spend() -> float | None:
        """What the running cells have spent so far (:meth:`_CellSink.spent_so_far`); ``None`` once some of it could
        not be priced."""
        amounts: list[float] = []
        for running in in_flight:
            amount = running.spent_so_far(options.external_rates)
            if amount is None:
                return None
            amounts.append(amount)
        return math.fsum(amounts)

    def judging_set_aside(
        breach: CapBreach,
        pending: float | None,
        refused: _RefusedHold,
        *,
        judge_faulted: bool = False,
        counts_cell: bool = True,
    ) -> None:
        """Count a cell whose judging the cap set aside, and stop the run at the first: no new cell starts.

        A cell whose judge already failed it on a dim of the same phase (``judge_faulted``) is the judge's fault, not
        a set-aside, so it is not counted; the cap still had too little left for its other dims, so the run stops. A
        claim criterion the cap refused (``counts_cell`` False) is not counted either: the cell's dims were judged,
        and the criterion's loss is on the cell (``EvalResult.claim_failures``, ``cost_cap``). Nor is a unit call the
        cap refused after something of the cell was judged: each unit left unasked records it
        (``EvalResult.unit_scores``).
        """
        nonlocal cells_not_judged, judging_stop, first_refusal
        if not judge_faulted and counts_cell:
            cells_not_judged += 1
        refusal = _refusal(breach, pending, refused)
        if first_refusal is None:
            first_refusal = refusal
        if judging_stop is not None:
            log.warning(
                "Eval run %s: its cost cap had too little left for another running cell's judging; %s",
                run.id,
                _refusal_sentence(refusal, _unpriced_recorded(breach, pending)),
            )
            return
        # The breach counted ``pending`` beside what had landed (``EvalRunCostCap.check``); what had landed is what a
        # stop record states, and an unpriced pending amount is the running cells', not a recorded result's.
        judging_stop = _CeilingReached(
            "cost_usd",
            breach.max_cost_usd,
            max(breach.accumulated_usd - (pending or 0.0), 0.0),
            breach.unpriced_results - (1 if pending is None else 0),
            len(in_flight),
        )
        log.warning(
            "Eval run %s stopping: its cost cap of %s had too little left for a running cell's judging after %d/%d "
            "results; that cell is %s, no new cell starts, and the %d cell(s) still running are judged only as the "
            "cap admits; %s",
            run.id,
            breach.max_cost_usd,
            done,
            total,
            "the judge's fault on a dim it asked first"
            if judge_faulted
            else "set aside unjudged"
            if counts_cell
            else "judged on its dims, with a claim criterion lost to the cap"
            if refused.criterion is not None
            else "judged on what was asked before, with its unit dimensions' remaining units lost to the cap",
            len(in_flight) - 1,
            _refusal_sentence(refusal, _unpriced_recorded(breach, pending)),
        )
        stop.budget([judging_stop])

    # A gate that admits any amount bounds nothing (cost enforcement is off), so its judging is left unasked.
    judging_gate = (
        _JudgingGate(budget_gate, running_spend, judging_set_aside)
        if budget_gate is not None and budget_gate(math.inf) is not None
        else None
    )

    def landed_reading(ceiling: float) -> CapBreach | None:
        """The cost cap's reading of what has landed, whether or not the run is past its cap.

        The gate gives its figures only on a breach, counting a pending amount beside what has landed, so a run
        still within its cap is read by asking it about an amount past its ceiling and taking that amount off.
        """
        if budget_gate is None:
            return None
        if (breach := budget_gate(0.0)) is not None:
            return breach
        probe = ceiling + 1.0
        probed = budget_gate(probe)
        if probed is None:
            return None
        return replace(probed, accumulated_usd=max(probed.accumulated_usd - probe, 0.0))

    def ceilings_reached() -> list[_CeilingReached]:
        """Every per-run ceiling the LANDED amounts have reached: the recorded cells', never the running ones'."""
        reached: list[_CeilingReached] = []
        if budget_gate is not None and (breach := budget_gate(0.0)) is not None:
            reached.append(
                _CeilingReached(
                    "cost_usd", breach.max_cost_usd, breach.accumulated_usd, breach.unpriced_results, len(in_flight)
                )
            )
        ledger = options.metered_calls
        if ledger is not None and ledger.ceiling is not None and ledger.ceiling_reached:
            reached.append(_CeilingReached("metered_calls", ledger.ceiling, ledger.landed_calls, 0, len(in_flight)))
        return reached

    def draining() -> bool:
        """Whether the run was asked to start no further cell (``RunnerOptions.stop_starting``)."""
        return options.stop_starting is not None and options.stop_starting.is_set()

    async def run_cell(k: int, tc: EvalTestCase) -> None:
        """One cell of the matrix, waiting its turn on its case first when the run captures."""
        if stop.decided or draining():
            return
        if case_turns is None:
            await one_cell(k, tc)
            return
        async with case_turns.setdefault(tc.id, asyncio.Lock()):
            await one_cell(k, tc)

    async def one_cell(k: int, tc: EvalTestCase) -> None:
        nonlocal cells_started
        # A stop decided, or a drain asked, while this cell waited for its turn reaches it here too.
        if stop.decided or draining():
            return
        # Both per-run ceilings, read here: stop gracefully BEFORE starting a cell once what the recorded cells
        # landed has reached either. The cells already running are refused no candidate call; they finish, their
        # judging admitted only as the cost cap has room for it (``judging_gate``). Results already saved are
        # preserved; the stop becomes a ``budget_stopped`` run.
        if not (reached := ceilings_reached()) and judge_service is not None and judging_gate is not None:
            # A judged run also stops once the running cells' spend leaves the cap nothing: a cell started then would
            # pay for its candidate and have its judging set aside. Where it is the judging already admitted that fills
            # the cap, the cell waits for it to end instead: it is billed less than it holds.
            full = await judging_gate.no_room()
            # It may have waited for a phase to end, and the run been stopped, drained or landed on a ceiling meanwhile.
            if stop.decided or draining():
                return
            if not (reached := ceilings_reached()) and full is not None:
                breach, pending = full
                reached = [
                    _CeilingReached(
                        "cost_usd",
                        breach.max_cost_usd,
                        max(breach.accumulated_usd - (pending or 0.0), 0.0),
                        breach.unpriced_results - (1 if pending is None else 0),
                        len(in_flight),
                    )
                ]
        if reached:
            for ceiling in reached:
                log.warning(
                    "Eval run %s stopping: %s landed %s against its ceiling of %s after %d/%d results, with %d "
                    "cell(s) still running that will finish",
                    run.id,
                    ceiling.currency,
                    ceiling.landed_at_stop,
                    ceiling.ceiling,
                    done,
                    total,
                    ceiling.cells_in_flight,
                )
            stop.budget(reached)
            return
        # Per-cell timeout: bound the WHOLE result execution (candidate turn + delivery drain +
        # judging) so a hung cell is capped here and the run proceeds to the rest, instead of
        # stalling to the matrix-adaptive eval_job backstop.
        #
        # The deadline cancels the cell from outside, so everything its frame held dies with it.
        # What the record needs survives on ``sink``, which this loop owns, the kind reports
        # into, and the timeout arm reads: the spend already billed, the
        # per-role rows, the output so far, and what the cell was waiting on when it struck.
        cell = CellIdentity(
            run_id=run.id,
            test_case_id=tc.id,
            cell_id=str(uuid.uuid7()),
            subject_id=run.subject_snapshot.subject_id,
            k_iteration=k,
            variant_key=variant.variant_key,
        )
        sink = _CellSink(cell=cell, judging_gate=judging_gate)
        cells_started += 1
        in_flight.append(sink)
        try:
            # Everything the loop does for the cell, its deadline and cancellation arms and the recording of its
            # result included, reads as the cell's: ``current_cell_identity`` is its identity until it is recorded.
            with bind_cell_identity(cell):
                await run_and_record(k, tc, sink)
        finally:
            # Recorded (``on_cost``) or abandoned with the run: either way its spend is in flight no more.
            if sink in in_flight:
                in_flight.remove(sink)

    def cut_short(sink: _CellSink, tc: EvalTestCase, k: int, why: str) -> CellOutcome:
        """A cell cancelled with its run, or interrupted, while it ran: recorded excluded on the rig's side with what it
        had spent, which lives only on its sink. ``why`` says which, in its log line and its row."""
        _, waiting_on = _DEADLINE_CHARGE[sink.pending]
        log.warning(
            "Eval cell %s while waiting on %s (test_case=%s model=%s k=%s run=%s); recording what it had spent",
            why,
            waiting_on,
            tc.id,
            model,
            k,
            run.id,
        )
        errors = sink.errors = _ErrorLedger.of(sink.side())
        msg = f"cell {why} while waiting on {waiting_on}"
        if sink.judging is None:
            errors.add_infra(msg)
        return _cut_short_cell(
            sink=sink,
            scope_id=run.scope_id,
            eval_run_id=run.id,
            test_case_id=tc.id,
            model=model,
            k_iteration=k,
            subject_id=run.subject_snapshot.subject_id,
            variant=variant,
            concurrent_eval_jobs=_sample_concurrent_eval_jobs(options),
            termination="cancelled",
            judge_model=run.judge_model,
            rate_table=options.external_rates,
            unfinished_judging=f"did not finish: {msg}",
        )

    async def run_and_record(k: int, tc: EvalTestCase, sink: _CellSink) -> None:
        nonlocal done, unserved_in_a_row, unserved_cells, last_unserved
        cancelled_in_cell = False
        # A ``KeyboardInterrupt`` raised in this cell's own step (a Ctrl+C landing while candidate code or the cell's
        # scoring runs on the loop thread): the cell is recorded cut as a cancelled one is, then it is raised.
        interrupted: KeyboardInterrupt | None = None
        run_defect: CandidateKindDefect | CompletionProtocolDefect | ApparatusError | None = None
        try:
            async with host.cell_timeout(options.cell_timeout_s):
                result, cell_trace = await run_one_result(
                    host,
                    template=template,
                    test_case=tc,
                    subject_id=run.subject_snapshot.subject_id,
                    model=model,
                    k_iteration=k,
                    eval_run_id=run.id,
                    scope_id=run.scope_id,
                    judge_service=judge_service,
                    options=options,
                    judge_model=run.judge_model,
                    cassettes=cassettes,
                    variant=variant,
                    subject_snapshot=run.subject_snapshot,
                    sink=sink,
                )
        except EvalCellTimeout as timed_out:
            # NOSILENT: the cell is recorded cut short (``cell_timeout``), the deadline charged in its errors.
            charged_to, waiting_on = _DEADLINE_CHARGE[sink.pending]
            log.error(
                "Eval cell timed out after %.0fs waiting on %s (test_case=%s model=%s k=%s run=%s attribution=%s)",
                timed_out.elapsed_s,
                waiting_on,
                tc.id,
                model,
                k,
                run.id,
                timed_out.attribution,
            )
            # Whose failure the deadline is follows what it struck: the candidate's own turn or
            # the background work it started fails the cell; the simulator, the judge or the rig
            # excludes it. Recorded beside the errors the kind had
            # reported, so one it recorded before the deadline keeps its own category and
            # ``classify_result`` reads one set of fields for every exit. Kept on the sink, where
            # the account-refusal check below reads it however the cell ended. A deadline in the
            # judge phase is charged to each dim it cut off instead (``_cut_short_cell``); a kind
            # naming the judge outside that phase is waiting on nothing the engine runs, so on the rig.
            errors = sink.errors = _ErrorLedger.of(sink.side())
            msg = f"cell timeout while waiting on {waiting_on}: {timed_out}"
            if charged_to == "candidate":
                errors.add_candidate(msg)
            elif charged_to == "infra" or (sink.judging is None and (sink.claiming is None or not sink.claiming.begun)):
                # A deadline inside the claims phase is each unfinished criterion's loss alone (``deadline``): the
                # dims already settled stand, and the cell keeps its pass.
                errors.add_infra(msg)
            # Checks the kind already reported are kept as it reported them (``_degraded_capture_fields``).
            # A candidate-charged deadline before that cancelled the grading, so the checks a candidate
            # failure counts as failed are the template's own — stamped as unevaluated failures, so
            # ``counted_goal_verdicts`` counts them as it counts every other candidate failure's.
            # A rig-charged deadline is in no per-check rate and stamps none.
            result, cell_trace = _cut_short_cell(
                sink=sink,
                scope_id=run.scope_id,
                eval_run_id=run.id,
                test_case_id=tc.id,
                model=model,
                k_iteration=k,
                subject_id=run.subject_snapshot.subject_id,
                variant=variant,
                # The cell ran — long enough to time out. A timed-out cell is the single most
                # valuable observation for "was something else running?", so the conditions are
                # sampled here rather than nulled.
                concurrent_eval_jobs=_sample_concurrent_eval_jobs(options),
                termination="cell_timeout",
                judge_model=run.judge_model,
                rate_table=options.external_rates,
                # A deadline that struck while the judging waited for the cap's room cut off no judge call: the cap
                # kept the judging from starting, so the cell is set aside under it, as a refused phase is.
                unfinished_judging=_JUDGING_SET_ASIDE if sink.awaiting_room else f"did not finish: {msg}",
                judging_set_aside=sink.awaiting_room,
                ungraded_goal_checks=(
                    _unevaluated_goal_checks(template, waiting_on=waiting_on) if charged_to == "candidate" else []
                ),
            )
            # A set-aside here is neither a stop nor counted on the cap's record: a phase waits only while another holds
            # room it may not bill, so the cap's shortage was never established. The cell's mark is its count.
        except asyncio.CancelledError as cancel:
            # NOSILENT: the cell is recorded excluded with what it spent, and the cancel is re-raised once it is saved.
            # The run was cancelled while this cell ran. The cancel still ends the run — it is
            # re-raised below, once the cell is accounted for — but the cell's spend was real, and
            # it lives only on this sink, so it is recorded as an excluded cell first rather than
            # dropped with the frame. Excluded on the rig's side: nothing the candidate did ended it.
            cancelled_in_cell = True
            try:
                result, cell_trace = cut_short(sink, tc, k, "cancelled with its run")
            except Exception as failed:
                contain(failed, log=log, what=f"a cancelled cell of run {run.id} could not be recorded", level="error")
                raise cancel from failed
        except KeyboardInterrupt as stopped:
            # NOSILENT: a Ctrl+C landing in this cell's own step cuts it as a cancel does: recorded excluded with what it
            # spent, and the interrupt is raised itself once the cell is saved, whatever the saving meets.
            cancelled_in_cell = True
            interrupted = stopped
            try:
                result, cell_trace = cut_short(sink, tc, k, "interrupted (Ctrl+C)")
            except Exception as failed:
                contain(
                    failed, log=log, what=f"an interrupted cell of run {run.id} could not be recorded", level="error"
                )
                raise stopped from failed
        except (CandidateKindDefect, CompletionProtocolDefect, ApparatusError, JudgeCallUnserved) as raised:
            # NOSILENT: the cell is recorded excluded with what it spent, and the defect is re-raised to fail the run.
            # The host's code — a kind contradicting its declaration, a judge completion short of the protocol —
            # which every cell would meet, so it fails the run; it is re-raised below. So does a replay miss wherever
            # it is met (a ReplayMiss: a recording that cannot serve the run), and any judge call the rig could not
            # serve, the run's scoring
            # judge's or, carried out of ``invoke`` as a JudgeCallUnserved, the judge kind's judge under test (a
            # candidate's other rig faults are excluded in their cell and never reach here): a replay must fail at the
            # miss, never read on fewer cells (owner ruling, #1162). Either way the cell and the run name the rig's
            # own fault. But what the cell was billed
            # before it was found is real spend, and lives only on this sink: the cell is recorded excluded first,
            # so the run's totals and its cost cap count it, as a cancelled cell's are.
            defect = raised.fault if isinstance(raised, JudgeCallUnserved) else raised
            log.error(
                "Eval cell hit %s, which fails its run (test_case=%s model=%s k=%s run=%s); recording what it spent",
                type(defect).__name__,
                tc.id,
                model,
                k,
                run.id,
            )
            errors = sink.errors = _ErrorLedger.of(sink.side())
            errors.add_apparatus(f"{type(defect).__name__}: {defect}")
            result, cell_trace = _cut_short_cell(
                sink=sink,
                scope_id=run.scope_id,
                eval_run_id=run.id,
                test_case_id=tc.id,
                model=model,
                k_iteration=k,
                subject_id=run.subject_snapshot.subject_id,
                variant=variant,
                concurrent_eval_jobs=_sample_concurrent_eval_jobs(options),
                termination="apparatus_failed",
                judge_model=run.judge_model,
                rate_table=options.external_rates,
                unfinished_judging=f"did not finish: the run failed on {type(defect).__name__}",
                # A criterion the defect cut short was failed by a call, never by a deadline.
                unfinished_claims="provider_error",
            )
            run_defect = defect
        # A write failure loses the cell — this loop holds no second copy that
        # could stand in for the lost record. Say so loudly and carry the answer
        # on the summary; the run still proceeds, because one unwritable cell is
        # not a reason to discard the rest of a sweep that has already been paid for.
        #
        # Off the loop, and waited for to its end even through a cancel: the write cannot be
        # interrupted once a worker has it, so abandoning the wait would record this cell as lost
        # while its row lands anyway. The cancel is delivered once the cell is accounted for below.
        # The cell's metered calls, as the run's ledger lands them below, and whether the account paying for the run
        # refused it: the row is what a later holding of the run counts its ceiling from and plans its cells by.
        # A cut cell's accounting is the cancel's or the interrupt's to finish, never to end: whatever it meets is
        # recorded, and the cancel or the interrupt goes on.
        try:
            metered = sink.meter.tally().calls if options.metered_calls is not None and sink.meter is not None else None
            result = result.model_copy(
                update={
                    "lease_epoch": lease_epoch,
                    "metered_calls": metered,
                    "account_refused": sink.account_refusal is not None,
                    "model_unserved": sink.errors.model_unserved,
                }
            )
            if (over := stored.replaced.get((tc.id, k))) is not None:
                # Written over the cell's stored row, under its id (an older build minted ids, so it may not be the
                # derived one), carrying what the attempts it replaces spent: the row was their only record.
                superseded = (
                    None
                    if over.summary.cost_usd is None or over.superseded_spend_usd is None
                    # The replaced row's dropped sends move with its spend, so its next take-up's cap still counts them.
                    else over.summary.cost_usd + over.summary.maybe_billed_usd + over.superseded_spend_usd
                )
                result = result.model_copy(
                    update={
                        "id": over.summary.result_id,
                        "superseded_spend_usd": superseded,
                        # So the cells that ran again are still counted once no row of the cut is kept
                        # (``redrawn_cells``): cut where this attempt or one before it was cut while it ran.
                        "written_over": "cut"
                        if over.summary.termination == "cancelled" or over.written_over == "cut"
                        else "unanswered",
                        "metered_calls": None
                        if metered is None and over.metered_calls is None
                        else (metered or 0) + (over.metered_calls or 0),
                    }
                )
                if cell_trace.result_id != over.summary.result_id:
                    over_id = over.summary.result_id
                    cell_trace = cell_trace.model_copy(update={"id": eval_trace_doc_id(over_id), "result_id": over_id})
            saving = asyncio.ensure_future(
                run_blocking(host.blocking_executor, host.storage.save_run_cell, result, cell_trace)
            )
            cancelled_while_saving = await wait_through_cancellation(saving)
            try:
                saving.result()
                persisted = True
            except JobFenced as fenced:
                # The run is no longer this holding's: written lost (by a reader that found its lease lapsed, or by this
                # process's shutdown), or taken up at a later epoch. Nothing was written, and the cell is not this
                # run's to count: the run's work stops here, as a fenced renewal stops it — a cancel still pending is
                # delivered, and otherwise the fence ends the run's loop.
                log.warning(
                    "Eval cell not recorded — the run is no longer this holding's (test_case=%s model=%s k=%s run=%s): %s",
                    tc.id,
                    model,
                    k,
                    run.id,
                    fenced,
                )
                if interrupted is not None:
                    raise interrupted from fenced
                if cancelled_in_cell or cancelled_while_saving:
                    raise asyncio.CancelledError from fenced
                raise
            except StorageError:
                # NOSILENT: carried on the cell's summary as not persisted, which the run's completeness counts as a
                # lost cell and every surface discloses as DEGRADED.
                persisted = False
                log.error(
                    "Eval result NOT persisted — cell is lost (result=%s run=%s test_case=%s model=%s k=%s)",
                    result.id,
                    run.id,
                    tc.id,
                    model,
                    k,
                )
            summaries.append(
                replace(
                    CellSummary.from_result(result, persisted=persisted),
                    largest_judging_hold_usd=judging_gate.largest_hold_usd if judging_gate is not None else None,
                )
            )
            done += 1
            # Accumulate this cell's spend into the per-run cost cap so the
            # run trips its own cap on the next cell once it's over.
            # Passed as it stands: ``None`` is unpriced spend, which the cap counts
            # as such and an enforcing cap stops on. Out of the in-flight set in the same step, so the
            # cap never counts it twice.
            in_flight.remove(sink)
            if on_cost is not None:
                # Beside it, any send that broke before a response began and was sent again, which the provider may have
                # billed and no row's cost holds: counted at its call's own price, so the cap counts what it cannot see.
                on_cost(
                    None
                    if result.cost_usd is None
                    else result.cost_usd + maybe_billed_usd(result.usage, result.cost_roles)
                )
            # The cell's metered calls land on the run in the step that records its result: the metered-call
            # ceiling is read against these and never against calls a running cell has made.
            if options.metered_calls is not None and sink.meter is not None:
                options.metered_calls.land(sink.meter)
        except Exception as failed:
            if not cancelled_in_cell:
                raise
            contain(failed, log=log, what=f"a cut cell of run {run.id} could not be accounted for", level="error")
            if interrupted is None:
                raise asyncio.CancelledError from failed
        finally:
            if interrupted is not None:
                # The person's Ctrl+C leaves this cell whatever its accounting met: a failure there is recorded above, and
                # the interrupt does not carry it.
                raise interrupted
        if cancelled_in_cell or cancelled_while_saving:
            raise asyncio.CancelledError
        if run_defect is not None:
            raise run_defect
        if sink.errors.apparatus_failed:
            apparatus_failures.append(sink.errors.infra_error or "an apparatus fault")
        # The harness's own fault on the cell, not a judge call's alone: a re-judge recovers that one.
        if trial_exclusion(result) in _RECORDED_FAULTS and result.infra_error:
            infra_exclusions.append(result.infra_error)
        if (unserved := sink.errors.unserved_model) is not None:
            unserved_in_a_row += 1
            unserved_cells += 1
            last_unserved = unserved
        else:
            unserved_in_a_row = 0
        async with reporting:
            if callbacks.on_result is not None:
                await callbacks.on_result(result)
            if callbacks.on_progress is not None:
                await callbacks.on_progress({"completed": done, "total": total, "current_model": model})
        # The account paying for the run refused one of this cell's calls. The cell is already
        # saved, counted and reported above; every later cell would be refused the same way, so
        # none is launched. Checked after the cell rather than before the next one so a refusal
        # on the LAST cell still ends the run ``exhausted`` instead of ``completed``. Read off the
        # sink, which answers it however the cell ended: its ledger (``adopt`` built it from what
        # the kind returned, the timeout arm from the kind's reading when its deadline struck
        # first) and the judge calls that returned.
        if (refusal := sink.account_refusal) is not None:
            log.warning(
                "Eval run %s stopping: the provider account refused a call after %d/%d results",
                run.id,
                done,
                total,
            )
            stop.exhausted(refusal)
            return
        # The provider does not serve the run's model, and the cells say so in a row: every later cell names the same
        # model and would be lost the same way, so none is launched. The run's other arms are runs of their own.
        if last_unserved is not None and unserved_in_a_row >= _UNSERVED_CIRCUIT_CELLS:
            log.warning(
                "Eval run %s stopping: the provider does not serve model %s, %d cell(s) in a row, after %d/%d results",
                run.id,
                model,
                unserved_in_a_row,
                done,
                total,
            )
            stop.model_unserved(last_unserved)
            return

    try:
        await executor.execute([partial(run_cell, k, tc) for k, tc in order], width=width)
    finally:
        faults = [*(cassettes.holes if cassettes is not None else []), *_probe_fault_entries(probe_failures)]
        if faults:
            await _record_contained_faults(host, run, faults)
        # Every cell of this holding has been written: a row left pending its trace (a rewrite a store outage
        # refused) is settled from what is stored, with no call.
        await _settle_pending_claims(host, run, template, through_epoch=lease_epoch)

    def stop_records(reached_ceilings: list[_CeilingReached]) -> tuple[list[BudgetStop], CapBreach | None]:
        """The typed record of each ceiling reached, read now that every cell has ended and is recorded, and the cost
        cap's own reading of what landed (``None`` when no cost ceiling is among them, or the gate gives none)."""
        # Every cell has ended and is recorded: what landed now is what the in-flight cells added.
        cost_now = next(
            (landed_reading(float(reached.ceiling)) for reached in reached_ceilings if reached.currency == "cost_usd"),
            None,
        )
        records = []
        for reached in reached_ceilings:
            if reached.currency == "cost_usd":
                # The cap's own reading; the figure from the stop stands in only should the gate give none.
                landed_final = cost_now.accumulated_usd if cost_now is not None else reached.landed_at_stop
                unpriced = cost_now.unpriced_results if cost_now is not None else reached.unpriced_results
            else:
                landed_final = options.metered_calls.landed_calls if options.metered_calls is not None else 0
                unpriced = 0
            # The first hold the cap refused rides its own record, as the cells it left unjudged do.
            records.append(
                BudgetStop(
                    currency=reached.currency,
                    ceiling=reached.ceiling,
                    landed_at_stop=reached.landed_at_stop,
                    landed_final=landed_final,
                    cells_in_flight=reached.cells_in_flight,
                    cells_not_started=len(order) - cells_started,
                    cells_not_judged=cells_not_judged if reached.currency == "cost_usd" else 0,
                    unpriced_results=unpriced,
                    refusal=first_refusal if reached.currency == "cost_usd" else None,
                )
            )
        return records, cost_now

    priced = [summary.cost_usd for summary in summaries if summary.cost_usd is not None]
    # What each priced cell's dropped sends may have billed counts too, as the cap counted it as the cells landed.
    accumulated_usd = sum(priced) + sum(
        summary.maybe_billed_usd for summary in summaries if summary.cost_usd is not None
    )
    unpriced_results = len(summaries) - len(priced)
    # The cost cap's record of the cells whose judging it set aside, when the account's refusal or the model's
    # provider stopped the run first: the cap reached its own stop beside it, and its count is kept on the run.
    set_aside_stops = stop_records([judging_stop])[0] if judging_stop is not None and not stop.ceilings else []
    if stop.refusal is not None:
        raise AccountExhaustedError(
            done,
            total,
            accumulated_usd=accumulated_usd,
            unpriced_results=unpriced_results,
            detail=stop.refusal,
            stops=set_aside_stops,
        )
    # Stopped by the circuit, or the matrix ran out holding a cell its model was not served for: either way the run
    # stops resumable, naming the model, so a take-up once the model is served runs those cells, rather than ending
    # completed with them, or failing as a run that measured nothing.
    # A ceiling that stopped the run keeps its record whatever else the run met: its stop line, what landed and the
    # cells it kept from starting or from being judged. Cells the model was not served for beside it are named on the
    # budget stop, and a take-up runs them again as it runs any such cell, the run being resumable either way.
    unserved_detail = stop.unserved or (last_unserved if not stop.ceilings else None)
    if unserved_detail is not None:
        raise ModelUnservedError(
            done,
            total,
            model=model,
            accumulated_usd=accumulated_usd,
            unpriced_results=unpriced_results,
            detail=unserved_detail,
            stops=set_aside_stops,
        )
    if stop.ceilings:
        reached_ceilings = list(stop.ceilings)
        if judging_stop is not None and not any(reached.currency == "cost_usd" for reached in reached_ceilings):
            # Another ceiling stopped the run first; the cells the cost cap set aside are still its to state.
            reached_ceilings.append(judging_stop)
        records, cost_now = stop_records(reached_ceilings)
        error = BudgetStoppedError(
            done,
            total,
            cost_now if any(r.currency == "cost_usd" for r in records) else None,
            stops=records,
            unserved=(model, unserved_cells, last_unserved) if last_unserved is not None else None,
        )
        log.warning("Eval run %s stopped by its ceiling: %s", run.id, error)
        raise error

    # Every cell was excluded by an apparatus fault: the rig never worked, so the run measured
    # nothing at all. Ending it ``completed`` would publish a run with no measurement as a
    # finished one; it fails instead, naming the faults, because an operator has to repair the
    # rig — re-capture a corpus, fix a seam — before any relaunch can measure. A run where SOME
    # cells measured completes, and its completeness record counts the ones the rig excluded.
    if total and len(apparatus_failures) == total:
        raise EveryCellApparatusFailedError(total, faults=apparatus_failures)
    # Every cell was excluded for a fault the harness recorded on it, not all of them the rig's: most often a provider
    # that declined every call (a rate limit or overload that lasted the run, or an OpenRouter model no allowed
    # provider serves). Measured nothing all the same, so it fails as the rig's case does, quoting the cells' errors
    # (the status and the provider's own message), rather than completing with a page that says to rerun.
    if total and len(infra_exclusions) == total:
        raise NothingMeasuredError(total, errors=infra_exclusions)
    if draining() and cells_started < len(order):
        # Asked to start no further cell: the cells that were running have finished and are recorded, and the run
        # ends as a cancelled one does, its unstarted cells left for a take-up or a continuation.
        log.warning(
            "Eval run %s stopped starting cells: %d/%d results recorded, %d cell(s) left unstarted",
            run.id,
            done,
            total,
            len(order) - cells_started,
        )
        raise asyncio.CancelledError(f"stopped starting cells after {done}/{total} results; the running cells finished")

    return summaries


__all__ = [
    "DEFAULT_CELL_TIMEOUT_S",
    "DEFAULT_JUDGE_CONCURRENCY",
    "CellContext",
    "CellOutcome",
    "EveryCellApparatusFailedError",
    "GoalCheckUnevaluable",
    "JudgeCallUnserved",
    "NOTHING_MEASURED_FAULT",
    "NothingMeasuredError",
    "KindFactory",
    "RunCallbacks",
    "RunnerOptions",
    "assert_preconditions",
    "build_judge_context",
    "cell_execution_order",
    "evaluate_goal_state",
    "execute_run",
    "fold_metered_cell",
    "grade_goal_checks",
    "judge_dims",
    "metered_cell_tally",
    "precondition_failure_text",
    "run_one_result",
]
