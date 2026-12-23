"""Async job system for eval operations.

Manages background asyncio tasks with progress tracking and concurrency
control. One persistence path: ``start_group`` runs evals (one run per arm), with
state in the database as ``EvalRun`` documents and ``progress`` written to the run's
``progress`` field.

There was a second — ``start_generation_job``, an in-memory path with a
terminal-status TTL, for template generation and bootstrap. Its callers were
an earlier eval surface, since retired, and it outlived them with no
production caller at all. Removed rather than kept as an
extension point: a generation path built against the current template shape
would not resemble that one, since the shape it generated no longer exists.

``start_task`` is the one other kind of job, and it has no persistence path here at all: it runs
work that already writes its OWN durable record (an analysis generation writes an
``EvalAnalysisAttempt`` however it ends), so the manager gives it only what a background job needs
from a process — tracking, a timeout, and cancellation at shutdown — and never a status of its own.

**Every job's work runs marked as a job's** (:func:`~threetears.evals.kernel.job_context.job_running`): a run's work
and a task's alike, so a completion request made in it reads as a job's (:func:`~threetears.evals.kernel.job_context.running_job`),
and one made in the call that started it does not — which the jobs conformance kit holds every action to.

**Every job's record carries its lease** (:mod:`threetears.evals.kernel.job_leases`), held through the manager's
:class:`~threetears.evals.kernel.job_leases.JobLeases`: a run's from its first save to its terminal write, a task's
record from its start to its end. Which process runs a job is the record's answer, never this manager's memory,
so a process that did not start a job reads it as the one that did.
"""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Mapping, Sequence
from concurrent.futures import Executor
from contextlib import asynccontextmanager, contextmanager
from types import MappingProxyType
from typing import Any, Literal, Protocol, TypeVar

from threetears.evals.kernel.numbers import round_half_even
from threetears.evals.kernel.errors import AdmissionRefusedError, ConflictError, JobFenced, StorageError
from threetears.evals.schema.models import (
    TERMINAL_RUN_STATUSES,
    BudgetStop,
    EvalRun,
    KnownExhaustedBecause,
    KnownFailedBecause,
)
from threetears.evals.kernel.scoring import summarize_completeness
from threetears.evals.kernel.storage import JobStore
from threetears.evals.kernel.offload import run_blocking, wait_through_cancellation
from threetears.evals.kernel.job_context import job_running
from threetears.evals.kernel.job_timeout import EvalJobTimeout, JobTimeoutFactory, default_job_timeout
from threetears.evals.kernel.job_leases import RUN_JOB, JobLeases, LeasedJobKind
from threetears.evals.run.run_document import update_eval_run
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.run.budget import AccountExhaustedError, BudgetStoppedError, ModelUnservedError
from threetears.evals.run.runner import NothingMeasuredError

log = get_logger(__name__)

# The CODE default only. A host with its own configured cap passes it at construction. This
# constant exists so a manager built without an explicit cap (tests, the docstring example
# above) still gets a bounded value rather than an unbounded one; a host that ships its own
# default pins the two equal in its own tests.
MAX_CONCURRENT_JOBS = 2
# The manager's budget for a launch-group member that carries no timeout of its own. A launched run
# always carries one sized to its matrix (``adaptive_job_timeout_s``), so this binds only a caller that
# passes ``None``, and a manager built without an explicit ``job_timeout_s``.
DEFAULT_JOB_TIMEOUT_S = 3600  # 1 hour
# How long :meth:`EvalJobManager.shutdown` waits for cancelled jobs to write their terminal status.
# A host with its own configured value passes it; this is the default for a caller that does not.
SHUTDOWN_SETTLE_TIMEOUT_S = 5.0

# Adaptive eval-job timeout. Eval cells run SEQUENTIALLY — one `await` per
# cell over the run's whole matrix, in the shuffled order ``runner.cell_execution_order``
# derives (it was a nested k×model×test_case loop when this was written; the nesting now
# only BUILDS the cell list, which is then shuffled, so the execution order is no longer
# nested. The arithmetic below is untouched by that: it depends on N being the full matrix and
# is an upper bound on a run whose cells are serial; a run executing its cells concurrently
# finishes inside it, and is held to the same bound rather than one that assumes its width)
# — each bounded by ``RunnerOptions.cell_timeout_s``
# (600s — already covers candidate turn + delivery drain + judging). So a job's
# worst-case wall-clock is ``N × cell_timeout_s``; a fixed 3600s backstop falls
# below that at N>6 and guillotines cells that are each within budget (a large
# matrix is cut off before its last cells run). We size the job budget to the matrix instead:
# ``clamp(N × per_result_s × margin, floor, cap)``. ``per_result_s`` is the
# caller's real ``cell_timeout_s`` (single source of truth — passed in, never a
# duplicated constant).
JOB_TIMEOUT_SAFETY_MARGIN = 1.1  # per-cell loop overhead (storage save, broadcast) + scheduling jitter
JOB_TIMEOUT_FLOOR_S = 600.0  # a job always gets at least one cell's worth
JOB_TIMEOUT_CAP_S = 28800.0  # 8h (~43 cells @ 600s) — backstop against a fat-fingered/unbounded matrix


def adaptive_job_timeout_s(
    n_results: int,
    per_result_s: float,
    *,
    margin: float = JOB_TIMEOUT_SAFETY_MARGIN,
    floor_s: float = JOB_TIMEOUT_FLOOR_S,
    cap_s: float = JOB_TIMEOUT_CAP_S,
) -> float:
    """Size an eval job's wall-clock budget to its matrix.

    Because cells run sequentially and each is independently capped at
    ``per_result_s``, the job's legitimate worst case is ``n_results ×
    per_result_s`` plus small loop overhead (the ``margin``). Clamped to
    ``[floor_s, cap_s]`` so a single-cell run still gets a floor and a
    pathological matrix can't request an unbounded budget.

    :param n_results: Total cells in the run — ``len(test_cases) × len(models) × k_runs``.
    :param per_result_s: Per-cell wall-clock ceiling (the runner's ``cell_timeout_s``).
    :param margin: Multiplier for per-cell loop overhead and scheduling jitter.
    :param floor_s: Minimum budget, regardless of matrix size.
    :param cap_s: Absolute maximum budget, regardless of matrix size.
    :return: The job timeout in seconds, within ``[floor_s, cap_s]``.
    """
    raw = n_results * per_result_s * margin
    return max(floor_s, min(cap_s, raw))


#: The progress callback a job's work reports through: async, handed a dict.
ProgressFn = Callable[[dict[str, Any]], Awaitable[None]]
#: A job's work: an async function handed its progress callback.
WorkFn = Callable[[ProgressFn], Awaitable[None]]


class RunEndHook(Protocol):
    """What a host hands the job manager to hear that a run's terminal status was recorded.

    Called once per run, after the terminal write landed and outside the run's concurrency slot, with
    the status the store now holds — never for a write the store declined (the run was already terminal)
    or refused, since then no new terminal status was recorded. It runs inside the run's job task, so
    :meth:`EvalJobManager.wait_for` returns after it has. It cannot change how the run ended: whatever it
    raises is logged and dropped. :class:`~threetears.evals.ops.RegressionWatch` is the engine's one
    hook, and checks a completed run's measures against its contestant's history.
    """

    async def __call__(self, run_id: str, scope_id: str, status: str) -> None:
        """Hear that ``run_id`` reached ``status``.

        :param run_id: The run.
        :param scope_id: Its scope.
        :param status: The terminal status recorded.
        """
        ...  # pragma: no cover — protocol


_T = TypeVar("_T")


async def _finish_even_if_cancelled(write: Coroutine[Any, Any, _T]) -> _T:
    """Await a storage write to its end, absorbing cancellations aimed at the waiter.

    A terminal status write used to be uninterruptible for free: it was a
    synchronous call on the event loop, so nothing else — ``shutdown``'s
    ``task.cancel()`` included — could run between its first statement and its
    last. Moving the round-trip to a worker thread makes it an await point, and
    an await point inside a job that is already unwinding from one cancel is
    exactly where a second one lands: ``cancel_job`` followed by ``shutdown``
    cancels the same task twice, and the second cancel is delivered to whatever
    the ``except asyncio.CancelledError`` branch is waiting on.

    What that costs, precisely: the worker is usually already running, so the
    write itself normally lands, but its *outcome is never read* — the refusal
    branch that warns about a run left reading ``running`` never runs, and
    neither does the terminal broadcast, so every live reader keeps showing a
    run that has ended. And when the executor has not yet started the call, the
    cancel reaches the pending work item and the write is lost outright,
    reclaimed later as *abandoned*: the mislabel
    :meth:`EvalJobManager._set_status` already warns about for a refused write,
    reached by a different road.

    So a terminal write is shielded and re-awaited until it finishes. Only the
    caller's own cancels are absorbed; a cancellation of the write itself still
    propagates. The caller re-raises its own ``CancelledError`` afterwards, so
    the job still ends cancelled — it just ends with its status recorded.

    Non-terminal writes deliberately do not use this. A cancel that lands on the
    ``running`` flip falls through to the cancel branch, which writes a terminal
    status over it anyway, and a dropped progress tick is superseded by the next
    cell's — both already stated where they are written.

    :param write: The coroutine performing the write.
    :return: Whatever ``write`` returns.
    :raises asyncio.CancelledError: If ``write`` itself is cancelled. A cancel aimed at the
        CALLER is absorbed, including when the write has already finished — the
        distinction is whether the write task is cancelled, not whether it is done.
    :raises Exception: Whatever ``write`` raises. A genuine storage failure propagates to the
        caller rather than being masked as a cancellation.
    """
    task = asyncio.ensure_future(write)
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # ``cancelled()``, never ``done()``: a task that COMPLETED is also done, and
            # re-raising there throws away a result that is sitting right there. That
            # interleaving is reachable — the write finishes and schedules this shield's
            # future, the caller is cancelled before it resumes, and the cancel is
            # delivered at the next step into a wait on an already-done future.
            if task.cancelled():
                raise


class _GroupSlot:
    """One concurrency slot a launch group holds from its first member's start to its last member's end.

    The arms of one campaign launch are interleaved by default, which absorbs a provider's bad minute
    across every arm and needs them to run together. Admitting them one semaphore slot
    each would park all but ``max_concurrent`` of them, so the group takes ONE slot and every member
    runs inside it. The slot is released when every member has ended, including a member cancelled
    before it started — which is why release is counted on :meth:`leave`, called when each member's
    task is done, and not on leaving the ``async with``.

    **A group measuring latency holds the whole manager, and its members take turns.** Side by side,
    two arms contend for one provider and one box, and every latency they record is read under that
    contention — stamped ``concurrent`` and kept out of every comparison. So a group whose launch
    declared latency under test (``exclusive``) takes every slot, so no other run executes beside it,
    and runs its members one at a time, in the order they were added. It gives up the drift balance of
    arms measured side by side for latency read with nothing beside it; each run still shuffles its
    own cells.

    **A group whose arms run one after another takes turns too** (``in_turn``, a launch's ``sequential``
    schedule): its members run one at a time in the order added, in its one slot.
    """

    def __init__(
        self,
        semaphore: asyncio.Semaphore,
        members: int,
        *,
        weight: int = 1,
        exclusive_turn: asyncio.Lock | None = None,
        in_turn: bool = False,
    ) -> None:
        """Bind the group to the manager's semaphore.

        :param semaphore: The manager's concurrency semaphore.
        :param members: How many jobs the group holds; each must call :meth:`leave` exactly once.
        :param weight: How many of the semaphore's slots the group takes: 1, or every slot for a group
            measuring latency.
        :param exclusive_turn: The manager's lock that a group taking every slot acquires them under, so two
            such groups never each hold part of the semaphore waiting for the rest; given exactly
            when the group takes every slot, whose members then run one at a time.
        :param in_turn: Run the members one at a time, in the order added, whether or not the group takes every slot.
        """
        self._semaphore = semaphore
        self._remaining = members
        self._weight = weight
        self._exclusive_turn = exclusive_turn
        self._held = False
        self._acquiring = asyncio.Lock()
        # Members of a group measuring latency, or running its arms one after another, run one at a time; the lock
        # is FIFO, so in the order added.
        self._member_turn = asyncio.Lock() if exclusive_turn is not None or in_turn else None

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        """Enter the group's slot, acquiring it for the group if no member has yet — and, for a group
        whose members take turns, wait for this member's turn."""
        async with self._acquiring:
            if not self._held:
                if self._exclusive_turn is None:
                    await self._semaphore.acquire()
                else:
                    async with self._exclusive_turn:
                        for _ in range(self._weight):
                            await self._semaphore.acquire()
                self._held = True
        if self._member_turn is None:
            yield
            return
        async with self._member_turn:
            yield

    def leave(self) -> None:
        """Record one member's end; the last one out releases the slot."""
        self._remaining -= 1
        if self._remaining == 0 and self._held:
            self._held = False
            for _ in range(self._weight):
                self._semaphore.release()


def _tell_member_end(on_member_end: Callable[[str], None], run_id: str, _task: asyncio.Task[None] | None) -> None:
    """Tell a group's caller one member's task is done; what the hook raises is logged, never the task's."""
    try:
        on_member_end(run_id)
    # prawduct:ok-broad-except — a done callback: a raising hook would surface only on the loop's handler, unnamed
    except Exception as raised:
        # NOSILENT: logged with the run; the hook is the launch's bookkeeping, and the run's record is already its own.
        contain(raised, log=log, what=f"eval.start_group run={run_id}: the member-end hook raised", level="error")


class AdmissionTicket:
    """Room a launch has reserved for runs it has not yet handed to the manager.

    Counted as admitted from the moment it is issued, so a launch preparing its arms — which
    awaits snapshots, generation and storage for seconds or minutes — holds its place against
    every launch that arrives meanwhile. Without that, two launches could each pass the check
    and then both start, which is the unbounded queue the check exists to refuse.

    Released when the launch either starts its runs (they are then counted as live tasks) or
    abandons them. A caller admitted for several launches hands each its share with :meth:`split`.
    """

    def __init__(self, manager: EvalJobManager, runs: int) -> None:
        """Bind the ticket to the manager whose reservation count it holds a share of.

        :param manager: The manager that issued it.
        :param runs: How many runs it reserves.
        """
        self._manager = manager
        self._held = runs

    @property
    def held(self) -> int:
        """Runs this ticket still reserves."""
        return self._held

    def split(self, runs: int) -> AdmissionTicket:
        """Move ``runs`` of this reservation onto a ticket of their own, admitting nothing new.

        For a caller admitted for several launches at once: each launch takes its share without
        asking the manager for room, so a launch that arrived after the caller cannot take the room
        the caller was already given, and the caller's later launches cannot be refused part-way.

        :param runs: How many runs the new ticket reserves.
        :return: A ticket holding ``runs`` of this one's reservation.
        :raises ValueError: This ticket holds fewer than ``runs`` — the caller admitted less than it
            is now starting, which no caller input can cause.
        """
        if runs > self._held:
            raise ValueError(f"cannot split {runs} run(s) off an admission holding {self._held}")
        self._held -= runs
        return AdmissionTicket(self._manager, runs)

    def release(self) -> None:
        """Hand back whatever this ticket still reserves. Idempotent, so a ``finally`` may always call it."""
        self._manager.release_reservation(self._held)
        self._held = 0


class EvalJobManager:
    """Manages background async eval jobs.

    ``start_group`` runs evals (one run per arm), each saved before its task starts;
    state lives in the database, and one task pool and one concurrency
    semaphore serve them. ``start_task`` runs detached work that records its own
    ending (an analysis generation), outside that semaphore and outside run admission.

    **A launching host does not build one.** :class:`~threetears.evals.run.launch.LaunchHost` builds
    its job manager over its ``EvalHost``'s storage and executor, so the store a run's status is
    written to is the store its results are; the shape below is the manager on its own.

    Usage — the wired shape, because it is the one production uses and the one
    ``test_every_non_test_eval_job_manager_site_wires_a_timeout_factory`` requires. The
    ``job_timeout_factory`` argument does have a default (:func:`default_job_timeout`, plain
    ``asyncio.timeout``), and a host with no timeout layer of its own is meant to take it;
    a host that has one would, by leaving it off, lose the operation budget, the ERROR
    telemetry and the attribution with nothing going red at runtime::

        mgr = EvalJobManager(storage, job_timeout_factory=host_job_timeout, blocking_executor=host_io_pool)
        run = assembled  # an EvalRun, as launch_run assembles it

        async def work(progress):
            for i in range(10):
                await do_some_work(i)
                await progress({"completed": i + 1, "total": 10})

        await mgr.start_group([(run, work, None)])
    """

    def __init__(
        self,
        storage: JobStore,
        max_concurrent: int = MAX_CONCURRENT_JOBS,
        on_progress: Callable[[str, dict[str, Any]], None] | None = None,
        job_timeout_s: float = DEFAULT_JOB_TIMEOUT_S,
        *,
        job_timeout_factory: JobTimeoutFactory | None = None,
        blocking_executor: Executor | None = None,
        on_run_end: RunEndHook | None = None,
        leases: JobLeases | None = None,
    ):
        """Wire the job manager to storage and configure concurrency.

        A run's ending (``completed_at``) is stamped on the storage's clock
        (:attr:`~threetears.evals.kernel.EvalStorage.clock`), the one its launch stamped its start with, so the manager
        takes no clock of its own.

        :param storage: The run document store this manager persists ``EvalRun``
            progress and status through — the two conditional-write
            primitives — and whose clock stamps a run's ending.
        :param max_concurrent: Cap on simultaneously running jobs (semaphore-gated).
        :param on_progress: Optional ``(job_id, progress_dict)`` callback fired
            on every progress update — typically wired to a WebSocket
            broadcast.
        :param job_timeout_s: The wall-clock budget, in seconds, for a launch-group
            member that carries none of its own; a job that exceeds its
            budget is cancelled and recorded ``budget_stopped``, its reason
            naming the clock.
        :param job_timeout_factory: Builds the context manager each job runs
            inside, called with that job's resolved budget. Defaults to
            :func:`default_job_timeout`, which is asyncio and nothing else;
            a host with its own timeout machinery injects a factory built
            on it, and :class:`JobTimeoutFactory` states what that factory
            owes the manager. Keyword-only so a construction site names it,
            which is what
            ``tests/test_construction_site_wiring.py`` checks
            for on every non-test site.
        :param blocking_executor: Where the manager's storage round-trips run — the
            run saves a launch starts with, and every status and progress
            write. ``None`` is the loop's default executor. A host whose
            default executor serves something that must not queue behind
            eval traffic (a liveness probe, say) passes a pool of its
            own; the same construction-site gate requires every non-test
            site to name one.
        :param on_run_end: Told each run's recorded terminal status (:class:`RunEndHook`), or
            ``None`` for nobody. What it raises is logged and never changes the run.
        :param leases: The process's job leases (:class:`~threetears.evals.kernel.job_leases.JobLeases`), over the
            store the runs are saved to: every run is saved carrying a lease and renewed while its job
            lives, a cancel asked of it on its record from any process reaches it, and a shutdown writes
            it lost. ``None`` saves runs with no lease, which every reader of the job contract
            (:func:`~threetears.evals.ops.job_poll`) reads as lost — for a harness that reads its runs
            through this manager alone (:meth:`wait_for`), never a host serving the job contract;
            the construction-site gate requires every non-test site to name it.
        """
        self._storage = storage
        self._max_concurrent = max_concurrent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        # Held while a group measuring latency takes every slot — see :class:`_GroupSlot`.
        self._exclusive_turn = asyncio.Lock()
        # Every map and set below is keyed by an in-flight job (bounded by the slots and the launches in flight: tens),
        # so each is a frozen value rebuilt whole on each change: a reader across an await never sees one move.
        self._tasks: Mapping[str, asyncio.Task[None]] = MappingProxyType({})
        self._on_progress = on_progress
        self._job_timeout_s = job_timeout_s
        self._job_timeout_factory: JobTimeoutFactory = job_timeout_factory or default_job_timeout
        self._blocking_executor = blocking_executor
        self._on_run_end = on_run_end
        self._leases = leases
        # The terminal status each in-flight run's write actually recorded, keyed by run id: set by
        # _set_status when a terminal write lands, read once by _run_job as the job ends, so the
        # hook hears the stored status and only one that was stored.
        self._recorded_end: Mapping[str, str] = MappingProxyType({})
        # Operator-supplied cancellation reasons keyed by job id. Written by
        # cancel_job, consumed (popped) by the job's own CancelledError
        # boundary — the only frame that can attach the reason to the
        # terminal status write.
        self._cancel_reasons: Mapping[str, str] = MappingProxyType({})
        #: How each run asks its work to start no further cell (``RunnerOptions.stop_starting``), by run id, as the
        #: group that started it handed it over: what a first cancel of the run does (:meth:`cancel_job`).
        self._drains: Mapping[str, Callable[[], object]] = MappingProxyType({})
        #: The jobs, runs and tasks alike, whose first cancel has been asked: a further cancel cuts.
        self._asked: frozenset[str] = frozenset()
        #: By job, every cancel request on its record already counted (its ``cancel_requested_at``), whichever saw it
        #: first: the operator's ``job_cancel`` that wrote it, or the lease that found it. Each request is one cancel.
        self._requests_seen: Mapping[str, frozenset[str]] = MappingProxyType({})
        # Whether each in-flight run's work function has started, keyed by run id.
        # Set False when the job is admitted and True immediately before the work
        # function is awaited, so a terminal status write can tell "this run never
        # got going" from "this run ran and its own record is the authority" —
        # see _set_status, which derives the empty-matrix stamp from this rather
        # than taking it from each except-branch.
        self._work_ran: Mapping[str, bool] = MappingProxyType({})
        # Runs inside a concurrency slot right now, as against queued for one. A launch group's
        # members share one slot and execute side by side inside it, so each member counts.
        self._executing: frozenset[str] = frozenset()
        # Runs admitted by a launch that has not yet handed them over — see AdmissionTicket.
        self._reserved = 0
        # Detached tasks (start_task), kept apart from ``_tasks`` because everything that reads
        # ``_tasks`` means RUNS: admission counts it against the run limit and a run with no live
        # task there is repaired as abandoned. ``_task_keys`` holds each live task's exclusivity key.
        self._detached: Mapping[str, asyncio.Task[None]] = MappingProxyType({})
        self._task_keys: Mapping[str, str] = MappingProxyType({})
        # Exclusivity keys held by work running in its CALLER's frame rather than as a task (see
        # hold), keyed by holder id. Read beside ``_task_keys`` wherever a key's holders are asked for.
        self._held_keys: Mapping[str, str] = MappingProxyType({})
        # Releases of what a task's work was handed, for a task that ended before its work began (start_task's
        # ``discard``): held so none is collected while it runs.
        self._discarding: frozenset[asyncio.Future[None]] = frozenset()

    def _safe_broadcast(self, job_id: str, payload: dict[str, Any]) -> None:
        """Invoke ``self._on_progress`` defensively.

        The broadcast callback is best-effort — failures must be logged
        but never propagate, otherwise a raising broadcast would escape
        the status-set path and be re-caught by the top-level job
        boundary as a job failure (corrupting successful job state).
        """
        if self._on_progress is None:
            return
        try:
            self._on_progress(job_id, payload)
        except Exception as unbroadcast:  # prawduct:ok-broad-except — best-effort broadcast must not corrupt job state
            # NOSILENT: the broadcast tells live readers what the record already says, and its failure is the
            # host's channel breaking, not the job — an error_details entry would count it as one of the run's faults.
            contain(
                unbroadcast,
                log=log,
                what=f"on_progress broadcast failed for job {job_id} payload={payload}",
                level="error",
            )

    @property
    def leases(self) -> JobLeases | None:
        """The process's job leases, or ``None`` for a manager whose runs carry none."""
        return self._leases

    @property
    def job_timeout_factory(self) -> JobTimeoutFactory:
        """What bounds each job's work: the host's factory, or :func:`default_job_timeout`.

        For work that bounds itself rather than being bounded by :meth:`start_task` — a job whose record must say
        it timed out, which only the work's own frame can write (:func:`~threetears.evals.run.job_work.start_job_work`).
        """
        return self._job_timeout_factory

    @property
    def active_count(self) -> int:
        """Runs whose task is not done: queued for a concurrency slot or executing in one.

        This is queue depth plus contention, which is what admission bounds. It is NOT how many
        runs are executing: under a cap of one, a run executing alone with two queued behind it
        reads 3 here. A measurement condition reads :attr:`executing_count`.
        """
        return sum(1 for t in self._tasks.values() if not t.done())

    @property
    def executing_count(self) -> int:
        """Runs executing right now: inside a concurrency slot, never queued for one.

        What the ``execution_mode`` covariate's probe reads. A run waiting at the semaphore makes
        no provider calls and contends with nothing, so counting it, as :attr:`active_count` does,
        stamped a deliberately serial baseline ``concurrent`` whenever another run was queued
        behind it. A launch group's members execute side by side inside their one shared slot, so
        each member counts: two arms of one launch are concurrent with each other.
        """
        return len(self._executing)

    @property
    def admitted_count(self) -> int:
        """Runs admitted and unfinished: live tasks, pending or running, plus launches' reservations."""
        return self.active_count + self._reserved

    def admit(self, runs: int, *, limit: int, limit_name: str) -> AdmissionTicket:
        """Reserve room for ``runs`` more runs, or refuse if that would pass ``limit``.

        The semaphore bounds how many launch groups RUN at once, and nothing else bounded how
        many were admitted: every run became a task the moment its launch started it, so a burst
        of launches queued without limit behind the semaphore, each holding its prepared
        snapshot, clients and closures in this process. This is that bound, and it refuses rather
        than queues — a caller told "no" can retry, while a queue is a promise this process cannot
        keep across the restart that an unbounded one invites.

        Synchronous and without an await, so the check and the reservation cannot be separated by
        another launch.

        :param runs: How many runs the launch will admit.
        :param limit: The most runs that may be admitted and unfinished at once. Passed per call,
            because the host's value is hot-reloadable.
        :param limit_name: What an operator sets to change ``limit``, for the refusal to name.
        :return: A ticket holding the reservation; release it when the runs are started or abandoned.
        :raises AdmissionRefusedError: Admitting ``runs`` would pass ``limit``.
        """
        admitted = self.admitted_count
        if admitted + runs > limit:
            raise AdmissionRefusedError(requested=runs, admitted=admitted, limit=limit, limit_name=limit_name)
        self._reserved += runs
        return AdmissionTicket(self, runs)

    def release_reservation(self, runs: int) -> None:
        """Return ``runs`` of admitted room — called by :meth:`AdmissionTicket.release`, never directly.

        The reservation count is written only here and in :meth:`admit`, so the number admission
        rests on has one owner; a ticket hands its share back through this rather than reaching
        into the count.

        :param runs: How many reserved runs to hand back; zero for a ticket already released.
        """
        self._reserved -= runs

    def is_active(self, job_id: str) -> bool:
        """Check if a job is currently tracked and not done."""
        task = self._tasks.get(job_id)
        return task is not None and not task.done()

    def get_active_job_ids(self) -> list[str]:
        """Get IDs of all active jobs."""
        return [jid for jid, t in self._tasks.items() if not t.done()]

    async def wait_for(self, job_ids: Sequence[str]) -> None:
        """Wait until every named job has ended, however it ended: a run's, or a :meth:`start_task` task's.

        The awaitable a caller that started work and must read what it recorded holds — a script, a
        CLI, a test, an operation awaited in the foreground. It returns when each job has written its
        terminal record, so the record (a run's stored ``status``, a task's own record) is the answer to
        how it went; nothing is re-raised here, because a job records its own ending and a failed run is a
        result, not an error of the wait.

        **Waiting is not owning.** Cancelling the waiter leaves the jobs running, exactly as an
        operator's view that stops polling does; a caller that owns the runs and must not leave
        them behind cancels them itself (:meth:`cancel_job`, or :meth:`shutdown`).

        A job this manager is not running returns at once: one that has ended is popped from the
        manager as it ends, and the two cases cannot be told apart here, so the run's stored status
        is the authority either way.

        :param job_ids: The runs' ids, as :meth:`start_group` returned them, or tasks' ids, as :meth:`start_task` did.
        """
        tasks = [
            task for job_id in job_ids if (task := self._tasks.get(job_id) or self._detached.get(job_id)) is not None
        ]
        if tasks:
            await asyncio.wait(tasks)

    def cancel_job(self, job_id: str, reason: str | None = None, *, request: str | None = None) -> bool:
        """Cancel a running job: the first cancel drains it, a further one cuts it.

        **The interrupt rule** (the quick path's, the engine's alike): a run started with a way to stop starting cells
        (:meth:`start_group`'s ``drains``) is asked, on its first cancel, to start no further cell; the cells it is
        running finish and are recorded, each bounded by its own deadline, and the run then ends ``cancelled``. A
        further cancel cuts at once: the cells still running are recorded cut (termination ``cancelled``), and a run
        taken up again runs them again (:func:`~threetears.evals.kernel.result_condition.runs_again`). Cutting a cell
        in flight to draw it afresh would lean a reading where a slow answer is a wrong one, so nothing cuts first. A
        run started with no way to drain is cut by its first cancel, and so is one still waiting for its slot: it has no
        cell to finish, and asked only to drain it would wait out every run ahead of it to end.

        Cancellation is request-then-converge: the task's own
        ``CancelledError`` boundary writes the terminal ``cancelled``
        status (with ``reason``, when given) as it unwinds — typically
        at its next await point, or once a drained run's cells have finished.

        :param job_id: Run id to cancel.
        :param reason: Optional operator-facing reason recorded on the terminal
            status write, always to ``EvalRun.cancellation_reason`` and never
            to ``error_details``. Every run :meth:`start_group` starts is saved
            before its task exists, so there is always a document to write it to.
        :param request: The request the caller wrote on the run's record for this cancel (its
            ``cancel_requested_at``, :func:`~threetears.evals.kernel.job_leases.request_job_cancel`), or the one the
            run's lease found there: one request is one cancel, however many ways it arrives. ``None`` for a cancel
            written nowhere.
        :return: True if cancellation was requested, False if the job
            is not found or already done.
        """
        task = self._tasks.get(job_id)
        if task is None or task.done():
            return False
        if not self._first_sight(job_id, request):
            return True
        if reason is not None:
            self._cancel_reasons = MappingProxyType({**self._cancel_reasons, job_id: reason})
        if job_id not in self._asked:
            self._asked = self._asked | {job_id}
            drain = self._drains.get(job_id)
            if drain is not None and self._work_ran.get(job_id, False):
                drain()
                return True
        task.cancel()
        return True

    def cut_job(self, job_id: str, reason: str | None = None) -> bool:
        """Cut a running job at once, whatever it was asked before: the cells it is running are recorded cut (termination
        ``cancelled``). For a holder that has ended and must leave nothing running behind it: a run fenced off its own
        record, a launch whose progress write failed, a cancel that already drained (a further interrupt), a sweep's
        arms when its budget ran out. A launch or a sweep fenced off its record is cancelled as a task, and so drains
        its runs, each of which its own lease fences and cuts within a renewal. An operator's cancel goes through
        :meth:`cancel_job`.

        :param job_id: The run.
        :param reason: Why, recorded on the run's terminal status.
        :return: True if the cut was requested, False if the job is not found or already done.
        """
        task = self._tasks.get(job_id)
        if task is None or task.done():
            return False
        if reason is not None:
            self._cancel_reasons = MappingProxyType({**self._cancel_reasons, job_id: reason})
        self._asked = self._asked | {job_id}
        task.cancel()
        return True

    def _asked_on_record(self, job_id: str, reason: str | None) -> None:
        """A cancel request on a job's record, as its lease's renewal delivers it (each request once): a cancel of the
        job, unless this process counted that request already (the ``job_cancel`` that wrote it, :meth:`_first_sight`).

        :param job_id: The run, or the task.
        :param reason: Why, as the request recorded it.
        """
        request = self._leases.delivered(job_id) if self._leases is not None else None
        if job_id in self._tasks:
            self.cancel_job(job_id, reason=reason, request=request)
        else:
            self.cancel_task(job_id, request=request)

    def _first_sight(self, job_id: str, request: str | None) -> bool:
        """Whether a cancel of ``job_id`` is one not counted yet: one written nowhere (``None``), or a request on its
        record no earlier cancel carried. Counts it.

        :param job_id: The run, or the task.
        :param request: The request's ``cancel_requested_at``, or ``None``.
        :return: Whether it is a cancel of its own.
        """
        if request is None:
            return True
        seen = self._requests_seen.get(job_id, frozenset())
        if request in seen:
            return False
        self._requests_seen = MappingProxyType({**self._requests_seen, job_id: seen | {request}})
        return True

    async def shutdown(self, timeout: float = SHUTDOWN_SETTLE_TIMEOUT_S) -> list[str]:
        """Cancel all active jobs and wait for them to settle, the whole shutdown bounded by ``timeout``.

        A cancelled job settles as it unwinds. One whose writes outlast ``timeout`` is given up on,
        logged by id and returned rather than folded into a success: runs and tasks apart, since a
        task's spend is only where its work recorded each call as it went (an analysis generation
        writes every model call to the out-of-run spend ledger).

        **Every job this process holds a lease on ends lost first** (:meth:`JobLeases.shut_down
        <threetears.evals.kernel.job_leases.JobLeases.shut_down>`), its cause the shutdown, its lease released: its
        record reads lost at once in every process, rather than ``running`` until the lease lapses. The jobs are
        cancelled once those losses are written, or once half of ``timeout`` has passed without the store taking
        them, whichever is first, so a store that hangs keeps no job spending past that; the endings the jobs write
        as they unwind are refused where the loss landed — the record has ended. So what a shutdown records of a
        run it held is the loss alone: ``cancelled``, ``completed_at`` the store's time as it shut down,
        ``cancellation_reason`` ``lost: process shut down``; nothing is broadcast for it and the run-end hook is not
        called, since no ending of the run's own was recorded. A run whose loss could not be written (logged) keeps
        its own ending as it unwinds, which is recorded and heard as any other. A lease expiry already under way is
        let finish within the same bound, the jobs unwinding meanwhile, and nothing here waits past ``timeout``.

        :param timeout: Seconds the whole shutdown may take: the losses, the expiries under way, and every cancelled
            job finishing.
        :return: The ids of the jobs still unfinished when the wait ended; empty when all settled.
        """
        deadline = time.monotonic() + timeout
        cancelled: set[asyncio.Task[None]] = set()

        def cancel_every() -> None:
            # Detached tasks are cancelled with the runs: each records its own ending as it unwinds
            # (a generation writes a `cancelled` attempt), which is the settling this waits for. Each once: a
            # second cancel would land inside the unwinding of the first, cutting its ending's write short.
            for task in [*self._tasks.values(), *self._detached.values()]:
                if not task.done() and task not in cancelled:
                    cancelled.add(task)
                    task.cancel()

        if self._leases is not None:
            try:
                ended = await self._leases.shut_down(within=timeout, then=cancel_every)
            finally:
                cancel_every()  # however the leases' shutdown ended; a task it already cancelled is not cancelled again
            if ended:
                log.info("eval.shutdown wrote %d held job(s) lost: %s", len(ended), ", ".join(ended))
        else:
            cancel_every()
        every = [*self._tasks.values(), *self._detached.values()]
        if every:
            await asyncio.wait(every, timeout=max(0.0, deadline - time.monotonic()))
        unsettled_runs = [job_id for job_id, task in self._tasks.items() if not task.done()]
        unsettled_tasks = [job_id for job_id, task in self._detached.items() if not task.done()]
        if unsettled_runs:
            log.warning(
                "eval.shutdown gave up on %d job(s) after %.1fs — a run it held a lease on was written lost "
                "before it was cancelled; one it held none on keeps a non-terminal status, which reads lost: %s",
                len(unsettled_runs),
                timeout,
                ", ".join(unsettled_runs),
            )
        if unsettled_tasks:
            log.warning(
                "eval.shutdown gave up on %d background task(s) after %.1fs — none is a run: a task whose "
                "record it held a lease on was written lost before it was cancelled; what each spent is only "
                "where its work recorded it as it went: %s",
                len(unsettled_tasks),
                timeout,
                ", ".join(unsettled_tasks),
            )
        unsettled = unsettled_runs + unsettled_tasks
        self._tasks = MappingProxyType({})
        self._detached = MappingProxyType({})
        self._task_keys = MappingProxyType({})
        return unsettled

    def start_task(
        self,
        job_id: str,
        work: Callable[[], Awaitable[None]],
        *,
        budget_s: float | None,
        key: str | None = None,
        record: tuple[LeasedJobKind[Any], str] | None = None,
        discard: Callable[[], Awaitable[None]] | None = None,
        epoch: int = 0,
    ) -> str:
        """Run ``work`` in the background under a timeout, tracked until it ends.

        For work that writes its own durable record of how it ended — the manager writes nothing,
        so a caller asking "how did it go?" reads that record, and asks the manager only "is it
        still going?" (:meth:`is_task_active`). A task is never persisted here, so one alive at a
        restart leaves no trace in the manager, and whatever its work had not yet recorded is lost
        with it.

        A task does NOT take a slot from the run semaphore: a run holds its slot for as long as its
        whole matrix takes, and short work queued behind two of them would wait hours for no reason
        of its own. Nor does it count toward run admission.

        :param job_id: The task's id; the caller's record of the work should carry the same id, so
            the two can be joined once the task is gone.
        :param work: The coroutine function to run. Whatever it raises ends the task and is logged,
            never re-raised — the work's own record is where its ending is stated; a ``record`` the work
            left unended is written lost, its cause what the work raised.
        :param budget_s: The wall-clock ceiling, entered through this manager's timeout factory. The
            caller derives it from the work's own inner ceilings. ``None`` for work that enters its own
            (:attr:`job_timeout_factory`), because how it ends when that fires is the work's to record: a
            budget firing here cancels the work, which cannot tell it from an operator's cancel.
        :param key: An exclusivity key: while a task with this key is live, starting another with
            the same key is refused. ``None`` for no exclusivity.
        :param record: The work's own record, ``(its kind, its scope)``, whose id is ``job_id``, already
            written carrying a lease from :meth:`JobLeases.grant
            <threetears.evals.kernel.job_leases.JobLeases.grant>`: held until the task ends, so a cancel asked
            of it on the record from any process cancels the task, and a lease lost stops it. ``None``
            for work with no record of its own here.
        :param discard: Releases what ``work`` was handed and would have released itself (an admission's reserved
            room, the clients a priced call was admitted on), awaited when the task ends without ``work``
            having begun — cancelled before its first step, which runs none of its body. ``None`` when
            ``work`` holds nothing it must release.
        :param epoch: The epoch of the lease ``record`` was written carrying: 0 for a job starting fresh, the next one
            for a job taken up again, which this process then holds at that epoch alone.
        :return: ``job_id``.
        :raises ConflictError: A live task already holds ``key``, or the process is shutting down, which holds no
            lease meanwhile (:meth:`JobLeases.hold <threetears.evals.kernel.job_leases.JobLeases.hold>`): no task is
            started, and ``discard`` is the caller's to await, as for any refusal here.
        :raises ValueError: ``record`` is given to a manager with no leases.
        """
        if key is not None:
            self._refuse_held(key)
        if record is not None and self._leases is None:
            raise ValueError(f"task {job_id!r} names a leased record, but this manager holds no leases")
        if record is not None and self._leases is not None:
            # Held before the task exists, so a hold refused (a shutdown under way) leaves no task running unleased.
            kind, scope_id = record
            self._leases.hold(
                kind,
                job_id,
                scope_id,
                cancel=functools.partial(self._asked_on_record, job_id),
                stop=lambda: self.cancel_task(job_id),
                epoch=epoch,
            )
        began: list[bool] = []

        async def begun() -> None:
            began.append(True)
            await work()

        task = asyncio.create_task(self._run_task(job_id, begun, budget_s), name=f"eval-task-{job_id[:8]}")
        if discard is not None:
            # On the TASK's end, not in the coroutine: a task cancelled before its first step runs none of its
            # body, so nothing in it could hand back what its work was given.
            task.add_done_callback(lambda _task: None if began else self._discard(job_id, discard))
        self._detached = MappingProxyType({**self._detached, job_id: task})
        if key is not None:
            self._task_keys = MappingProxyType({**self._task_keys, job_id: key})
        return job_id

    def _discard(self, job_id: str, discard: Callable[[], Awaitable[None]]) -> None:
        """Release what a task's work was handed, the task having ended before the work began; logged if it fails."""

        async def release() -> None:
            try:
                await discard()
            # prawduct:ok-broad-except — a release that fails is logged; the task it belonged to has already ended
            except Exception as unreleased:
                # NOSILENT: the task never began, so its work wrote no record; what failed is releasing what its
                # admission held, which is this process's resources, not the job's.
                contain(
                    unreleased,
                    log=log,
                    what=f"eval.task {job_id} ended before its work began, and releasing what it held failed",
                    level="error",
                )

        releasing = asyncio.ensure_future(release())
        self._discarding = self._discarding | {releasing}
        releasing.add_done_callback(self._discarded)

    def _discarded(self, releasing: asyncio.Future[None]) -> None:
        """Forget a release that ended (:meth:`_discard`)."""
        self._discarding = self._discarding - {releasing}

    def is_task_active(self, job_id: str) -> bool:
        """Whether a :meth:`start_task` task is tracked and not yet done."""
        task = self._detached.get(job_id)
        return task is not None and not task.done()

    def cancel_task(self, job_id: str, *, request: str | None = None) -> bool:
        """Request cancellation of a :meth:`start_task` task — request-then-converge, as :meth:`cancel_job` is.

        The task's work records its own ending as it unwinds (a generation writes a ``cancelled``
        attempt), so nothing is written here; a caller confirms the ending by reading that record.

        :param job_id: The task's id, as :meth:`start_task` returned it.
        :param request: The request on the task's record this cancel is (its ``cancel_requested_at``), as for
            :meth:`cancel_job`; ``None`` for a cancel written nowhere.
        :return: True when cancellation was requested; False when no such task is tracked or it has
            already ended.
        """
        task = self._detached.get(job_id)
        if task is None or task.done():
            return False
        if not self._first_sight(job_id, request):
            return True
        # Each cancel is the task's: a launch's work drains its runs on the first and cuts them on a further one.
        task.cancel()
        return True

    def active_task_ids(self, key: str) -> list[str]:
        """The ids of everything holding ``key`` now: live :meth:`start_task` tasks, then live :meth:`hold` holders."""
        tasks = [job_id for job_id, held in self._task_keys.items() if held == key and self.is_task_active(job_id)]
        return tasks + [holder_id for holder_id, held in self._held_keys.items() if held == key]

    @contextmanager
    def hold(self, key: str, holder_id: str) -> Iterator[None]:
        """Hold an exclusivity key for work its caller runs inline, refused exactly as :meth:`start_task` is.

        The same key space as a task's ``key``: while held, :meth:`start_task` and another
        :meth:`hold` of that key are refused, and :meth:`active_task_ids` reports ``holder_id``.
        Taken and released on the loop with no await between the check and the take, so two
        callers cannot both hold it.

        :param key: The exclusivity key.
        :param holder_id: The id the holder is reported under, as a task's ``job_id`` is.
        :yield: Nothing; the key is held for the ``with`` block and released however it ends.
        :raises ConflictError: A live task or another holder already holds ``key``.
        """
        self._refuse_held(key)
        self._held_keys = MappingProxyType({**self._held_keys, holder_id: key})
        try:
            yield
        finally:
            self._held_keys = MappingProxyType(
                {held: value for held, value in self._held_keys.items() if held != holder_id}
            )

    def _refuse_held(self, key: str) -> None:
        """Refuse a new holder of ``key`` while anything holds it — the one check :meth:`start_task` and :meth:`hold` share."""
        holders = self.active_task_ids(key)
        if holders:
            raise ConflictError(
                f"task '{holders[0]}' is already running for {key}",
                remedy="poll it with job_poll, or cancel it with job_cancel, before starting another",
            )

    async def _run_task(self, job_id: str, work: Callable[[], Awaitable[None]], budget_s: float | None) -> None:
        """Execute one detached task under its budget, if it has one; log how it ended if it did not end cleanly.

        The work records its own ending. One that raised past it — or ran out of the budget given here — leaves its
        record unended: a task holding a leased record has it written lost here, its cause what ended the task
        (:meth:`JobLeases.end_lost`), rather than left to read lost once its lease lapses with a cause saying the
        process went away. A record the work did end keeps its ending, and a task holding no record only logs.
        """
        try:
            if budget_s is None:
                with job_running(job_id):
                    await work()
            else:
                async with self._job_timeout_factory(budget_s):
                    with job_running(job_id):
                        await work()
        except asyncio.CancelledError:
            raise
        except EvalJobTimeout as timed_out:
            # NOSILENT: its record is written lost below, its cause the budget, unless its work ended it first.
            log.error(
                "Task %s timed out after %.0fs (attribution=%s)", job_id, timed_out.elapsed_s, timed_out.attribution
            )
            await self._end_task_record(
                job_id, f"its task ran out of its {round_half_even(timed_out.elapsed_s, 0)}s budget"
            )
        # prawduct:ok-broad-except — top-level task boundary: the work records its own ending; one it did not is written lost
        except Exception as broke:
            # NOSILENT: its record is written lost below, its cause this error, unless its work ended it first.
            contain(broke, log=log, what=f"Task {job_id} failed", level="error")
            await self._end_task_record(job_id, f"its task raised past its own ending: {type(broke).__name__}: {broke}")
        finally:
            # Only after the work has returned or raised: a caller reading "not active" must find
            # the work's own record already written.
            self._detached = MappingProxyType({held: value for held, value in self._detached.items() if held != job_id})
            self._task_keys = MappingProxyType(
                {held: value for held, value in self._task_keys.items() if held != job_id}
            )
            self._requests_seen = MappingProxyType(
                {held: value for held, value in self._requests_seen.items() if held != job_id}
            )
            if self._leases is not None:
                self._leases.release(job_id)
                self._leases.forget(job_id)

    async def _end_task_record(self, job_id: str, cause: str) -> None:
        """Write a failed task's record lost with ``cause`` when this process holds one; a failed write is logged."""
        if self._leases is None:
            return
        try:
            written = await self._leases.end_lost(job_id, cause)
        # prawduct:ok-broad-except — the task has already failed; this write is logged beside that failure, never raised
        except Exception as unwritten:
            contain(
                unwritten,
                log=log,
                what=(
                    f"Task {job_id}: its record could not be written lost either — it reads lost once its lease "
                    f"lapses. What ended the task: {cause}"
                ),
                level="error",
            )
            return
        if written:
            log.warning("Task %s: its record written lost: %s", job_id, cause)

    async def start_group(
        self,
        members: Sequence[tuple[EvalRun, WorkFn, float | None]],
        *,
        measure_latency: bool = False,
        in_turn: bool = False,
        on_member_end: Callable[[str], None] | None = None,
        drains: Mapping[str, Callable[[], object]] | None = None,
    ) -> list[str]:
        """Start several runs as one group: they share one concurrency slot and start together.

        Every run is saved before any task starts, so a storage refusal leaves nothing running.

        :param members: ``(run, work, job_timeout_s)`` per run; a ``None`` timeout falls back to the manager's default.
        :param measure_latency: The group's launch declared latency under test: it takes every concurrency
            slot, so no other run executes beside it, and its members run one at a time
            (:class:`_GroupSlot`). Latency-blind otherwise: one slot, members side by side.
        :param in_turn: The members run one at a time, in the order given, in the group's one slot (a launch running
            its arms one after another). Implied by ``measure_latency``.
        :param on_member_end: Told each member's run id once its task is done, however it ended — before it started
            included — so whatever its siblings wait on from it (an interleaved launch's turns) stops waiting.
        :param drains: By run id, what asks the run to start no further cell, which its first cancel calls in place of
            cutting it (:meth:`cancel_job`); a run with none is cut by its first cancel.
        :return: The run ids, in the order given.
        :raises ValueError: ``members`` is empty.
        :raises asyncio.CancelledError: The caller was cancelled while the runs were being saved; they
            were settled ``cancelled`` and none started.
        :raises ConflictError: The process began shutting down while the runs were being saved, and holds no lease
            meanwhile (:meth:`JobLeases.hold <threetears.evals.kernel.job_leases.JobLeases.hold>`): they were settled
            ``cancelled`` with that cause, and none started.
        """
        if not members:
            raise ValueError("a launch group needs at least one run")
        runs = [run for run, _, _ in members]
        # Every save, and the settling of a partial set, in ONE hop off the loop, waited for to its end
        # even through a cancel: a run saved ``pending`` with no task behind it waits for a slot
        # nothing will ever give it, and a cancel landing between two saves used to be impossible only
        # because the saves were synchronous on the loop. A launch cancelled while its runs were being
        # saved gets them settled rather than started, and then its cancellation back.
        saving = asyncio.ensure_future(run_blocking(self._blocking_executor, self._save_group, runs))
        try:
            if await wait_through_cancellation(saving):
                # A failed save has already settled what it saved; only a complete one needs settling here.
                if saving.exception() is None:
                    await _finish_even_if_cancelled(
                        run_blocking(
                            self._blocking_executor,
                            self._settle_unstarted,
                            runs,
                            "its launch was cancelled before it started",
                        )
                    )
                raise asyncio.CancelledError
            saving.result()
        finally:
            # it holds the save's error, which raises through this frame: let go, or error -> traceback -> this
            # frame -> future -> error is a cycle only a full collection frees, with every local of every frame in it
            del saving
        slot = (
            _GroupSlot(self._semaphore, len(members), weight=self._max_concurrent, exclusive_turn=self._exclusive_turn)
            if measure_latency
            else _GroupSlot(self._semaphore, len(members), in_turn=in_turn)
        )
        started: set[str] = set()
        try:
            for run, work, job_timeout_s in members:
                if self._leases is not None:
                    self._leases.hold(
                        RUN_JOB,
                        run.id,
                        run.scope_id,
                        cancel=functools.partial(self._asked_on_record, run.id),
                        stop=functools.partial(self._fence, run.id),
                        epoch=run.lease.epoch if run.lease is not None else 0,
                    )
                task = asyncio.create_task(
                    self._run_job(run.id, run.scope_id, work, job_timeout_s, slot=slot),
                    name=f"eval-{run.id[:8]}",
                )
                # Released on the TASK's end, not in the coroutine's ``finally``: a task cancelled before
                # its first step never runs its body, and its share of the slot would never come back.
                task.add_done_callback(lambda _task: slot.leave())
                if on_member_end is not None:
                    task.add_done_callback(functools.partial(_tell_member_end, on_member_end, run.id))
                self._tasks = MappingProxyType({**self._tasks, run.id: task})
                if drains is not None and run.id in drains:
                    self._drains = MappingProxyType({**self._drains, run.id: drains[run.id]})
                started.add(run.id)
        except BaseException as failed:
            if isinstance(failed, ConflictError):
                # A hold refused by a shutdown under way (JobLeases.hold): the loop awaits nothing, so it is refused
                # before any member started. Every run left without a task is settled `cancelled` with that cause,
                # rather than left `pending` for a slot nothing gives it.
                unstarted = [run for run in runs if run.id not in started]
                await _finish_even_if_cancelled(
                    run_blocking(
                        self._blocking_executor,
                        self._settle_unstarted,
                        unstarted,
                        f"its launch was refused before it started: {failed.message}",
                    )
                )
            # A member left without a task is never told ended by its task, so whatever its siblings wait on from it
            # (an interleaved launch's turns) is told here, before the failure goes on.
            if on_member_end is not None:
                for run in runs:
                    if run.id not in started:
                        _tell_member_end(on_member_end, run.id, None)
            raise
        return [run.id for run, _, _ in members]

    def _fence(self, run_id: str) -> None:
        """Stop a run this process no longer holds: cancel it, and write, broadcast and tell nothing more of it.

        Its lease's renewal found the record ended by another writer — written lost, most often — or the lease
        lapsed by this process's own count while every renewal failed. In the first case the record already
        refuses the run's writes; in the second it may not yet (no reader has written the loss, or the store's
        clock has not reached the expiry), so the refusal is made here too, by the process that knows it let go.
        The record reads ``running`` until a reader finds the lease lapsed and writes it lost, which is the answer
        every process gives.

        The let-go is the leases' (:meth:`JobLeases.let_go
        <threetears.evals.kernel.job_leases.JobLeases.let_go>`), the one rule every leased job kind's writes keep.
        A manager with no leases holds nothing to let go of: the record's own ``lost`` refuses the run's writes.

        :param run_id: The run.
        """
        if self._leases is not None:
            self._leases.let_go(run_id)
        # Cut at once, never drained: a run its process no longer holds writes nothing more, a cell's row included.
        self.cut_job(run_id)

    def _let_go_of(self, run_id: str) -> bool:
        """Whether this process let go of the run's lease, so it writes, broadcasts and tells nothing more of it."""
        return self._leases is not None and self._leases.fenced(run_id)

    def _save_group(self, runs: list[EvalRun]) -> None:
        """Save every run of a group, or settle the ones already saved and re-raise.

        The blocking half of :meth:`start_group`, whole so it takes one worker hop. Each run is saved
        carrying a lease (when the manager holds leases), so no reader ever finds one not ended and
        unleased — which reads lost.

        :param runs: The group's runs, in the order they are started.
        """
        saved: list[EvalRun] = []
        try:
            for run in runs:
                if self._leases is not None:
                    # A run taken up again was reopened under its next epoch, and is held at that epoch; any other
                    # run is new, at the first.
                    run.lease = self._leases.grant(run.lease.epoch if run.lease is not None else 0)
                self._storage.save_eval_run(run)
                saved.append(run)
        # prawduct:allow prawduct/broad-except -- cleanup-then-reraise: whatever stopped a sibling's save, the runs already saved must not be left pending
        except Exception:
            self._settle_unstarted(saved, "its launch group did not start: a sibling run could not be saved")
            raise

    def _settle_unstarted(self, runs: list[EvalRun], reason: str) -> None:
        """Save runs that were saved ``pending`` and will never start as ``cancelled``, with ``reason``.

        A run saved as ``pending`` with no task would wait for a slot nothing will ever give it.
        Each is settled on its own: one that cannot be saved is logged, and must neither stop the
        rest being settled nor replace the error that abandoned the group.

        :param runs: The runs to settle.
        :param reason: The cancellation reason each records.
        """
        for run in runs:
            # A run taken up again ends the holding its take-up opened with it, which its model derives from these.
            run.cancellation_reason = reason
            run.completed_at = self._storage.clock().isoformat()
            run.status = "cancelled"
            try:
                self._storage.save_eval_run(run)
            except ConflictError, StorageError:
                # NOSILENT: the caller re-raises what abandoned the group (a failed save, a cancel); the failed write
                # IS the run record's own, so nothing is left to carry this one, and the run, with no task, reads lost
                # once its lease lapses, or is reclaimed by the boot sweep of abandoned runs.
                log.exception(
                    "eval.start_group run=%s left pending: its cancellation (%s) could not be saved", run.id, reason
                )

    async def _run_job(
        self,
        run_id: str,
        scope_id: str,
        work: WorkFn,
        job_timeout_s: float | None = None,
        *,
        slot: _GroupSlot | None = None,
    ) -> None:
        """Execute a job with lifecycle management and timeout.

        ``job_timeout_s`` is the resolved per-job budget; ``None`` falls back to
        the manager-level default. ``slot`` is the launch group's shared slot, taken in
        place of one of the manager's own.
        """
        budget_s = job_timeout_s if job_timeout_s is not None else self._job_timeout_s
        # A job waits here for a slot, and jobs are cancellable while they wait: a
        # sweep of ten arms parks eight at the semaphore. Whether the work function
        # ever ran decides who owes the completeness record — it records its own in
        # a ``finally``, but a task that dies before that first await leaves no one
        # to, and the run would go terminal carrying nothing. This lives on the
        # manager rather than in a local so every terminal write below derives it,
        # including branches added after this was written.
        self._work_ran = MappingProxyType({**self._work_ran, run_id: False})
        try:
            async with slot.hold() if slot is not None else self._semaphore:
                # Counted as executing only while it holds the slot, and uncounted as it leaves,
                # before any terminal write outside it: a run queued behind this one may start the
                # moment the slot is released, and must not see this one as still running.
                self._executing = self._executing | {run_id}
                try:
                    await self._set_status(run_id, scope_id, "running")

                    async def progress_fn(progress: dict[str, Any]) -> None:
                        await self._update_progress(run_id, scope_id, progress)

                    async with self._job_timeout_factory(budget_s):
                        self._work_ran = MappingProxyType({**self._work_ran, run_id: True})
                        with job_running(run_id):
                            await work(progress_fn)
                    await self._set_status(run_id, scope_id, "completed")
                finally:
                    self._executing = self._executing - {run_id}

        except asyncio.CancelledError:
            # The reason goes to its own channel, not to ``error_details``: a human
            # decided to stop this, which is neither a failure nor a success, and
            # filing it beside genuine harness errors made every later triage read
            # a controlled stop as breakage.
            await self._set_status(
                run_id,
                scope_id,
                "cancelled",
                cancellation_reason=self._cancel_reasons.get(run_id),
            )
            raise
        except JobFenced as fenced:
            # A cell's write found the run's record no longer this holding's: written lost by another reader, or
            # taken up at a later epoch. The run's work stopped there, as a fenced renewal stops it, and nothing more
            # is written of it — its record answers how it ended.
            # NOSILENT: the record carries the run's ending (its loss, or the later holding's); this holding has none.
            log.warning("Job %s: %s — stopping it; nothing more is written", run_id, fenced)
            if self._leases is not None:
                self._leases.let_go(run_id)
        except BudgetStoppedError as stop:
            # Graceful mid-run cost-cap stop: already-delivered results
            # are persisted. This is an honest terminal outcome, NOT an infra
            # failure — record it as its own ``budget_stopped`` status.
            # NOSILENT: written below as the run's own ``budget_stopped`` status, the cap's reason beside it.
            log.info("Job %s stopped by per-run cost cap: %s", run_id, stop)
            # The reason goes to its own channel, not to ``error_details``, on the
            # cancel's precedent: a cap the operator configured doing what it was
            # configured to do is a designed outcome, and every run carries a cap
            # (an omitted override inherits the configured default), so filing it
            # as an error gave every capped run that bound a phantom in the count
            # operators scan for real faults.
            await self._set_status(
                run_id, scope_id, "budget_stopped", budget_stop_reason=str(stop), budget_stops=list(stop.stops) or None
            )
        except AccountExhaustedError as exhausted:
            # The provider account paying for the run refused a call — out of credit, or
            # the key refused. Delivered results are persisted, the refused cell's
            # included, and the loop launched nothing after it. Its own status, never ``failed``:
            # the harness did not break and the candidate did not fail, so neither the harness
            # triage that reads ``failed`` nor any quality view should see this run as theirs.
            #
            # The reason goes to ``error_details``, NOT to a channel of its own as the two designed
            # stops do: nobody configured the account to run dry, and an operator has to act on it
            # (top up, raise the key's limit) before another launch can measure anything. The
            # message carries the spend the run had already incurred.
            # The cost cap's record rides beside it when the cap set a running cell's judging aside after the
            # refusal, so the cells it left unjudged are counted on the run however it stopped.
            # NOSILENT: written below as the run's ``exhausted`` status, the refusal in its error_details.
            log.warning("Job %s stopped: %s", run_id, exhausted)
            await self._set_status(
                run_id,
                scope_id,
                "exhausted",
                error=str(exhausted),
                budget_stops=list(exhausted.stops) or None,
                exhausted_because="account_refused",
            )
        except ModelUnservedError as unserved:
            # The provider does not serve the model the run's candidate names: every call naming it meets the same
            # answer. Delivered results are persisted, the unserved cells among them, each lost to the test setup and
            # never judged. The account's status, for the account's reasons: neither the harness nor the candidate
            # failed, and the run is resumable once the model is served. ``exhausted_because`` tells the two apart,
            # and ``error_details`` names the model and quotes the provider, since an operator has to act on it.
            # NOSILENT: written below as the run's ``exhausted`` status, the model and the provider's words in its
            # error_details.
            log.warning("Job %s stopped: %s", run_id, unserved)
            await self._set_status(
                run_id,
                scope_id,
                "exhausted",
                error=str(unserved),
                budget_stops=list(unserved.stops) or None,
                exhausted_because="model_unserved",
            )
        except EvalJobTimeout as timed_out:
            # A designed stop, on the cost cap's terms: the budget is sized to the run's matrix
            # (``adaptive_job_timeout_s``, clamped to a cap an operator sets), and when it binds the
            # run measured what it could inside a bound someone chose. Filed as ``failed`` it read as
            # a broken rig, and its partial matrix was easy to discard as noise. So it takes the same
            # status and channel as the cost cap — ``budget_stopped``, with the reason naming the
            # clock — and ``error_details`` stays the count of faults. Completeness is recorded as
            # for any stop: the work function's ``finally`` writes the loop's tally as the timeout
            # unwinds it, and ``_set_status`` stamps an empty matrix when the work never started.
            #
            # Keyed `attribution=` and not `inner_op=`, which is what every other timeout line in
            # this app emits. The value here is "the innermost operation the host's timeout
            # layer could name, falling back to the operation that fired" — those emitters'
            # `inner_op` is empty in exactly the case this one reads `eval_job`, so borrowing the
            # key would answer their grep with a value none of them can produce. Nothing is lost:
            # a host whose layer logs its own breach line has already emitted one.
            # NOSILENT: written below as the run's ``budget_stopped`` status, the reason naming the clock.
            log.warning(
                "Job %s timed out: its wall-clock budget stopped it after %.0fs (attribution=%s)",
                run_id,
                timed_out.elapsed_s,
                timed_out.attribution,
            )
            await self._set_status(run_id, scope_id, "budget_stopped", budget_stop_reason=timed_out.stop_reason)
        except NothingMeasuredError as nothing:
            # Every cell was excluded for a fault the harness recorded on it, so the run measured nothing. It fails,
            # its reason in ``error_details`` as any failure's is, and its kind on ``failed_because``, which a sweep
            # reads to go on past this arm and a page reads to say nothing was measured.
            # NOSILENT: written below as the run's ``failed`` status, the cells' errors in its error_details.
            log.warning("Job %s measured nothing: %s", run_id, nothing)
            await self._set_status(run_id, scope_id, "failed", error=str(nothing), failed_because="nothing_measured")
        except (
            Exception
        ) as exc:  # prawduct:ok-broad-except — top-level job boundary; must catch all to set failed status
            # NOSILENT: written below as the run's ``failed`` status, this error in its error_details.
            contain(exc, log=log, what=f"Job {run_id} failed", level="error")
            await self._set_status(run_id, scope_id, "failed", error=str(exc))
        finally:
            if self._leases is not None:
                self._leases.release(run_id)
            ended = self._recorded_end.get(run_id)
            self._recorded_end = MappingProxyType(
                {held: value for held, value in self._recorded_end.items() if held != run_id}
            )
            if ended is not None:
                await self._tell_run_end(run_id, scope_id, ended)
            self._tasks = MappingProxyType({held: value for held, value in self._tasks.items() if held != run_id})
            self._cancel_reasons = MappingProxyType(
                {held: value for held, value in self._cancel_reasons.items() if held != run_id}
            )
            self._drains = MappingProxyType({held: value for held, value in self._drains.items() if held != run_id})
            self._asked = self._asked - {run_id}
            self._requests_seen = MappingProxyType(
                {held: value for held, value in self._requests_seen.items() if held != run_id}
            )
            self._work_ran = MappingProxyType({held: value for held, value in self._work_ran.items() if held != run_id})
            if self._leases is not None:
                self._leases.forget(run_id)

    async def _tell_run_end(self, run_id: str, scope_id: str, status: str) -> None:
        """Hand the recorded terminal status to the run-end hook, if any; never let it change the run.

        After the concurrency slot is released, so a slow hook holds up no queued run. A hook that
        raises is logged and dropped: the run's status is already stored, and nothing a hook does can
        reopen it.
        """
        if self._on_run_end is None:
            return
        try:
            await self._on_run_end(run_id, scope_id, status)
        except (
            Exception
        ) as hook_failed:  # prawduct:ok-broad-except — a hook's failure must not corrupt the run's ending
            # NOSILENT: the run's ending is stored and final before the hook is told; the hook's failure is the host's
            # follow-up breaking, and an error_details entry would count it as one of the run's faults.
            contain(
                hook_failed,
                log=log,
                what=f"eval.run_end hook failed for run={run_id} status={status}; the run's status stands",
                level="error",
            )

    async def _set_status(
        self,
        run_id: str,
        scope_id: str,
        status: str,
        error: str | None = None,
        cancellation_reason: str | None = None,
        budget_stop_reason: str | None = None,
        budget_stops: list[BudgetStop] | None = None,
        failed_because: KnownFailedBecause | None = None,
        exhausted_because: KnownExhaustedBecause | None = None,
    ) -> None:
        """Update an EvalRun's status in storage.

        ``failed_because`` is written beside a ``failed`` status by the branch that knows the kind of failure
        (:attr:`~threetears.evals.schema.EvalRun.failed_because`), and ``exhausted_because`` beside an ``exhausted``
        one by the branch that knows what gave out (:attr:`~threetears.evals.schema.EvalRun.exhausted_because`).

        ``error``, ``cancellation_reason`` and ``budget_stop_reason`` are separate
        channels and the caller picks one, at the boundary where it knows which
        outcome it is handling: a harness failure is an error, an operator's cancel
        is not, a cost cap or a wall-clock budget doing its configured job is not
        either, and a single
        parameter routed by status would put that decision here — away from the
        `except` clause that actually knows. The two designed stops therefore leave
        ``error_details`` empty, which is what makes its length a count worth
        triaging on.

        **A terminal write always settles the completeness record**, and does so by
        deriving rather than being told. When a run goes terminal without its work
        function having started, nothing else will ever record how much of the
        matrix it delivered and the honest answer is *none of it*; when the work
        function did start, it records its own tally in a ``finally`` and that
        tally is the authority. The fact separating those two cases —
        ``self._work_ran`` — belongs to the job, so it is read here rather than
        passed by each ``except`` branch. That is deliberate and is the whole
        mechanism: the invariant "every terminal run carries a record" used to rest
        on one keyword argument at one of four terminal branches, and on the
        assumption that the other three could only be reached once the work
        function had started. Nothing local made that true. It held on invariants
        owned by other modules — the job's budget being resolvable at all, that
        budget being clamped above zero, and ``update_eval_run`` reporting failure
        rather than raising — because a job's timeout context validates its budget
        on *entry*, before the body runs (:class:`JobTimeoutFactory` states that as
        an obligation), so a non-positive budget reaches the broad handler with
        nothing having run. No production caller produces one; the manager's own
        API accepts one. A branch added here now inherits the behaviour instead of
        having to remember it, and it no longer matters which of those modules
        changes — nor which host supplied the timeout.

        The derivation is from the job's own state and never from a missing record:
        a run whose loop DID run and whose record write was refused also arrives
        here with no record, and stamping zero on that one would replace a lost
        disclosure with a false one. A run this manager is not tracking — no
        ``_work_ran`` entry — gets no stamp for the same reason: absent state is
        not evidence that nothing ran.

        Optimistic concurrency (ETag), retried on refusal: the write the run's
        own work function makes just before this one — its completeness record —
        touches the same document, so losing a race here is the ordinary case
        rather than the exotic one. An unretried refusal used to pass unnoticed
        (the conditional write's return was not read at all), leaving a job that
        had finished with a document that still says ``running``.

        **A terminal write runs to completion** (:func:`_finish_even_if_cancelled`)
        because the storage round-trip is now awaited rather than called inline,
        and an awaited write is one a second cancel can truncate. That property
        used to come free from being synchronous; it is now stated and tested
        rather than inherited.
        """
        if self._let_go_of(run_id):
            log.warning(
                "Job %s: status=%s not written — this process no longer holds the run's lease; its record answers "
                "how it ended",
                run_id,
                status,
            )
            return
        # ``is False`` rather than ``not ...``: an untracked run reads as None, and
        # only a tracked run that never started its work function earns the stamp.
        record_empty_matrix = status in TERMINAL_RUN_STATUSES and self._work_ran.get(run_id) is False

        def _stamp(run: EvalRun) -> dict[str, Any] | None:
            # A terminal status is final, and this is the only place that can say so:
            # `run` here is the document the LAST writer committed, re-read on every
            # attempt. Checking before the call would check a document another writer
            # may already have replaced.
            #
            # The race this closes is not exotic, it is the ordinary cancel. A cancel
            # arriving at the unshielded `running` write raises CancelledError at the
            # await but cannot stop the worker thread already inside the round-trip, so
            # the cancel branch's terminal write and the in-flight `running` write are
            # two concurrent writers against one document. Whichever loses re-reads and
            # re-applies — and an unguarded re-apply would put `status="running"` back
            # onto a document already carrying `completed_at` and `cancellation_reason`,
            # with no live task behind it, after the socket had broadcast `cancelled`.
            # Shielding the non-terminal write would narrow that window rather than
            # close it; refusing the transition closes it.
            if run.status in TERMINAL_RUN_STATUSES and status != run.status:
                return None
            # A run another writer recorded LOST — a reader found its lease lapsed, or this
            # process's shutdown wrote it — refuses every later write, the same status included.
            # Its loss is ``cancelled``, which is exactly what the fenced holder's own cancel
            # branch writes as it unwinds, so the rule above let that ending through: it
            # re-stamped ``completed_at`` in this process's wall time and replaced the loss's
            # reason, and then the run was broadcast and handed to the run-end hook by a process
            # that no longer held it. A declined write is neither broadcast nor handed to the hook.
            if run.lost is not None:
                return None
            ended_at = self._storage.clock().isoformat()
            # A run taken up again ends its current holding with it: the run's model derives the holding's ending
            # from the fields written here (``EvalRun.lifetimes``).
            data = run.to_dict()
            data["status"] = status
            if error is not None:
                data.setdefault("error_details", [])
                if isinstance(data["error_details"], list):
                    data["error_details"].append(error)
            if cancellation_reason is not None:
                data["cancellation_reason"] = cancellation_reason
            if budget_stop_reason is not None:
                data["budget_stop_reason"] = budget_stop_reason
            if budget_stops is not None:
                data["budget_stops"] = [stop.model_dump(mode="json") for stop in budget_stops]
            if failed_because is not None:
                data["failed_because"] = failed_because
            if exhausted_because is not None:
                data["exhausted_because"] = exhausted_because
            if record_empty_matrix and run.completeness is None:
                data["completeness"] = summarize_completeness(run, []).to_dict()
            if status in TERMINAL_RUN_STATUSES:
                data["completed_at"] = ended_at
            return data

        # Off the event loop: this is a conditional read-modify-write retried up to
        # ``RUN_DOCUMENT_WRITE_ATTEMPTS`` times, so a contended flip is up to three
        # SEQUENTIAL database round-trips. Run here, as it was, each of them stalled
        # every other coroutine in the process — the other jobs, the WebSocket
        # fan-out, the API. Only the round-trip moves: the logging and the broadcast
        # below stay on the loop, so ``on_progress`` is still invoked from the thread
        # its callers were written against.
        write = run_blocking(
            self._blocking_executor, update_eval_run, self._storage, run_id, scope_id, _stamp, leases=self._leases
        )
        if status in TERMINAL_RUN_STATUSES:
            outcome = await _finish_even_if_cancelled(write)
        else:
            outcome = await write
        if outcome == "declined":
            # Not a failure: the run reached a terminal status first and that document
            # stands — its own earlier ending, or a loss another writer recorded. Deliberately
            # NOT broadcast, nor handed to the run-end hook — a socket message naming this
            # status would tell every live reader the opposite of what is stored, which is the
            # half of the defect that outlives the process.
            log.info(
                "Job %s: status=%s not recorded — the run is already terminal (or was lost) and a terminal "
                "status is final",
                run_id,
                status,
            )
            return
        if outcome == "missing":
            # Every run is saved before its task starts, so this is a document deleted from under a
            # live job. Nothing to write to; broadcast only.
            log.warning("Job %s: EvalRun not found (deleted while running?), broadcasting status=%s", run_id, status)
            self._safe_broadcast(run_id, {"status": status, **({"error": error} if error else {})})
            return
        if outcome == "refused":
            # The document keeps whatever non-terminal status it had, with no live
            # job behind it. Nothing in this process retries later, so the repair
            # is the next process's abandoned-run sweep — which will record it as
            # cancelled, a mislabel this log line is the only warning of.
            log.error(
                "Job %s: status=%s NOT recorded (no attempt completed — a refused write or a failing read, "
                "whichever the eval.update_run lines above show) — the run document "
                "still reads non-terminal and will be reclaimed as abandoned by the next process",
                run_id,
                status,
            )
        elif status in TERMINAL_RUN_STATUSES:
            self._recorded_end = MappingProxyType({**self._recorded_end, run_id: status})

        self._safe_broadcast(run_id, {"status": status})

    async def _update_progress(self, run_id: str, scope_id: str, progress: dict[str, Any]) -> None:
        """Update an EvalRun's progress in storage.

        Deliberately NOT retried, unlike the status write above: a progress
        figure is superseded by the next cell's within the minute, so a refused
        write costs a stale count on a live run rather than a permanent
        misstatement about a finished one. The refusal is still *read* and
        logged, with the figure that was lost — an unread write result is how both
        of this path's siblings came to lose data silently, and a log line naming
        neither the run nor the value it failed to write is barely better. At
        WARNING rather than debug: this fires on a *refused* write, not on every
        cell, so it is as rare as its siblings and equally worth seeing.

        Off the event loop, and in ONE hop rather than two awaits: this fires per
        cell, so on the loop it stalled every other coroutine twice per tick, and
        splitting the load from the save would open an interleaving point inside a
        read-modify-write that did not have one while it was synchronous. The
        logging and the broadcast stay on the loop, as in the status write.

        Not run to completion under cancellation, unlike a terminal status write:
        a cancelled job's next stop is that write, which supersedes whatever tick
        was in flight.
        """
        outcome = await run_blocking(self._blocking_executor, self._write_progress, run_id, scope_id, progress)
        if outcome == "fenced":
            # The run's record says it was lost — a reader in some process found its lease lapsed, or this
            # process shut down — so this job no longer holds it: stop at once and write nothing more. Its
            # terminal write is refused by the record, which has ended.
            log.warning("Job %s: its record reads lost — stopping it; nothing more is written", run_id)
            self._fence(run_id)
            return
        if outcome == "declined":
            # The store already refused to reopen the run; broadcasting `running` here
            # would do to every live reader what the write was stopped from doing to
            # the document.
            log.info("Job %s: progress tick dropped — the run is already terminal", run_id)
            return
        if outcome == "refused":
            log.warning(
                "Job %s: progress write refused (%s) — not retried; the next cell's write supersedes it",
                run_id,
                progress,
            )

        self._safe_broadcast(run_id, {"status": "running", "progress": progress})

    def _write_progress(
        self, run_id: str, scope_id: str, progress: dict[str, Any]
    ) -> Literal["saved", "refused", "declined", "fenced"] | None:
        """Stamp ``progress`` onto the run document under its own ETag.

        The blocking half of :meth:`_update_progress`, kept whole so the load and
        the conditional save share a single worker-thread hop.

        :param run_id: The run to stamp.
        :param scope_id: Partition key the store reads the run under.
        :param progress: The progress payload to record.
        :return: ``"saved"``, or ``"refused"`` when the conditional write lost its race or
            failed — a tick is not retried, since the next one supersedes it; ``None`` when there is no
            document to write to — one deleted from under the live job; ``"declined"`` when the run has
            already reached a terminal status, which no progress tick may reopen; or ``"fenced"`` when that
            status is a loss another writer recorded, or the run's lease has passed to another holding of it, so
            this job no longer holds the run. None of the last three is a refusal and none is logged as one.
        """
        run, etag = self._storage.load_eval_run_with_etag(run_id, scope_id)
        if run is None:
            return None
        if run.lost is not None:
            return "fenced"
        if run.status in TERMINAL_RUN_STATUSES:
            # Same rule as the status write, and the same reason: this line used to set
            # `status = "running"` unconditionally, so a tick still in flight when the
            # job went terminal resurrected a finished run. A tick is never worth
            # reopening a run that has ended.
            return "declined"
        data = run.to_dict()
        data["progress"] = progress
        data["status"] = "running"
        ticked = EvalRun.from_dict(data)
        try:
            if self._leases is not None:
                # The run's own write: it extends the run's lease, so a run ticking faster than its renewals land
                # keeps it.
                self._leases.write_own(run, ticked, lambda written: self._storage.save_eval_run(written, if_match=etag))
            else:
                self._storage.save_eval_run(ticked, if_match=etag)
        except JobFenced:
            return "fenced"
        except ConflictError, StorageError:
            return "refused"
        return "saved"


__all__ = [
    "DEFAULT_JOB_TIMEOUT_S",
    "JOB_TIMEOUT_CAP_S",
    "JOB_TIMEOUT_FLOOR_S",
    "JOB_TIMEOUT_SAFETY_MARGIN",
    "MAX_CONCURRENT_JOBS",
    "SHUTDOWN_SETTLE_TIMEOUT_S",
    "AdmissionTicket",
    "EvalJobManager",
    "ProgressFn",
    "RunEndHook",
    "WorkFn",
    "adaptive_job_timeout_s",
]
