"""Job leases: which process runs a job is written on the job's record, so every process answers it alike.

A job's work — a run, a sweep, an analysis generation — runs in one process, while its record lives in a store
several processes share. Liveness used to be answered from the job manager's memory, so a poll in a process that
did not start a job read a live one as lost, and a cancel there was refused. Here it is answered from the record:

- **The holder keeps a lease.** A job's record is written with a lease (:class:`~threetears.evals.schema.JobLease`:
  the holding process's id and an expiry) before its work starts, and :class:`JobLeases` — one per job manager,
  so one per process — renews it with a conditional write every
  :data:`~threetears.evals.schema.JOB_LEASE_RENEWAL_FRACTION` of its duration while the work runs.
- **A job is lost only when its record has not ended and its lease has lapsed** (or it carries none: a run a
  launch prepared and never started). Every process answers that the same, and the first reader to see it WRITES it
  (:func:`settle_job_record`): the record takes its own ending and :class:`~threetears.evals.schema.JobLoss`, with
  ``if_match``, so a race between two readers, or a reader and a renewal, is lost by one of them, which re-reads.
  Once written, the answer is the record's, never recomputed. There is no rule about the order a reader asks
  things in any more: there is one thing to read.
- **A holder that has lost its lease writes nothing more.** Its renewal finding the record ended by someone else,
  or its own lease lapsed (which it writes lost itself, as any reader would), stops the work at once; a write the
  work makes of its own record goes through :func:`write_held_record`, which refuses a record already ended and
  raises :class:`~threetears.evals.kernel.JobFenced`. So does a holder's write finding the stored lease passed to
  another holding (another process, or a later ``epoch`` of the job, :meth:`JobLeases.write_own`), and a run's cell
  write into a run written lost or held at a later epoch (:meth:`~threetears.evals.kernel.EvalStorage.save_eval_result`).
  A run's own writes are refused the same way: its status write takes nothing over a record carrying ``lost``, its
  own ending included, and the process that lost it neither broadcasts that ending nor tells the run-end hook. The
  one thing a holder whose renewals failed for a whole lease still writes is why, as a fault on its record
  (``faults``, every kind alike), never its status or its ending.
- **A holder's own writes keep its lease too.** Every conditional write a job makes of its own record — a run's
  progress and status, a launch's, a sweep's or an attempt's record — goes through :meth:`JobLeases.write_own`, which
  extends the lease as a renewal does. So a job whose writes keep beating its renewals to the record keeps its lease,
  and hears a cancel asked of it, as a renewal would have; a lease the store's clock reads lapsed is never revived.
- **The one way back is a resume, under a new epoch.** No renewal and no write of the holding that lost a job brings
  it back. A run that was lost (or cancelled, or stopped by its budget or its account) is continued only when someone
  asks (:func:`~threetears.evals.run.resume.take_up_run`, the ``job_resume`` action): its record is reopened, conditionally on
  the record as read, under a lease at the next ``epoch`` held by the process resuming it, and every holding at an
  earlier epoch is fenced as above. Nothing resumes a job on its own, at boot or otherwise.
- **A cancel is a field on the record** (``cancel_requested_at``), written by whichever process was asked
  (:func:`request_job_cancel`); the holder reads it at its next renewal and ends the job ``cancelled``, so a cancel
  lands within one renewal interval from anywhere.
- **A graceful shutdown ends every job the process holds as lost** (:meth:`JobLeases.shut_down`), its cause the
  shutdown, releasing the lease, before the work is cancelled — or, on a store that has not taken those writes
  within half the shutdown's bound, with the work cancelled anyway. Nothing a shutdown waits for outlasts its bound,
  and **no lease is taken while it runs**: :meth:`JobLeases.hold` refuses a job started meanwhile, naming the
  shutdown, rather than hold a lease the shutdown has already passed over and leave it renewing once it ends.

**Time** is the store's when it keeps a clock (:class:`~threetears.evals.schema.StoreClock`), else each process's
own (:meth:`~threetears.evals.kernel.EvalStorage.store_time`); processes sharing a store without a clock must keep
their clocks in step to well inside a lease.

**One piece for every job record.** A record type takes the five lease fields
(:mod:`~threetears.evals.schema.job_lease`) and a :class:`LeasedJobKind` saying when it has ended and how it reads
lost; everything here is generic over it. :data:`RUN_JOB`, :data:`SWEEP_JOB` and :data:`ANALYSIS_JOB` are the three
the engine runs.
"""

from __future__ import annotations

import asyncio
import contextvars
import random
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast

from pydantic import ValidationError

from threetears.evals.kernel.numbers import round_half_even, spell_declared
from threetears.evals.kernel.campaign import EvalAnalysisAttempt, EvalSweep
from threetears.evals.kernel.errors import ConflictError, JobFenced, StorageError
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.kernel.run_pages import UnreadableResultKey, iter_stored_results
from threetears.evals.kernel.scoring import reconstruct_completeness
from threetears.evals.schema.base import EvalDocumentModel
from threetears.evals.schema.job_lease import (
    DEFAULT_JOB_LEASE_S,
    JOB_LEASE_RENEWAL_FRACTION,
    LEASE_POOL_WORKERS,
    JobLease,
    JobLoss,
    LeasedRecord,
    with_fault,
)
from threetears.evals.schema.models import TERMINAL_RUN_STATUSES, EvalRun
from threetears.evals.schema.stamps import IdSource, fresh_id
from threetears.evals.schema.logs import contain, get_logger

if TYPE_CHECKING:
    # The store settles what it reads through this module, so its ports are named for the checker alone.
    from threetears.evals.kernel.storage import JobRecordStore, LeaseStore

log = get_logger(__name__)

#: How many times a lease write (a renewal, a lost write, a holder's own write) re-reads and re-applies after losing
#: its conditional write to another writer, before it gives up for now. Small: each attempt is a fresh read, and a
#: record that refuses three in a row is contended past what a retry fixes — the next renewal tries again.
LEASE_WRITE_ATTEMPTS = 3

#: How many more times a renewal that lost :data:`LEASE_WRITE_ATTEMPTS` races to the holder's own writes is tried again,
#: within the same interval, before it waits the whole interval.
CONTENDED_RENEWAL_RETRIES = 4

#: The jittered wait, in seconds, before a contended renewal is tried again (a short lease caps it at a quarter of the
#: renewal interval, so the retries always fit inside one).
CONTENDED_BACKOFF_S = (0.5, 2.0)

#: The lost cause a graceful shutdown writes on every job its process holds.
_SHUTDOWN_CAUSE = "process shut down"

#: The status a run written lost takes (:data:`RUN_JOB`): what a run that stopped without finishing has always read,
#: its cause on ``cancellation_reason`` and ``lost``.
RUN_LOST_STATUS: Final = "cancelled"


async def _pending_after(
    sleep: Callable[[float], Awaitable[None]], waited: Sequence[asyncio.Future[Any]], seconds: float
) -> set[asyncio.Future[Any]]:
    """Wait until every one of ``waited`` is done or ``seconds`` have passed by ``sleep``; those still not done.

    ``asyncio.wait(waited, timeout=seconds)`` timed by the leases' own ``sleep`` (:class:`JobLeases`), not the loop's
    clock, so a test driving the leases' time drives every bound on a store call too. Nothing is cancelled here, a
    future still pending included: whether to cancel it, and what to do when the caller is cancelled, is the caller's.
    """
    timer = asyncio.ensure_future(sleep(seconds))
    try:
        while not timer.done() and (pending := {future for future in waited if not future.done()}):
            await asyncio.wait({*pending, timer}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        timer.cancel()
    return {future for future in waited if not future.done()}


async def _returned_within(
    sleep: Callable[[float], Awaitable[None]], waiting: asyncio.Future[Any], seconds: float
) -> bool:
    """Whether a store call returned within ``seconds`` by ``sleep``: the one bound every call here is waited for under.

    A call still running then, or when its waiter is cancelled, is cancelled as a timeout cancels it. Its worker thread
    runs on, and nothing reads what it returns.
    """
    try:
        return not await _pending_after(sleep, [waiting], seconds)
    finally:
        if not waiting.done():
            waiting.cancel()


#: What one attempt to take, extend or release a record's lease found (:class:`RecordLease`): ``done``, the write
#: landed; ``held``, another holding's unlapsed lease refused the take; ``gone``, there is no such record; ``closed``,
#: nothing holds the record any more, by its own account; ``passed``, its lease is another holding's; ``lapsed``, it is
#: this holding's and has expired in the store's time, which nothing revives; ``contended``, every write lost its race.
LeaseState = Literal["done", "held", "gone", "closed", "passed", "lapsed", "contended"]


@dataclass(frozen=True, kw_only=True, slots=True)
class LeaseAnswer[R]:
    """What a :class:`RecordLease` found, and the record it found it on.

    :ivar state: What was found.
    :ivar read: The record as last read, before any write made of it; ``None`` where there is none, or for ``contended``.
    """

    state: LeaseState
    read: R | None = None


@dataclass(kw_only=True)
class RecordLease[R]:
    """One holding's lease on one stored record: taken, extended and released, each by a write conditional on what it read.

    The one place that protocol is kept. :class:`JobLeases` extends and releases every job record it holds through one of
    these, and the re-grade guard (:class:`~threetears.evals.run.guarded_regrade.RegradeGuard`) takes, extends and
    releases its own document through one, so a rule about a holder is written once. (A job's lease is taken with its
    record's first write, :meth:`JobLeases.grant`, which has nothing stored to contend with.)

    **Two clocks decide whether it is still held.** The store's (:attr:`store_time`) stamps the expiry every reader
    honours. The holder's own (:attr:`clock`) reckons how long since the lease was last extended, which is what tells a
    holder whose store does not answer that its lease is gone: :meth:`within` gives a store call only what is left of it.

    The three round-trips block, and are safe to call from any thread; the reckoning is moved on the event loop only.

    :ivar holder: Who holds it.
    :ivar epoch: Which holding of the record it is; a stored lease at another epoch has passed from this one.
    :ivar lease_s: How long it lasts unless extended, in seconds.
    :ivar load: Reads the record and the token a write of it is conditional on.
    :ivar save: Writes the record over the one read under that token, raising
        :class:`~threetears.evals.kernel.ConflictError` on a lost race.
    :ivar store_time: Reads the store's time.
    :ivar lease_of: The lease a record carries.
    :ivar with_lease: The record carrying another lease, or none.
    :ivar closed: Whether nothing holds the record any more, by its own account.
    :ivar clock: The holder's own monotonic clock, in seconds.
    :ivar sleep: How a bound on a store call passes.
    :ivar renewed_at: When the lease was last known extended, on :attr:`clock`: as it was taken, then as each write
        extending it was issued — before it, so the reckoning never credits the lease with more life than the store
        gave it.
    """

    holder: str
    epoch: int = 0
    lease_s: float
    load: Callable[[], tuple[R | None, str | None]]
    save: Callable[[R, str | None], object]
    store_time: Callable[[], datetime]
    lease_of: Callable[[R], JobLease | None]
    with_lease: Callable[[R, JobLease | None], R]
    closed: Callable[[R], bool]
    clock: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]
    renewed_at: float

    def granted(self, now: datetime) -> JobLease:
        """This holding's lease, granted at ``now`` in the store's time."""
        return _granted(self.holder, now, self.lease_s, self.epoch)

    def passed(self, lease: JobLease | None) -> bool:
        """Whether a stored lease has passed from this holding (:func:`_passed`)."""
        return _passed(lease, self.holder, self.epoch)

    def left(self) -> float:
        """How much of the lease is left by the holder's own count, in seconds; none or less once :meth:`outlived`."""
        return self.renewed_at + self.lease_s - self.clock()

    def outlived(self) -> bool:
        """Whether the lease has gone unextended for its whole length by the holder's own count."""
        return self.clock() - self.renewed_at >= self.lease_s

    def extended_at(self, issued: float) -> None:
        """Reckon the lease extended by a write issued at ``issued``; a write older than the last one counts for nothing."""
        self.renewed_at = max(self.renewed_at, issued)

    async def within(self, waiting: asyncio.Future[Any]) -> bool:
        """Whether a store call returned within what is left of the lease, by the holder's own count.

        A call still running then is let go of (:func:`_returned_within`): waiting longer for it could only learn of a
        lease that has already lapsed.
        """
        return await _returned_within(self.sleep, waiting, self.left())

    def take(self, write: Callable[[R | None, str | None, JobLease, datetime], object]) -> LeaseAnswer[R]:
        """Take the lease on a record no unlapsed lease holds.

        :param write: Writes the record under the lease handed to it, given the record as read (``None`` where there is
            none, to be created), its token and the store's time; it raises
            :class:`~threetears.evals.kernel.ConflictError` on a lost race.
        :return: ``done``, ``held`` or ``contended``.
        """
        for _ in range(LEASE_WRITE_ATTEMPTS):
            read, token = self.load()
            now = self.store_time()
            lease = self.lease_of(read) if read is not None else None
            if lease is not None and lease.expires() > now:
                return LeaseAnswer(state="held", read=read)
            try:
                write(read, token, self.granted(now), now)
            except ConflictError:
                # NOSILENT: another holder wrote the record first; the re-read names it
                continue
            return LeaseAnswer(state="done", read=read)
        return LeaseAnswer(state="contended")

    def extend(self) -> LeaseAnswer[R]:
        """Extend the lease from the store's now, while it is this holding's and unlapsed.

        :return: ``done``, or why it was not extended: ``gone``, ``closed``, ``passed``, ``lapsed`` or ``contended``.
        """
        for _ in range(LEASE_WRITE_ATTEMPTS):
            read, token = self.load()
            if read is None:
                return LeaseAnswer(state="gone")
            if self.closed(read):
                return LeaseAnswer(state="closed", read=read)
            lease = self.lease_of(read)
            if lease is None or self.passed(lease):
                return LeaseAnswer(state="passed", read=read)
            now = self.store_time()
            if lease.expires() <= now:
                return LeaseAnswer(state="lapsed", read=read)
            try:
                self.save(self.with_lease(read, self.granted(now)), token)
            except ConflictError:
                # NOSILENT: another writer (the holder's own work, a cancel request) moved the record; re-read
                continue
            return LeaseAnswer(state="done", read=read)
        return LeaseAnswer(state="contended")

    def release(self, ending: Callable[[R], R]) -> LeaseAnswer[R]:
        """Release the lease while no other holding has it: the record is written as ``ending`` leaves it, with none.

        A lapsed lease is released too: that takes nothing from anyone.

        :param ending: The record as it should stand once released.
        :return: ``done``, or why nothing was written: ``gone``, ``closed``, ``passed`` or ``contended``.
        """
        for _ in range(LEASE_WRITE_ATTEMPTS):
            read, token = self.load()
            if read is None:
                return LeaseAnswer(state="gone")
            if self.closed(read):
                return LeaseAnswer(state="closed", read=read)
            if self.passed(self.lease_of(read)):
                return LeaseAnswer(state="passed", read=read)
            try:
                self.save(self.with_lease(ending(read), None), token)
            except ConflictError:
                # NOSILENT: the holder's own last write moved the record; re-read and release it from there
                continue
            return LeaseAnswer(state="done", read=read)
        return LeaseAnswer(state="contended")


@dataclass(frozen=True, kw_only=True)
class LeasedJobKind[R: EvalDocumentModel]:
    """One type of job record, as the lease machinery reads and ends it.

    :ivar name: The job kind's name, for a message.
    :ivar model: The record's model; it declares the five lease fields (:class:`~threetears.evals.schema.LeasedRecord`).
    :ivar ended: Whether the record says, by its own status, that the job has ended.
    :ivar end_lost: The record as it is written lost: its own ending set and ``loss`` recorded on it. Given the store
        because a run's ending reconstructs its completeness from its stored results.
    :ivar named_runs: The runs the record names as its own (a launch's, a sweep's arms'), which are settled with it
        when it is written lost (:func:`settle_job_record`); none by default.


    Every kind constructed is registered by its model, so every store read of a record of that model settles it
    (:func:`leased_kind_of`, :meth:`~threetears.evals.kernel.EvalStorage.load_eval_run` and every other read) — a
    host's own kinds, built with ``leased_job_kind``, included.
    """

    name: str
    model: type[R]
    ended: Callable[[R], bool]
    end_lost: Callable[[R, JobLoss, LeaseStore], R]
    named_runs: Callable[[R], Sequence[str]] = lambda _record: ()

    def __post_init__(self) -> None:
        """Register the kind by its model, so a read of the model's records can settle them."""
        _KIND_OF_MODEL[self.model] = self


#: Every leased kind constructed, by its record model: what a store read settles a record of that model by.
_KIND_OF_MODEL: dict[type[EvalDocumentModel], LeasedJobKind[Any]] = {}


def leased_kind_of(model: type[EvalDocumentModel]) -> LeasedJobKind[Any] | None:
    """The leased kind whose records are ``model``'s, or ``None`` for a model no job records itself in.

    :param model: A stored model.
    :return: Its kind, once a :class:`LeasedJobKind` of it has been constructed — at the import of the module that
        defines the model's kind, which a reader of the model has already imported.
    """
    return _KIND_OF_MODEL.get(model)


def _run_lost(run: EvalRun, loss: JobLoss, store: LeaseStore) -> EvalRun:
    """A run written lost: ``cancelled`` — the status a run that stopped without finishing has always taken — its
    reason the loss, and its completeness reconstructed from the results it stored unless its loop recorded its own.

    **Settled from the run record, whatever its results hold.** The completeness is the one part read from anything
    else, and a result this build cannot reconstruct (a corpus that outlived the model that wrote it) fails the
    whole listing of them. That must not keep the run from settling — it would read ``running`` on every surface,
    and break every list that settles it — so the run is written lost with its completeness unknown (``None``, which
    every reader of the field reads as unknown), and why it is unknown is written on the run itself, as an
    ``error_details`` entry naming the validation error: a result the run stored cannot be read, which is a fault.
    """
    completeness = run.completeness
    unreadable: list[str] = []
    if completeness is None:
        try:
            # Read a page at a time: the run is lost at its largest, and the count keeps nothing of a result.
            completeness = reconstruct_completeness(run, iter_stored_results(store, run.id, run.scope_id))
        # A result this build cannot reconstruct refuses as a ValidationError; one whose key (id, case, k, model, when
        # stored) it cannot read refuses the paged read's pass over the run as UnreadableResultKey. Either leaves the
        # run's completeness unknown, said on the run, and the run still settles. A store that failed to answer is no
        # fact about the run: it propagates, and the next read settles the run again.
        except (ValidationError, UnreadableResultKey) as refused:
            # NOSILENT: the completeness is written None, which every reader reads as unknown, and why is written
            # on the run itself as an error_details entry below.
            log.exception(
                "eval run %s (scope %s) is written lost with its completeness unknown: a result it stored cannot "
                "be read under the current model, so what it delivered cannot be counted",
                run.id,
                run.scope_id,
            )
            unreadable.append(
                "written lost with its completeness unknown: a result it stored cannot be read under the current "
                f"model, so what it delivered cannot be counted — {refused}"
            )
    lost = run.model_copy(
        update={
            "cancellation_reason": f"lost: {loss.cause}",
            "completed_at": loss.at,
            "completeness": completeness,
            "error_details": [*run.error_details, *unreadable],
            "lost": loss,
        }
    )
    # Set, not copied in: the run's model derives its current holding's ending from its own as it is set, so a run
    # taken up again loses that holding with it.
    lost.status = RUN_LOST_STATUS
    return lost


def _sweep_lost(sweep: EvalSweep, loss: JobLoss, _store: LeaseStore) -> EvalSweep:
    """A sweep written lost: ``cancelled``, no further arm launched, its detail the loss, and a sweep taken up again
    losing its current holding with it."""
    lost = sweep.model_copy(update={"detail": f"lost: {loss.cause}", "ended_at": loss.at, "lost": loss})
    # Set, not copied in: the sweep's model derives its current holding's ending from its own as it is set.
    lost.outcome = "cancelled"
    return lost


def _attempt_lost(attempt: EvalAnalysisAttempt, loss: JobLoss, _store: LeaseStore) -> EvalAnalysisAttempt:
    """An analysis attempt written lost: ``cancelled`` mid-flight, its error the loss."""
    return attempt.model_copy(
        update={"outcome": "cancelled", "error": f"lost: {loss.cause}", "created_at": loss.at, "lost": loss}
    )


#: A launched run's record.
RUN_JOB: LeasedJobKind[EvalRun] = LeasedJobKind(
    name="run", model=EvalRun, ended=lambda run: run.status in TERMINAL_RUN_STATUSES, end_lost=_run_lost
)

#: A sweep's record.
SWEEP_JOB: LeasedJobKind[EvalSweep] = LeasedJobKind(
    name="sweep",
    model=EvalSweep,
    ended=lambda sweep: sweep.outcome != "running",
    end_lost=_sweep_lost,
    named_runs=lambda sweep: [arm.run_id for arm in sweep.arms if arm.run_id is not None],
)

#: An analysis generation's record: its attempt.
ANALYSIS_JOB: LeasedJobKind[EvalAnalysisAttempt] = LeasedJobKind(
    name="analysis",
    model=EvalAnalysisAttempt,
    ended=lambda attempt: attempt.outcome != "running",
    end_lost=_attempt_lost,
)


def _leased(record: EvalDocumentModel) -> LeasedRecord:
    """``record`` read through its lease fields — every :class:`LeasedJobKind`'s model declares them."""
    return cast(LeasedRecord, record)


def _document(record: EvalDocumentModel) -> dict[str, Any]:
    """A record as it is written: whole, never a run a listing left payload out of, which would delete it.

    :raises ValueError: A run read by a listing that left payload paths out.
    """
    if isinstance(record, EvalRun) and record.elided_payload_paths:
        raise ValueError(
            f"eval run {record.id} was read by a listing that left {sorted(record.elided_payload_paths)} out; "
            "a job record is written only as read whole"
        )
    return record.to_dict()


def lease_lapsed(record: LeasedRecord, now: datetime) -> bool:
    """Whether a record's lease has lapsed at ``now`` — or it has none, which no process can be renewing.

    **No grace for a record with no lease.** A job's record takes its lease before its work starts, so one that
    has not ended and carries none was left by a process that ended first — a run its launch prepared and never
    started — and nothing will ever renew it. A grace measured from when it was written would only delay the same
    answer, so the rule is stated rather than guessed at: a lease-less record that has not ended is lost.

    :param record: A job record.
    :param now: The time to read it at, in the store's time when the store keeps one.
    :return: ``True`` when the record carries no lease or its expiry is at or before ``now``.
    """
    return record.lease is None or record.lease.expires() <= now


def _granted(holder: str, now: datetime, lease_s: float, epoch: int) -> JobLease:
    """The lease of the holding ``(holder, epoch)``, lasting ``lease_s`` from ``now`` in the store's time."""
    return JobLease(holder=holder, expires_at=(now + timedelta(seconds=lease_s)).isoformat(), epoch=epoch)


def _passed(lease: JobLease | None, holder: str, epoch: int) -> bool:
    """Whether a stored lease has passed from the holding ``(holder, epoch)``: it names another process, or the same
    process at another epoch — the job was taken up again. A record carrying no lease has passed from nobody: it reads
    lost by its own rule (:func:`lease_lapsed`)."""
    return lease is not None and (lease.holder, lease.epoch) != (holder, epoch)


def _lapse_cause(record: LeasedRecord) -> str:
    """Why a record whose lease lapsed is lost, in a poll's words."""
    if record.lease is None:
        return (
            "it carries no lease, so no process can be running it — a job's record takes its lease before its "
            "work starts, and the process that wrote this one ended before that"
        )
    return (
        f"its lease, held by process {record.lease.holder}, lapsed at {record.lease.expires_at} without renewal — "
        "the process running it ended or stalled"
    )


def settle_job_record[R: EvalDocumentModel](
    store: LeaseStore, kind: LeasedJobKind[R], record_id: str, scope_id: str
) -> tuple[R | None, bool]:
    """Read a job record as every process reads it: written lost first, when it has not ended and its lease has lapsed.

    The first reader to find the lapse writes the record's lost ending with ``if_match``; a reader that loses that
    race — to another reader, or to the holder's renewal — re-reads and answers from what won. Idempotent: a record
    already ended, lost or otherwise, is returned as it is.

    :param store: Where the record lives.
    :param kind: Its type.
    :param record_id: Its id.
    :param scope_id: The scope it is read in; a record in another scope reads absent.
    :return: ``(record, wrote_lost)``: the record as it now stands, or None when there is none; and whether THIS call
        wrote it lost.
    :raises ConflictError: Every attempt to write the lapse lost its race; nothing was decided, read it again.
    :raises StorageError: A read or write failed.
    """
    for _ in range(LEASE_WRITE_ATTEMPTS):
        record, etag = store.load_job_record(kind.model, record_id, scope_id)
        if record is None:
            return None, False
        if kind.ended(record):
            return record, False
        now = store.store_time()
        if not lease_lapsed(_leased(record), now):
            return record, False
        lease = _leased(record).lease
        loss = JobLoss(
            at=now.isoformat(), cause=_lapse_cause(_leased(record)), epoch=lease.epoch if lease is not None else 0
        )
        lost = kind.end_lost(record, loss, store)
        try:
            store.save_job_record(_document(lost), if_match=etag)
        except ConflictError:
            # NOSILENT: a lost race re-reads; whoever won (a renewal, another reader) decides what this answers
            continue
        log.warning(
            "eval.job_lease %s=%s scope=%s written lost: %s",
            kind.name,
            record_id,
            scope_id,
            _lapse_cause(_leased(record)),
        )
        _settle_named_runs(store, kind, lost, scope_id)
        return lost, True
    raise ConflictError(
        f"{kind.name} job '{record_id}' kept changing while its lapsed lease was being written lost",
        remedy="read it again with job_poll",
    )


def _settle_named_runs[R: EvalDocumentModel](store: LeaseStore, kind: LeasedJobKind[R], lost: R, scope_id: str) -> None:
    """Settle every run a record just written lost names: each is read as any reader would read it.

    A launch or a sweep holds its runs in the process that held it, so when its lease lapsed theirs did too, and a run
    it prepared but never started carries no lease at all; either reads lost. A run whose lease another process still
    renews is left running. One run another writer keeps moving (:func:`settle_tolerantly`) is left to its own next
    read, and never keeps the record that named it, or the next run it names, from settling. A run this build cannot
    read raises, once the record that named it is written lost, as any read of that run does.
    """
    for run_id in kind.named_runs(lost):
        settle_tolerantly(store, RUN_JOB, run_id, scope_id)


def settle_tolerantly[R: EvalDocumentModel](
    store: LeaseStore, kind: LeasedJobKind[R], record_id: str, scope_id: str
) -> R | None:
    """:func:`settle_job_record` for a read of many records: one another writer keeps moving is left as stored.

    For every read that settles records as it lists them: a record another writer keeps moving (``ConflictError``)
    is live enough to be read again, and its own next read settles it, so it never breaks a list — of runs, of a
    sweep's arms, of a launch's runs — and is logged. Nothing else is tolerated. A storage failure is not one
    record's, and a record this build cannot read, or cannot write lost (``ValidationError``), raises here as every
    other read of it does: left as stored, it read as a job still running, with nothing saying it was unreadable.

    :param store: Where the record lives.
    :param kind: Its type.
    :param record_id: Its id.
    :param scope_id: Its scope.
    :return: The record as it now stands, or ``None`` where another writer kept moving it (or there is none): the caller
        keeps what it read.
    :raises StorageError: A read or write failed.
    :raises ValidationError: The record cannot be read under the current model, or a model refused a value while it was
        written lost.
    """
    try:
        current, _ = settle_job_record(store, kind, record_id, scope_id)
    except ConflictError:
        # NOSILENT: a race whose loser re-reads -- a record another writer keeps moving is live, and its own next
        # read settles it; the caller keeps the record as it read it, which is the record as last written.
        log.warning("eval.job_lease %s=%s scope=%s kept changing while it was settled", kind.name, record_id, scope_id)
        return None
    return current


def require_held[R: EvalDocumentModel](
    store: LeaseStore, kind: LeasedJobKind[R], record_id: str, scope_id: str, *, leases: JobLeases | None = None
) -> None:
    """Refuse to go on with a job whose record has ended under it: the check a job makes before it spends again.

    A job's own writes are fenced (:func:`write_held_record`), but a job that spends between two writes — a sweep
    launching its next arm — would pay for work no write of its ever records once its record has ended elsewhere.
    So it asks first: the record is read as every process reads it (:func:`settle_job_record`, which writes it lost
    when its lease has lapsed), and one that has ended is refused. A record never stored is not refused.

    :param store: Where the record lives.
    :param kind: Its type.
    :param record_id: Its id.
    :param scope_id: Its scope.
    :param leases: The leases of the process asking; a record it has let go of is refused (see
        :func:`write_held_record`).
    :raises JobFenced: The record has ended — written lost by a reader, by a shutdown, or here because its lease lapsed
        — or this process let go of it.
    :raises ConflictError: The record kept changing while its lapse was being written; nothing was decided.
    :raises StorageError: A read or write failed.
    """
    _refuse_let_go(leases, kind, record_id)
    record, _ = settle_job_record(store, kind, record_id, scope_id)
    if record is not None and kind.ended(record):
        how = "was lost" if _leased(record).lost is not None else "has ended"
        raise JobFenced(f"{kind.name} job '{record_id}' {how}; it starts nothing more")


def _refuse_let_go(leases: JobLeases | None, kind: LeasedJobKind[Any], record_id: str) -> None:
    """Refuse a job's own write or spend once its process has let go of its lease — the one rule every kind keeps.

    :raises JobFenced: ``leases`` has let go of ``record_id``.
    """
    if leases is not None and leases.fenced(record_id):
        raise JobFenced(
            f"{kind.name} job '{record_id}': this process let go of its lease; it writes and starts nothing more"
        )


def request_job_cancel(store: LeaseStore, record_id: str, scope_id: str, *, reason: str | None) -> str | None:
    """Ask a job to stop by writing the request on its record, from any process.

    The holder reads it at its next renewal and ends the job ``cancelled``; the write is unconditional and mints a
    new etag, so a holder mid-write re-reads and sees it.

    :param store: Where the record lives.
    :param record_id: The job's record.
    :param scope_id: Its scope.
    :param reason: Why, when the asker said; recorded on the record and on a run's ``cancellation_reason``.
    :return: The request as written (its ``cancel_requested_at``), which names this one cancel wherever it is heard;
        ``None`` where there is no such document.
    :raises StorageError: The write failed.
    """
    requested = store.store_time().isoformat()
    fields: dict[str, Any] = {"cancel_requested_at": requested, "cancel_request_reason": reason}
    return requested if store.merge_job_record_fields(record_id, scope_id, fields) else None


def write_held_record[R: EvalDocumentModel](
    store: JobRecordStore, kind: LeasedJobKind[R], record: R, *, leases: JobLeases | None = None
) -> R:
    """The job's own write of its record: lands only while the stored record has not ended, keeping its lease fields.

    Reads the stored record and writes ``record`` over it with ``if_match``, carrying the stored lease, cancel
    request, loss and faults rather than this copy's (the holder's copy is older than a renewal, a request or a
    fault written on the record); a lost race re-reads and re-applies. A stored record that has ended — written lost
    by a reader that found the lease lapsed, or by a shutdown — refuses the write: the job writes nothing more. A
    record never stored (a generation run inline, which records its attempt only as it ends) is written as it is.

    With ``leases``, the write is the holder's own (:meth:`JobLeases.write_own`), which extends the lease it holds.

    :param store: Where the record lives.
    :param kind: Its type.
    :param record: The record as the job would write it.
    :param leases: The leases of the process writing it. A record this process has let go of
        (:meth:`JobLeases.fenced`) is refused here before anything is read: the store may not say so yet — no
        reader has written the loss, or the store's clock has not reached the expiry — and the process that
        let go is the one that knows. ``None`` for a write no process holds a lease for.
    :return: The record as written.
    :raises JobFenced: The stored record has already ended, its lease has lapsed by the store's time, or this process
        let go of it; nothing was written.
    :raises ConflictError: Every attempt lost its race.
    :raises StorageError: A read or write failed.
    """
    _refuse_let_go(leases, kind, _leased(record).id)
    for _ in range(LEASE_WRITE_ATTEMPTS):
        stored, etag = store.load_job_record(kind.model, _leased(record).id, _leased(record).scope_id)
        if stored is not None and kind.ended(stored):
            how = "was lost" if _leased(stored).lost is not None else "has ended"
            raise JobFenced(f"{kind.name} job '{_leased(record).id}' {how} by another writer; it writes nothing more")
        written = record
        if stored is not None:
            held = _leased(stored)
            written = record.model_copy(
                update={
                    "lease": held.lease,
                    "cancel_requested_at": held.cancel_requested_at,
                    "cancel_request_reason": held.cancel_request_reason,
                    "lost": held.lost,
                    "faults": held.faults,
                }
            )

        def save(document: R, etag: str | None = etag) -> None:
            store.save_job_record(_document(document), if_match=etag)

        try:
            if leases is not None and stored is not None:
                return leases.write_own(stored, written, save)
            save(written)
        except ConflictError:
            # NOSILENT: a lost race re-reads and re-applies; exhausting the attempts raises below
            continue
        return written
    raise ConflictError(
        f"{kind.name} job '{_leased(record).id}' kept changing while its own write was being made",
        remedy="read it again with job_poll",
    )


class _Reopened(Protocol):
    """A job record a take-up reopens: its lease is the one field the take-up's write sets."""

    lease: JobLease | None


def read_to_take_up[R: EvalDocumentModel](
    store: LeaseStore, kind: LeasedJobKind[R], record_id: str, scope_id: str
) -> tuple[R | None, str | None]:
    """A job record as a take-up reads it: settled as every reader settles it, then read with the token its reopen is
    written conditionally on (:func:`write_reopened`).

    :param store: Where the record lives.
    :param kind: Its type.
    :param record_id: The record.
    :param scope_id: Its scope.
    :return: The record, or ``None`` when there is none, and its token.
    """
    settle_job_record(store, kind, record_id, scope_id)
    return store.load_job_record(kind.model, record_id, scope_id)


def taken_up_meanwhile(kind: LeasedJobKind[Any], record_id: str) -> ConflictError:
    """The refusal of a take-up whose record moved after it was read: another take-up of it won, or another writer
    moved it.

    :param kind: The record's type.
    :param record_id: The record.
    :return: The refusal, for the caller to raise from the store's conflict.
    """
    return ConflictError(
        f"{kind.name} '{record_id}' changed while it was being taken up — another take-up of it won, or another writer "
        "moved it — so this one started nothing",
        remedy="read it with job_poll; call job_resume again if it is still not running",
    )


def write_reopened[R: EvalDocumentModel](
    store: JobRecordStore,
    kind: LeasedJobKind[R],
    record: R,
    *,
    leases: JobLeases | None,
    etag: str | None,
    epoch: int,
) -> None:
    """Write a reopened job record under a lease at its next epoch, conditionally on the record the take-up read.

    :param store: Where the record lives.
    :param kind: Its type.
    :param record: The record as the take-up reopened it; its lease is set here, so the job that runs it holds it.
    :param leases: The leases of the process taking it up; ``None`` writes it with no lease.
    :param etag: The token the take-up read it with (:func:`read_to_take_up`).
    :param epoch: The epoch it is taken up under.
    :raises ConflictError: The record moved since it was read: another take-up won, or another writer wrote it.
    """
    cast(_Reopened, record).lease = leases.grant(epoch) if leases is not None else None
    try:
        store.save_job_record(_document(record), if_match=etag)
    except ConflictError as moved:
        raise taken_up_meanwhile(kind, _leased(record).id) from moved


def reopened_job_fields() -> dict[str, Any]:
    """What a take-up clears on a sweep's or a launch's record to reopen it: ``running`` again, its ending, its loss,
    its refusal and its cancel request cleared.

    :return: The fields, for the record's ``model_copy(update=...)``; a new mapping on each call.
    """
    return {
        "outcome": "running",
        "detail": None,
        "ended_at": None,
        "lost": None,
        "refusal": None,
        "cancel_requested_at": None,
        "cancel_request_reason": None,
    }


def _note_fault(store: LeaseStore, kind: LeasedJobKind[Any], record_id: str, scope_id: str, entry: str) -> bool:
    """Append ``entry`` to a job record's ``faults``, conditionally and touching nothing else; whether it was.

    Every kind alike: the faults sit beside the record's ending, so a loss written after this keeps them. The lease
    is not moved, so a store refusing only renewals takes it. ``False`` for a record that is gone. A lost race
    re-reads and re-applies.

    :raises ConflictError: Every attempt lost its race.
    :raises StorageError: A read or write failed.
    """
    for _ in range(LEASE_WRITE_ATTEMPTS):
        record, etag = store.load_job_record(kind.model, record_id, scope_id)
        if record is None:
            return False
        noted = record.model_copy(update={"faults": with_fault(_leased(record).faults, entry)})
        try:
            store.save_job_record(_document(noted), if_match=etag)
        except ConflictError:
            # NOSILENT: a lost race re-reads and re-applies; exhausting the attempts raises below
            continue
        return True
    raise ConflictError(
        f"{kind.name} job '{record_id}' kept changing while a fault was being written on it",
        remedy="read it again with job_poll",
    )


def note_job_fault(store: LeaseStore, kind: LeasedJobKind[Any], record_id: str, scope_id: str, entry: str) -> bool:
    """Append ``entry`` to a job record's ``faults`` while it runs, touching nothing else; whether it was.

    For what went wrong beside the job's work and does not end it: a report write whose gaps the store refused, which
    the job notes on its attempt so ``job_poll`` shows it beside the ending. The ending written after keeps it
    (:func:`write_held_record` keeps the stored faults).

    :param store: The store holding the record.
    :param kind: The record's kind (``ANALYSIS_JOB``).
    :param record_id: The record's id.
    :param scope_id: The scope it lives in.
    :param entry: What went wrong, where first; cut to the field's bound.
    :return: ``True`` when it was written; ``False`` for a record that is gone.
    :raises ConflictError: Every attempt lost its race.
    :raises StorageError: A read or write failed.
    """
    return _note_fault(store, kind, record_id, scope_id, entry)


#: What one renewal of one held record found: renewed (and nothing asked of it), a cancel asked of it, the job
#: ended by its own writes, the holder fenced off (its record ended by another, or its lease lapsed), or the
#: write lost every race (tried again next interval).
_RenewalVerdict = Literal["renewed", "cancel", "ended", "fenced", "contended"]


@dataclass(frozen=True, slots=True)
class _CancelAsked:
    """One cancel request as the read that found it saw it: carried with that read's verdict to the loop, so the job
    is handed the request that read found and its reason together, never one a later read found meanwhile."""

    #: The request's ``cancel_requested_at``: what names this one cancel wherever it is heard.
    requested: str
    #: Why, as the request recorded it.
    reason: str | None


@dataclass(kw_only=True)
class _Held:
    """One record this process holds: where it is, and what to do when it is cancelled or fenced off."""

    kind: LeasedJobKind[Any]
    record_id: str
    scope_id: str
    cancel: Callable[[str | None], object]
    stop: Callable[[], object]
    #: This holding's lease on the record, and when it was last extended by this process's own count: as each successful
    #: renewal's write, or the holder's own write extending it (:meth:`JobLeases.write_own`), was issued.
    lease: RecordLease[Any]
    #: The cancel request last handed to the job (its ``cancel_requested_at``, :meth:`JobLeases._act_on`), and every
    #: one handed so far: a request not handed yet is a further cancel, handed over too, which the job's own rule
    #: reads (a run's first cancel drains it, a further one cuts it); one handed already, which a slower read reports
    #: after a newer one was handed, is not handed again. Moved on the event loop only.
    delivered: str | None = field(default=None)
    handed: frozenset[str] = field(default=frozenset())
    #: Why the last renewal failed, as ``<error type>: <message>``, until one succeeds: the fault the record is given
    #: when the failures cost the lease (:meth:`JobLeases._expire`).
    last_failure: str | None = field(default=None)
    #: The renewal store call that outlived its deadline and has not yet returned, and when it was issued: while it is
    #: stuck no second renewal of the record is sent (:meth:`JobLeases._renew_one`).
    stuck_call: Future[tuple[float, _RenewalVerdict, _CancelAsked | None]] | None = field(default=None)
    stuck_since: float = field(default=0.0)


@dataclass(frozen=True, kw_only=True)
class _ShuttingDown:
    """A shutdown under way: the loss it writes, and when its bound ends on the leases' own (monotonic) clock."""

    cause: str
    deadline: float


#: Where a process's leases stand on shutting down, one value, never several flags: ``None`` open (no shutdown, or a
#: lease held since one ended); a :class:`_ShuttingDown` while :meth:`JobLeases.shut_down` runs, when every hold is
#: refused (:meth:`JobLeases.hold`) and an expiry bounds its writes by the shutdown's deadline; :class:`_Down` once it
#: has ended its wait and closed the pool, when an expiry still running makes no store call and the next hold opens
#: them again.
@dataclass(frozen=True, kw_only=True)
class _Down:
    """A shutdown that has ended, however it ended.

    A shutdown that raised or was cancelled ends here too (what cut it short is logged), so the next hold opens the
    leases again rather than every later one being refused for the life of the process. The shutdown takes every held
    lease as its first step, before it awaits anything, so however soon it is cut short no lease it took is held
    after it: one it had not yet written lost is renewed by nothing, its renewer cancelled or never started again for
    it, and reads lost once it lapses; the next hold renews its own lease alone.
    """


#: The one value :class:`_Down` takes.
_DOWN: Final = _Down()

_Shutdown = _ShuttingDown | _Down | None


class JobLeases:
    """The leases one process holds on its jobs' records, and the task that renews them.

    Built once per job manager, which a launching host builds once per process
    (:class:`~threetears.evals.run.LaunchHost`), so :attr:`holder_id` — a uuid7 minted here — names the process on
    every record it holds. A job is held from its record's first write (:meth:`grant` stamps the lease that write
    carries, :meth:`hold` starts renewing it) to its own terminal write (:meth:`release`).

    Every :attr:`renew_every_s` (:data:`~threetears.evals.schema.JOB_LEASE_RENEWAL_FRACTION` of :attr:`lease_s`) each
    held record is re-read and its lease extended with
    a conditional write. What the read finds is acted on there: a cancel asked of the job is handed to the job's
    ``cancel`` (once), and a record ended by someone else, or a lease that lapsed before it was renewed, stops the
    job through its ``stop`` and releases it — the holder writes nothing more. **A holder whose renewals keep
    failing fences itself**: once its last successful renewal is a whole :attr:`lease_s` old on its own clock, its
    lease has lapsed whatever the store can say, so the job is stopped the same way (and written lost, when the
    store takes the write) rather than left spending past an expiry no reader honours.

    **Renewal never waits on job work.** The store round-trips here (a renewal, an expiry's writes, a record written
    lost, the shutdown's) run on a small pool of this object's own, created when a lease is first held and let go when
    none is, never on the host's blocking executor, which a busy launch's cells fill for longer than a lease. Every
    held lease renews at once, one hop each, so one slow record delays no other. The store is called from that pool's
    threads as it is from the host's: a store must be safe to call from several threads. A renewal that loses its
    conditional writes to the holder's own progress writes is tried again within the interval after a short jittered
    wait (:data:`CONTENDED_BACKOFF_S`), and the holder's own writes (:meth:`write_own`) extend the lease themselves,
    so a renewal that keeps losing to them costs the job nothing.

    **A renewal that lands late says so**: one landing more than one and a half renewal intervals after the lease was
    last extended logs a warning naming how long since, the interval and the lease, how long the renewal waited to be
    scheduled and how long its store call took — so a starved process reads apart from a slow store in the logs.
    """

    def __init__(
        self,
        store: LeaseStore,
        *,
        lease_s: float = DEFAULT_JOB_LEASE_S,
        ids: IdSource | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Bind the leases to the store the records live in.

        Every time a lease is stamped or compared in is the store's
        (:meth:`~threetears.evals.kernel.EvalStorage.store_time`, read on the clock the storage was built with over a
        store that keeps none), so the leases stamp nothing on a clock of their own; ``clock`` only reckons how long
        this process has held a lease without renewing it.

        :param store: Where every held record lives.
        :param lease_s: How long a lease lasts unless renewed, in seconds; renewed every
            :data:`~threetears.evals.schema.JOB_LEASE_RENEWAL_FRACTION` of it.
        :param ids: Where :attr:`holder_id` is minted from, once, here; ``None`` mints it with
            :func:`~threetears.evals.schema.stamps.fresh_id`.
        :param clock: This process's own monotonic clock, in seconds: every reckoning here of how old a lease is — the
            self-fence after a whole lease unrenewed, what is left of it for a renewal's store call, a shutdown's
            deadline, a late renewal's line — reads it, and nothing here reads another. :func:`time.monotonic` by
            default. Injectable so a test drives the holder's time rather than racing it: on wall time a 1-3 s test
            lease lapsed whenever a loaded runner stalled the process for that long. It stamps nothing: the store's
            time, which stamps the expiry every reader honours, is the store's own
            (:meth:`~threetears.evals.kernel.EvalStorage.store_time`); a test drives both. Called from the lease pool's
            threads too, so it must be safe to call from any thread.
        :param sleep: How every wait here passes: the renewal interval, a contended renewal's backoff, and each bound
            on a store call (a renewal's, an expiry's write, a shutdown's losses and its wait for running expiries).
            :func:`asyncio.sleep` by default; a replacement must yield to the loop. Injected beside ``clock``: a test
            that drives the clock must also own the waiting, or a wait would pass in real time against a clock that
            never moves.
        :raises ValueError: ``lease_s`` is not positive.
        """
        if not lease_s > 0:
            raise ValueError(f"a job lease lasts some time; lease_s must be positive, got {lease_s!r}")
        self._store = store
        self._lease_s = float(lease_s)
        self._clock = clock
        self._sleep = sleep
        self._executor: ThreadPoolExecutor | None = None
        self._holder_id = str((fresh_id if ids is None else ids)())
        # The leases one process holds: one per job it runs (tens), so a frozen map rebuilt whole on each hold and
        # release, which a renewal pass reads across its awaits without it moving under it.
        self._held: Mapping[str, _Held] = MappingProxyType({})
        # Records this process let go of — a renewal found them ended by another writer, or the lease lapsed by
        # this process's own count — whose jobs have not yet ended. See fenced.
        self._let_go: frozenset[str] = frozenset()
        self._renewer: asyncio.Task[None] | None = None
        #: Every expiry still writing why its record stopped, each in a task of its own (:meth:`_expiring`), so a
        #: renewer cancelled at shutdown leaves it to finish and :meth:`shut_down` waits for it, within its bound.
        self._expiries: frozenset[asyncio.Task[None]] = frozenset()
        #: Where the leases stand on shutting down (:data:`_Shutdown`), one value: a shutdown under way (from
        #: :meth:`shut_down`'s first step until it closes the pool), during which no lease is held and an expiry
        #: bounds its writes by its deadline and writes its record lost with its cause; then down, during which an
        #: expiry still running makes no store call, and so no new pool nothing would close (:meth:`_expiry_write`),
        #: until a lease is held again.
        self._shutdown: _Shutdown = None
        # The loop the leases are held on (:meth:`hold`), where an own write's bookkeeping is done (:meth:`write_own`).
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def holder_id(self) -> str:
        """The id this process's leases name it by."""
        return self._holder_id

    @property
    def lease_s(self) -> float:
        """How long a lease lasts unless renewed, in seconds."""
        return self._lease_s

    @property
    def renew_every_s(self) -> float:
        """How often every held lease is renewed: :data:`~threetears.evals.schema.JOB_LEASE_RENEWAL_FRACTION` of
        :attr:`lease_s`."""
        return self._lease_s * JOB_LEASE_RENEWAL_FRACTION

    def grant(self, epoch: int = 0) -> JobLease:
        """A fresh lease for a record about to be written: this process, until :attr:`lease_s` from the store's now.

        Blocking: it reads the store's time.

        :param epoch: Which holding of the job the lease is (:attr:`~threetears.evals.schema.JobLease.epoch`): 0 for
            a job starting fresh.
        :return: The lease.
        """
        return _granted(self._holder_id, self._store.store_time(), self._lease_s, epoch)

    def _pool(self) -> ThreadPoolExecutor:
        """The leases' own pool, made when first needed (:meth:`_close_pool` lets it go; the next need makes another)."""
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=LEASE_POOL_WORKERS, thread_name_prefix="eval-lease")
        return self._executor

    def _close_pool(self) -> None:
        """Let the pool go: work already handed to it finishes, and its idle threads exit. Done when no lease is held,
        and when a renewal's call is found stuck in it, which retires it with the stuck thread."""
        pool, self._executor = self._executor, None
        if pool is not None:
            pool.shutdown(wait=False)

    def _lease_on(self, kind: LeasedJobKind[Any], record_id: str, scope_id: str, epoch: int) -> RecordLease[Any]:
        """This process's lease on a job's record, its first write just made under it."""
        return RecordLease(
            holder=self._holder_id,
            epoch=epoch,
            lease_s=self._lease_s,
            load=lambda: self._store.load_job_record(kind.model, record_id, scope_id),
            save=lambda record, token: self._store.save_job_record(_document(record), if_match=token),
            store_time=self._store.store_time,
            lease_of=lambda record: _leased(record).lease,
            with_lease=lambda record, lease: record.model_copy(update={"lease": lease}),
            closed=lambda record: _leased(record).lost is not None or kind.ended(record),
            clock=self._clock,
            sleep=self._sleep,
            renewed_at=self._clock(),
        )

    def write_own[R: EvalDocumentModel](self, stored: R, written: R, save: Callable[[R], None]) -> R:
        """The holder's own conditional write of a record it holds: ``written`` lands through ``save``, keeping the lease.

        ``stored`` is the record as just read, and ``save`` makes the conditional write under the etag read with it,
        raising :class:`~threetears.evals.kernel.ConflictError` on a lost race. When this process holds the record
        and the stored lease names it, the record goes out with the lease **extended as a renewal extends it** (to
        :attr:`lease_s` from the store's now), and once the write lands it counts as a renewal: the lease is reckoned
        extended from when the write was issued, and a cancel asked of the job is handed to it, on the event loop the
        leases are held on. So a job whose own writes keep beating its renewals to the record keeps its lease, and
        hears a cancel. A record this process has let go of refuses every write. A record this process holds whose
        stored lease names another holding — another process, or this one at another epoch, because the job was taken
        up again — refuses the write: this process lets it go and stops its job (unless the write was its ending), and
        nothing is written. Any other record this process does not hold goes out with its lease as stored, and so does a write that ends the job (its lease no longer matters,
        and a cancel would reach a job already over) and one made while the lease was extended under half a renewal
        interval ago (no renewal is due, so the store's clock is not read for it: a job ticking fast pays that
        round-trip at most twice an interval).

        A lease the store's clock reads lapsed is never revived: the record is written lost, as a renewal writes it,
        this process lets it go and stops its job, and nothing is written. Only a resume continues the job, under a
        new lease at the next epoch (:func:`~threetears.evals.run.resume.take_up_run`). A store clock that cannot be read
        leaves the lease as stored, logged: the write it was only to extend still lands.

        Blocking: call it off the event loop, as every store call is.

        :param stored: The record as read for this write.
        :param written: The record as the job writes it; its lease is replaced.
        :param save: Makes the conditional write of the record handed to it.
        :return: The record as written.
        :raises JobFenced: This process let go of the record (:meth:`let_go`), or the lease has lapsed by the store's
            time, or has passed to another holding of the job (another process, or another epoch) while this process
            holds the record; nothing was written.
        :raises ConflictError: ``save`` lost its race.
        :raises StorageError: ``save`` failed.
        """
        leased = _leased(stored)
        if leased.id in self._let_go:
            raise JobFenced(f"job '{leased.id}': this process let go of its lease; it writes nothing more")
        held = self._held.get(leased.id)
        lease = leased.lease
        if held is not None and lease is not None and held.lease.passed(lease):
            self._fence_passed(held, lease, ending=held.kind.ended(written))
            raise JobFenced(
                f"{held.kind.name} job '{leased.id}': its lease passed to process {lease.holder} at epoch "
                f"{lease.epoch}; this holding (epoch {held.lease.epoch}) writes nothing more"
            )
        issued = self._clock()  # before the store's time is read for the extension, as a renewal's is
        extended: JobLease | None = None
        if (
            held is not None
            and lease is not None
            and not held.kind.ended(written)
            and issued - held.lease.renewed_at >= self.renew_every_s / 2
        ):
            try:
                now = self._store.store_time()
            # prawduct:ok-broad-except — the clock read only extends the lease; whatever failed it, the write still lands
            except Exception as unread:
                # NOSILENT: the write carries the lease as stored, as an own write did before it extended one; the
                # renewals keep the lease as they did then, and this line says the extension was skipped and why.
                contain(
                    unread,
                    log=log,
                    what=(
                        f"eval.job_lease {held.kind.name}={leased.id} scope={leased.scope_id}: the store's time could "
                        "not be read to extend the lease on the job's own write; the write carries it as stored"
                    ),
                    level="warning",
                )
            else:
                if lease_lapsed(leased, now):
                    self._fence_lapsed(held)
                    raise JobFenced(
                        f"{held.kind.name} job '{leased.id}': its lease lapsed at {lease.expires_at} by the store's "
                        "time; it writes nothing more"
                    )
                extended = held.lease.granted(now)
        out = written.model_copy(update={"lease": extended if extended is not None else lease})
        save(out)
        if held is not None and extended is not None:
            asked = (
                _CancelAsked(leased.cancel_requested_at, leased.cancel_request_reason)
                if leased.cancel_requested_at is not None
                else None
            )
            self._on_loop(self._renewed_by_own_write, held, issued, asked)
        return out

    def _fence_passed(self, held: _Held, lease: JobLease, *, ending: bool) -> None:
        """Let go of a record whose stored lease names another holding, and stop its job on the loop unless the refused
        write was its ending. Nothing is written: the record is the other holding's. Called off the loop, from
        :meth:`write_own`."""
        self.let_go(held.record_id)
        log.warning(
            "eval.job_lease %s=%s scope=%s: its lease passed to process %s at epoch %d (this holding: epoch %d) — "
            "stopping it",
            held.kind.name,
            held.record_id,
            held.scope_id,
            lease.holder,
            lease.epoch,
            held.lease.epoch,
        )
        if not ending:
            self._on_loop(held.stop)

    def _fence_lapsed(self, held: _Held) -> None:
        """Let go of a record whose lease its own write found lapsed by the store's time, write it lost as a renewal
        does, and stop its job on the loop — asked first, so a loss write that raises never keeps the job running.
        Called off the loop, from :meth:`write_own`."""
        self.let_go(held.record_id)
        log.warning(
            "eval.job_lease %s=%s scope=%s: its own write found its lease lapsed by the store's time — stopping it",
            held.kind.name,
            held.record_id,
            held.scope_id,
        )
        self._on_loop(held.stop)  # first: the loss write below may raise, and the job must stop regardless
        try:
            settle_job_record(self._store, held.kind, held.record_id, held.scope_id)
        except (ConflictError, StorageError) as unsettled:
            # The job is let go of and stopped regardless, and its lapsed lease reads lost to every reader, the first
            # of which writes the loss this write could not.
            contain(
                unsettled,
                log=log,
                what=(
                    f"eval.job_lease {held.kind.name}={held.record_id} scope={held.scope_id}: the loss could not be "
                    "written here; the next reader writes it"
                ),
                level="warning",
            )

    def _on_loop(self, callback: Callable[..., object], *args: object) -> None:
        """Run ``callback(*args)`` on the loop the leases are held on: now when called there, else as soon as it can."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return  # nothing is held on a loop that is gone: there is nothing to keep or stop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            callback(*args)
            return
        try:
            loop.call_soon_threadsafe(callback, *args)
        except RuntimeError as closed:
            # The loop closed between the check above and the call: a process shutting down. Dropping the callback
            # is safe — it only counts a lease renewed (left counted older than it is) or stops a job the shutdown is
            # stopping — and the write that posted it has landed, so it must not read as failed.
            contain(
                closed, log=log, what="eval.job_lease bookkeeping dropped: the event loop had closed", level="warning"
            )

    def _renewed_by_own_write(self, held: _Held, issued: float, asked: _CancelAsked | None) -> None:
        """Count a landed extending own write as a renewal, on the loop: from when it was issued, and with the cancel
        asked of the job, if any, handed to it once."""
        if self._held.get(held.record_id) is not held:
            return  # released or let go since: its job has ended, or no longer holds it
        self._renewed(held, issued)
        if asked is not None:
            self._act_on(held, "cancel", asked, self.renew_every_s)

    @staticmethod
    def _renewed(held: _Held, issued: float) -> None:
        """Reckon ``held``'s lease extended by a write issued at ``issued``, clearing the last renewal failure."""
        held.lease.extended_at(issued)
        held.last_failure = None

    def holds(self, record_id: str) -> bool:
        """Whether this process holds ``record_id``'s lease."""
        return record_id in self._held

    def hold(
        self,
        kind: LeasedJobKind[Any],
        record_id: str,
        scope_id: str,
        *,
        cancel: Callable[[str | None], object],
        stop: Callable[[], object],
        epoch: int = 0,
    ) -> None:
        """Start renewing a record's lease — its first write carried one from :meth:`grant` — until it is released.

        Called on the event loop, which the renewal task runs on.

        :param kind: The record's type.
        :param record_id: The record — also the job's id in the manager.
        :param scope_id: Its scope.
        :param cancel: Asks the job to stop, given the reason asked; called once for each cancel request a renewal finds
            on its record (each operator's ``job_cancel``, from any process), so a job whose rule reads a further cancel
            otherwise (a run's: the first drains, a further one cuts) hears each.
        :param stop: Stops the job at once; called when a renewal finds its record ended by another or its lease
            lapsed or passed to another holding, after which the job's writes are refused.
        :param epoch: The epoch of the lease :meth:`grant` gave the record's write; a stored lease at another epoch has
            passed from this holding.
        :raises ConflictError: A shutdown is under way (:meth:`shut_down`): it has already taken the leases it ends
            lost, so a lease held now would be renewed past it, its job never written lost. Nothing is held; the
            record reads lost once the lease its write carried lapses.
        """
        if isinstance(shutting := self._shutdown, _ShuttingDown):
            raise ConflictError(
                f"{kind.name} job '{record_id}' was not started: this process is shutting down ({shutting.cause}), "
                "and holds no new lease while it does",
                remedy="start it again once the process has restarted, or on another process",
            )
        self._held = MappingProxyType(
            {
                **self._held,
                record_id: _Held(
                    kind=kind,
                    record_id=record_id,
                    scope_id=scope_id,
                    cancel=cancel,
                    stop=stop,
                    lease=self._lease_on(kind, record_id, scope_id, epoch),
                ),
            }
        )
        self._shutdown = None  # held again after a shutdown ended: the leases live on past it
        self._loop = asyncio.get_running_loop()
        if self._renewer is None or self._renewer.done():
            self._renewer = asyncio.create_task(self._renew_while_held(), name="eval-job-leases")

    def release(self, record_id: str) -> None:
        """Stop renewing a record's lease: its job has written its own ending. Idempotent."""
        self._drop_held(record_id)

    def _drop_held(self, record_id: str) -> _Held | None:
        """Stop holding ``record_id``'s lease, the held map rebuilt whole without it; the lease it held, if any."""
        held = self._held.get(record_id)
        if held is not None:
            self._held = MappingProxyType({key: value for key, value in self._held.items() if key != record_id})
        return held

    def let_go(self, record_id: str) -> None:
        """Give a record's lease up as lost: stop renewing it, and refuse every later write of it from this process.

        Done here when a renewal finds the record ended by another writer or its lease lapsed by this process's own
        count, and by a job that finds its record lost at its own write. From then until the job ends
        (:meth:`forget`), :meth:`fenced` answers ``True``, and every job kind's own writes — a run's status, a
        held record's write (:func:`write_held_record`), a check before spending (:func:`require_held`) — are
        refused by it. Idempotent.

        :param record_id: The record.
        """
        self._drop_held(record_id)
        if record_id not in self._let_go:
            self._let_go = self._let_go | {record_id}

    def fenced(self, record_id: str) -> bool:
        """Whether this process let go of ``record_id``'s lease (:meth:`let_go`) and its job has not yet ended.

        A held lease whose last successful renewal is a whole :attr:`lease_s` old is fenced too, before its own
        renewal task gets to :meth:`_expire` it: each record renews in a task of its own, so a job stopped by
        another record's expiry (a launch cancelling its runs) would otherwise write its own ending past a lease
        that has lapsed by this process's count.
        """
        if record_id in self._let_go:
            return True
        held = self._held.get(record_id)
        return held is not None and held.lease.outlived()

    def forget(self, record_id: str) -> None:
        """Forget a record this process let go of: its job has ended, and writes nothing more. Idempotent."""
        if record_id in self._let_go:
            self._let_go = self._let_go - {record_id}

    async def _renew_while_held(self) -> None:
        """Renew every held lease each interval, each in a task of its own, until none is held and none is renewing.

        A record whose renewal is still running (a slow round-trip) is not started again, and delays no other. A
        renewal is itself given only what is left of its lease (:meth:`_renew_one`), so one that never returns still
        ends, and its record is expired.

        **A renewal still running is waited for, though nothing is held any more.** An expiry (:meth:`_expire`) lets
        go of its record first, then writes why and stops the job: when that was the last record held, cancelling it
        here would leave the job fenced off its record and never stopped, spending on with nothing to end it. Every
        renewal is bounded (its store call by what is left of the lease, each of an expiry's writes by a lease), so
        the wait ends.
        """
        renewing: dict[str, asyncio.Task[None]] = {}
        try:
            while self._held or renewing:
                await self._sleep(self.renew_every_s)
                for record_id, task in list(renewing.items()):
                    if task.done():
                        del renewing[record_id]
                        self._log_renewal_fault(record_id, task)
                due = self._clock()
                for record_id, held in list(self._held.items()):
                    if record_id not in renewing:
                        renewing[record_id] = asyncio.create_task(
                            self._renew_one(record_id, held, due), name=f"eval-job-lease-{record_id}"
                        )
        finally:
            for task in renewing.values():
                task.cancel()
            self._close_pool()

    @staticmethod
    def _log_renewal_fault(record_id: str, task: asyncio.Task[None]) -> None:
        """Log a renewal task that ended by raising, which nothing else awaits."""
        if not task.cancelled() and task.exception() is not None:
            # NOSILENT: logged here; the next interval starts the record's renewal again
            log.error("eval.job_lease renewal of %s raised", record_id, exc_info=task.exception())

    async def _renew_one(self, record_id: str, held: _Held, due: float) -> None:
        """Renew one held lease, due at ``due`` (monotonic), and act on what the renewal found.

        A renewal that lost every conditional write to the holder's own writes is tried again after a short jittered
        wait, a few times, before it is left to the next interval. **The store call is bounded by what is left of the
        lease** by this holder's own count: one that has not returned by then counts as a failed renewal for a whole
        lease and expires the record (:meth:`_expire`) whether or not the call ever returns, its fault naming the
        hung renewal — unless the job's own writes extended the lease while it hung (:meth:`write_own`). The call's
        worker thread is left to finish on its own, and **no second renewal of the record is sent while it is stuck**.
        The pool it is stuck in is retired (:meth:`_close_pool`): it takes no new work, and the next renewal of any
        record makes a fresh one, so a stuck call costs one abandoned thread, never a slot of the live pool, however
        many hangs a long-lived process meets. While the call stays stuck, the record is kept by its job's own writes,
        each interval logging that it is stuck; with none, it is expired once the lease is a whole lease unextended.
        """
        if held.stuck_call is not None:
            if not held.stuck_call.done():
                await self._while_stuck(held)
                return
            held.stuck_call = None
        for round_ in range(CONTENDED_RENEWAL_RETRIES + 1):
            issued = self._clock()
            started = issued
            verdict: _RenewalVerdict | None = None
            asked: _CancelAsked | None = None
            # The store call gets only what is left of the lease by this holder's own count: a call that never
            # returns must not keep the record from being expired (_expire), as the check below only runs once it has.
            hung = False
            pool: ThreadPoolExecutor | None = None
            call: Future[tuple[float, _RenewalVerdict, _CancelAsked | None]] | None = None
            waiting: asyncio.Future[tuple[float, _RenewalVerdict, _CancelAsked | None]] | None = None
            try:
                if (
                    held.lease.left() > 0
                ):  # none left: the lease is already unrenewed for a whole lease, and the last failure says why
                    pool = self._pool()
                    call = pool.submit(contextvars.copy_context().run, self._renew, held)
                    waiting = asyncio.wrap_future(call)
                    hung = not await held.lease.within(waiting)
                    if hung:
                        raise TimeoutError
                    started, verdict, asked = waiting.result()
            # prawduct:ok-broad-except — a failed renewal is retried next interval; the lease outlives two failures
            except Exception as error:
                if hung and call is not None and not call.done():
                    held.stuck_call, held.stuck_since = call, issued
                    if self._executor is pool:
                        self._close_pool()  # retired: the stuck thread is abandoned with it, the next need makes another
                # The store's own error when it raised one; a hung call is named as such, not as the timeout's
                # cancellation. Only a renewal that lost every write (a "contended" verdict, never an exception) is
                # a lost race.
                failed: Exception = (
                    TimeoutError(
                        f"the renewal's store call had not returned in the {spell_declared(self._lease_s)}s of the lease it was renewing"
                    )
                    if hung
                    else error
                )
                # NOSILENT: retried next interval; the verdict stays None, so failures lasting a whole lease stop
                # the job as lost (_expire), with this failure written on its record as a fault.
                # Not written on the record here: the renewal IS this process's write of the record, and the
                # store just failed it. Kept on the hold instead, and written on the record if the failures go
                # on to cost the lease (_expire); one a later renewal recovers from cost the job nothing.
                held.last_failure = f"{type(failed).__name__}: {failed}"
                contain(
                    failed,
                    log=log,
                    what=(
                        f"eval.job_lease renewal failed {held.kind.name}={record_id} scope={held.scope_id} "
                        f"— retried in {spell_declared(self.renew_every_s)}s"
                    ),
                    level="error",
                )
                # the error's traceback holds this frame, which holds it (``failed``) and the futures that hold it:
                # let go, or the two are a cycle only a full collection frees, with every local of every frame in it
                del failed
                call = waiting = None
            if self._held.get(record_id) is not held:
                return  # released while the renewal ran: its job wrote its own ending
            if verdict in ("renewed", "cancel"):
                self._log_if_late(held, due, issued, started, self._clock())
                self._renewed(held, issued)
            elif verdict in (None, "contended") and held.lease.outlived():
                # Not renewed — failed, hung, or every write lost its race — for a whole lease. A hung call's deadline
                # was the lease as it stood when the call began; the job's own writes may have extended it since
                # (write_own), and then the lease is not lost, and the next interval renews it again.
                await self._expiring(held)
                return
            wait = 0.0
            if verdict == "contended" and round_ < CONTENDED_RENEWAL_RETRIES:
                low, high = CONTENDED_BACKOFF_S
                cap = self.renew_every_s / 4
                wait = random.uniform(min(low, cap / 2), min(high, cap))
            if verdict is not None:
                self._act_on(held, verdict, asked, wait or self.renew_every_s)
            if not wait:
                return
            await self._sleep(wait)
            due = self._clock()
            if self._held.get(record_id) is not held:
                return

    async def _while_stuck(self, held: _Held) -> None:
        """A renewal of ``held`` is due while its last one's store call is still stuck: send none. Expire the record once
        its lease is a whole lease unextended, as any record no renewal reaches; otherwise its job's own writes are
        keeping it, and the stuck call is logged."""
        now = self._clock()
        stuck = TimeoutError(
            f"the renewal's store call has not returned in {round_half_even(now - held.stuck_since, 1)}s; no second renewal is sent "
            "while it is stuck, and its lease-pool thread was abandoned with the pool it ran on"
        )
        if held.lease.outlived():
            held.last_failure = f"{type(stuck).__name__}: {stuck}"
            await self._expiring(held)
            return
        # NOSILENT: the job's own writes are keeping the lease (write_own); this line names the call still stuck.
        contain(
            stuck,
            log=log,
            what=(
                f"eval.job_lease {held.kind.name}={held.record_id} scope={held.scope_id}: renewal stuck — kept by "
                "the job's own writes"
            ),
            level="warning",
        )

    def _log_if_late(self, held: _Held, due: float, issued: float, started: float, landed: float) -> None:
        """Log a renewal landing more than one and a half intervals after the lease was last extended.

        The line separates the ways a renewal runs late: the loop's wait (from when it was due to when the loop sent
        it) and the pool's wait (from then to when a lease-pool thread started it) are a starved or crowded process;
        the store call (from then until it returned) is a slow store.
        """
        since = landed - held.lease.renewed_at
        if since <= 1.5 * self.renew_every_s:
            return
        log.warning(
            "eval.job_lease %s=%s scope=%s renewal landed late: %.1fs since the lease was last extended, against a "
            "%.1fs renewal interval and a %.1fs lease; the loop's wait %.2fs, the lease pool's wait %.2fs, the store "
            "call %.2fs",
            held.kind.name,
            held.record_id,
            held.scope_id,
            since,
            self.renew_every_s,
            self._lease_s,
            issued - due,
            started - issued,
            landed - started,
        )

    async def _expiring(self, held: _Held) -> None:
        """Expire ``held`` (:meth:`_expire`) in a task of its own, shielded from the renewal that found it lapsed.

        An expiry lets go of its record first, then writes why and stops the job. A renewal cancelled partway through
        one (the renewer cancelled at shutdown, which cancels every renewal it started) would leave the record let go
        and so skipped by :meth:`shut_down`'s pass, its fault unwritten and its job never stopped, to read lost later
        by lapse with no cause. Shielded, the expiry runs on to its end, which is bounded (each of its two writes by a
        lease, and by a shutdown's deadline once one is under way), and :meth:`shut_down` waits for every one still
        running, within its own bound.
        """
        expiry = asyncio.create_task(self._expire(held), name=f"eval-job-lease-expiry-{held.record_id}")
        self._expiries = self._expiries | {expiry}
        expiry.add_done_callback(self._expiry_done)
        await asyncio.shield(expiry)

    def _expiry_done(self, expiry: asyncio.Task[None]) -> None:
        """Forget an expiry that ended, and retrieve what it raised: the renewal that started it may have been
        cancelled since (a shutdown cancels every renewal), so nothing else would, and its failure would surface only
        as an unretrieved-exception warning at collection, if ever."""
        self._expiries = self._expiries - {expiry}
        if expiry.cancelled():
            return
        raised = expiry.exception()
        if raised is None:
            return
        if not isinstance(raised, Exception):
            # Not a failure this boundary may absorb (a KeyboardInterrupt, a SystemExit): stated, never contained.
            log.critical("eval.job_lease expiry %s raised %r", expiry.get_name(), raised, exc_info=raised)
            return
        # NOSILENT: an expiry's writes contain their own failures, so this is what stopping its job raised; the job
        # is fenced off its record regardless (let go when the expiry began), and the record reads lost by its lease.
        contain(
            raised,
            log=log,
            what=f"eval.job_lease expiry {expiry.get_name()} raised; its record stays let go and reads lost by its lease",
            level="error",
        )

    async def _expiry_write[T](self, call: Callable[..., T], *args: object) -> T:
        """One of an expiry's store writes (:meth:`_expire`), bounded by a lease, and once a shutdown is under way also
        by what is left of the shutdown's bound, so an expiry never holds a shutdown past it.

        :raises TimeoutError: The bound passed before the write returned, or had passed before it was made — the
            shutdown had ended its wait and closed the pool, which an expiry never re-opens (nothing would close it).
        """
        bound = self._lease_s
        if isinstance(shutting := self._shutdown, _ShuttingDown):
            bound = min(bound, shutting.deadline - self._clock())
        if isinstance(shutting, _Down) or bound <= 0:
            raise TimeoutError(
                "the process's shutdown had ended its wait for this expiry before the write was made, and closed the "
                "lease pool; no store call is made after it"
            )
        # A hung store must not keep the job from stopping.
        writing = asyncio.ensure_future(run_blocking(self._pool(), call, *args))
        try:
            if not await _returned_within(self._sleep, writing, bound):
                raise TimeoutError
            return writing.result()
        finally:
            # it holds the write's error, which raises through this frame: let go, or error -> traceback -> this
            # frame -> future -> error is a cycle only a full collection frees, with every local of every frame in it
            del writing

    async def _expire(self, held: _Held) -> None:
        """Stop a job whose renewals have failed for a whole lease: its lease has lapsed by this process's own count.

        Every reader may already read it lost, and the next one to look writes so — so the holder stops at once
        rather than spend past an expiry it cannot extend. It writes the loss itself when it can (the store may be
        what failed); either way the job's own writes are refused from here on (:meth:`let_go`), even once the
        store recovers.

        **Why it stopped is written on the record**, whatever its kind: a ``faults`` entry naming the last renewal's
        error (or that every renewal lost its race), so the loss a reader writes later reads with its cause beside
        it, rather than as a process that simply went away. Written before the loss, conditionally and without
        moving the lease, so a store refusing only renewals takes it — and in ``faults`` rather than the record's
        ending (a run's ``error_details`` included), because the loss writes a sweep's ``detail`` or an attempt's
        ``error`` over, and a run's own faults are its work's, not its lease's. A write that fails is logged with
        both errors.

        **During a shutdown** (:meth:`shut_down`) the loss written is the shutdown's, with its cause, so the record
        ends at once with both its cause and why; each write is bounded by what is left of the shutdown's bound, and
        the job is stopped however the expiry ends, a cancelled one included.
        """
        self.let_go(held.record_id)
        why = (
            f"the last renewal failed: {held.last_failure}"
            if held.last_failure is not None
            else f"every renewal lost its race to another writer, {LEASE_WRITE_ATTEMPTS} times each"
        )
        log.error(
            "eval.job_lease %s=%s scope=%s could not be renewed for %gs, its whole lease — stopping it as lost (%s)",
            held.kind.name,
            held.record_id,
            held.scope_id,
            self._lease_s,
            why,
        )
        entry = (
            f"job lease: its holder, process {self._holder_id}, could not renew it for {spell_declared(self._lease_s)}s, its "
            f"whole lease, and stopped the job — {why}"
        )
        # The stop is in a ``finally``: the two writes are awaits, and a cancel landing on either (a slow store, a
        # loaded machine) must not skip it, or the job runs on, spending, past a lease it already gave up. The
        # renewer never cancels an expiry — it waits for a running renewal though nothing is held
        # (:meth:`_renew_while_held`), and the expiry runs in a task of its own, shielded (:meth:`_expiring`) — but
        # a shutdown whose bound passes cancels it (:meth:`_let_expiries_finish`), as does a loop tearing down; this
        # stop is what still ends the job then.
        try:
            await self._write_why_and_loss(held, why, entry)
        finally:
            held.stop()

    async def _write_why_and_loss(self, held: _Held, why: str, entry: str) -> None:
        """An expiry's two writes (:meth:`_expire`): the fault saying why, then the loss — the lapse a reader would
        write, or, while a shutdown is under way, the shutdown's own loss, so the record ends at once with a stated
        cause rather than reading ``running`` until its lease lapses by the store's clock."""
        try:
            await self._expiry_write(_note_fault, self._store, held.kind, held.record_id, held.scope_id, entry)
        # prawduct:ok-broad-except — the store may be what failed; logged with the renewal failure it was to record
        except Exception as unwritten:
            # NOSILENT: the job is still fenced and stopped, and its record still reads lost; only the cause it
            # was to carry is missing, because the store that would hold it is what failed, so it is logged whole.
            contain(
                unwritten,
                log=log,
                what=(
                    f"eval.job_lease {held.kind.name}={held.record_id} scope={held.scope_id}: why it was stopped "
                    f"could not be written on its record either; the renewal failure: {why}"
                ),
                level="error",
            )
        try:
            if isinstance(shutting := self._shutdown, _ShuttingDown):
                await self._expiry_write(self._end_lost, held, shutting.cause)
            else:
                await self._expiry_write(settle_job_record, self._store, held.kind, held.record_id, held.scope_id)
        # prawduct:ok-broad-except — the store may be what failed; the record reads lost to the next reader regardless
        except Exception as unsettled:
            # NOSILENT: the job is fenced and stopped regardless, and its lapsed lease reads lost to every
            # reader, the first of which writes the loss this write could not.
            contain(
                unsettled,
                log=log,
                what=(
                    f"eval.job_lease {held.kind.name}={held.record_id} scope={held.scope_id}: the loss could not be "
                    f"written here; the next reader writes it. The renewal failure: {why}"
                ),
                level="error",
            )

    async def end_lost(self, record_id: str, cause: str) -> bool:
        """Stop renewing a held record and write it lost with ``cause``, unless it has already ended.

        For the job manager's task boundary: a task whose work raised past its own ending leaves its record
        unended, and released, it would read lost only once its lease lapsed — with a cause saying its process went
        away, when the process knows exactly why. Written as a shutdown writes it (the record's own lost ending,
        no lease, conditionally), so a record the work did end keeps that ending.

        :param record_id: The record — the job's id in the manager.
        :param cause: The loss's cause, in a poll's words.
        :return: Whether it was written; ``False`` for a record this process does not hold, or one already ended.
        :raises ConflictError: The record kept changing while it was being written.
        :raises StorageError: A read or write failed.
        """
        held = self._drop_held(record_id)
        if held is None:
            return False
        return await run_blocking(self._pool(), self._end_lost, held, cause)

    def delivered(self, record_id: str) -> str | None:
        """The cancel request last handed to a held job (its ``cancel_requested_at``), or ``None``: what the job's own
        rule reads to count one request once, however many ways it arrives.

        :param record_id: The job's record.
        :return: The request, or ``None`` where none was handed over or the record is not held here.
        """
        held = self._held.get(record_id)
        return held.delivered if held is not None else None

    def _act_on(self, held: _Held, verdict: _RenewalVerdict, asked: _CancelAsked | None, retry_in_s: float) -> None:
        """Do what a renewal found: deliver each cancel request once, or release and stop a job fenced off its record.

        ``retry_in_s`` is the true wait before a contended renewal is tried again.
        """
        if verdict == "cancel" and asked is not None and asked.requested not in held.handed:
            held.delivered = asked.requested
            held.handed = held.handed | {asked.requested}
            log.info(
                "eval.job_lease cancel asked of %s=%s scope=%s reason=%s",
                held.kind.name,
                held.record_id,
                held.scope_id,
                asked.reason,
            )
            held.cancel(asked.reason)
        elif verdict == "ended":
            self.release(held.record_id)
        elif verdict == "fenced":
            self.let_go(held.record_id)
            log.warning(
                "eval.job_lease %s=%s scope=%s lost its lease — stopping it; its record answers how it ended",
                held.kind.name,
                held.record_id,
                held.scope_id,
            )
            held.stop()
        elif verdict == "contended":
            log.warning(
                "eval.job_lease %s=%s scope=%s renewal lost %d races — tried again in %.1fs",
                held.kind.name,
                held.record_id,
                held.scope_id,
                LEASE_WRITE_ATTEMPTS,
                retry_in_s,
            )

    def _renew(self, held: _Held) -> tuple[float, _RenewalVerdict, _CancelAsked | None]:
        """Renew one held lease: the blocking half of a renewal, one worker hop.

        :return: When the worker started it (on the leases' own clock), the verdict, and the cancel request the renewal's
            read found, when one was asked.
        """
        started = self._clock()
        return (started, *self._renewal_round_trips(held))

    def _renewal_round_trips(self, held: _Held) -> tuple[_RenewalVerdict, _CancelAsked | None]:
        """A renewal's reads and conditional writes: the verdict, and the cancel request its read found, when one was
        asked."""
        answer = held.lease.extend()
        if answer.state == "contended":
            return "contended", None
        if answer.state == "closed" and answer.read is not None and _leased(answer.read).lost is None:
            return "ended", None
        if answer.state == "lapsed":
            # This process's lease, past its own expiry: gone, whoever has noticed. Written lost here as any reader
            # would, so this holder's later writes are refused by the record rather than by its own memory.
            settle_job_record(self._store, held.kind, held.record_id, held.scope_id)
        if answer.state != "done" or answer.read is None:
            return "fenced", None
        leased = _leased(answer.read)
        if leased.cancel_requested_at is None:
            return "renewed", None
        return "cancel", _CancelAsked(leased.cancel_requested_at, leased.cancel_request_reason)

    async def shut_down(
        self,
        cause: str = _SHUTDOWN_CAUSE,
        *,
        within: float | None = None,
        then: Callable[[], object] | None = None,
    ) -> list[str]:
        """End every job this process holds as lost, releasing each lease, and stop renewing — all within ``within``.

        Called by a graceful shutdown BEFORE the jobs are cancelled: each record then reads lost with ``cause`` at
        once, in every process, rather than ``running`` until its lease lapses, and the jobs' own endings, written
        as they unwind, are refused. **The losses are written together and get half the bound**: once every one has
        landed, or once half of ``within`` has passed, ``then`` is called — the caller cancels its jobs there — so a
        store that hangs never keeps a job spending past that. A loss the store has not taken by then is logged and
        left out of what this returns; its job, not fenced, writes its own ending as it unwinds when the store takes
        it, and otherwise reads lost once its lease lapses.

        **An expiry already running is let finish, within what is left of the bound** (:meth:`_expiring`): its
        record, let go when the expiry began, is not this pass's to write, and the expiry writes why it stopped (a
        fault naming its true cause) and then the record lost with ``cause``, so it ends at once with both. Each of
        its writes is bounded by the shutdown's deadline as well as by a lease, and an expiry still running at the
        deadline is cancelled, its job stopped, its cause logged; its record then reads lost once its lease lapses.
        Nothing here waits past ``within``, and after it no expiry makes a store call (the pool is closed and
        stays closed until a lease is held again). **No lease is held while it runs**: :meth:`hold` refuses one, naming
        this shutdown, since the leases this pass ends were taken at its start and a lease held after would be renewed
        past it with its job never written lost; once it ends, however it ends (raised or cancelled included, logged), the
        next hold opens the leases again.

        :param cause: The loss's cause.
        :param within: The bound on the whole shutdown, in seconds: the caller's shutdown timeout. ``None`` for two
            leases and a renewal interval, an expiry's own bound.
        :param then: Called once, when the losses have been written or half the bound has passed (and however this
            ends): where the caller cancels its jobs. ``None`` for a caller with nothing to cancel.
        :return: The records written lost; one already ended, one an expiry was stopping, or one whose write failed
            or outlasted its half of the bound (logged), is not among them.
        """
        bound = within if within is not None else 2 * self._lease_s + self.renew_every_s
        deadline = self._clock() + bound
        self._shutdown = _ShuttingDown(cause=cause, deadline=deadline)
        # Every held lease is the shutdown's from its first step, before it awaits anything: cut short at any await, it
        # leaves no lease held for a later hold's renewer to renew.
        held, self._held = list(self._held.values()), MappingProxyType({})
        cut_short: BaseException | None = None
        try:
            try:
                if (renewer := self._renewer) is not None:
                    self._renewer = None
                    renewer.cancel()
                    await asyncio.wait({renewer})  # its own teardown cancels its renewals and awaits nothing
                ended = await self._write_losses(held, cause, bound / 2)
            finally:
                if then is not None:
                    then()
            await self._let_expiries_finish(deadline)
        except BaseException as stopped:
            cut_short = stopped
            raise
        finally:
            # Down however it ended: a shutdown that raised or was cancelled must not leave every later hold refused.
            why = None if cut_short is None else f"{type(cut_short).__name__}: {cut_short}"
            self._shutdown = _DOWN
            self._close_pool()
            if why is not None:
                log.error(
                    "eval.job_lease shutdown (%s) was cut short (%s): a lease it had not yet written lost reads lost "
                    "once it lapses, and the next lease held opens the leases again",
                    cause,
                    why,
                )
        return ended

    async def _write_losses(self, held: Sequence[_Held], cause: str, bound: float) -> list[str]:
        """Write every record in ``held`` lost with ``cause``, together, within ``bound`` seconds; those written.

        One record's failed write never keeps the rest from theirs, and one the store has not taken within the bound
        is left to its job's own ending: both are logged, and neither is among those returned.
        """

        async def lose(one: _Held) -> bool:
            # The pool is asked for as the write is made: the renewer's teardown may have retired the one before it.
            return await run_blocking(self._pool(), self._end_lost, one, cause)

        writes = [asyncio.ensure_future(lose(one)) for one in held]
        if not writes:
            return []
        late = await _pending_after(self._sleep, writes, bound)  # the leases' own sleep bounds it, not the loop's clock
        for write in late:
            write.cancel()  # its store call runs on in its thread; nothing awaits what it returns
        ended: list[str] = []
        for one, write in zip(held, writes, strict=True):
            if write in late:
                failed: BaseException | None = TimeoutError(
                    f"the store had not taken the write within {spell_declared(bound)}s, half the "
                    "shutdown's bound, and the job is cancelled without waiting longer"
                )
            else:
                failed = write.exception()
            if failed is None:
                if write.result():
                    ended.append(one.record_id)
                continue
            if not isinstance(failed, Exception):
                raise failed
            # NOSILENT: the record is left out of the records this returns as written lost, which is true; the
            # failed write IS the write of this record, so nothing is left to carry the error, and its job, not
            # fenced, writes its own ending as it unwinds — or it reads lost once its lease lapses.
            contain(
                failed,
                log=log,
                what=(
                    f"eval.job_lease shutdown could not write {one.kind.name}={one.record_id} "
                    f"scope={one.scope_id} lost — it reads lost once its lease lapses"
                ),
                level="error",
            )
        return ended

    async def _let_expiries_finish(self, deadline: float) -> None:
        """Wait for every expiry still running, an expiry a renewal started meanwhile included, until ``deadline``
        (the leases' own clock); cancel any still running then, which stops its job, and log it with what its record
        lacks."""
        while self._expiries and (left := deadline - self._clock()) > 0:
            await _pending_after(self._sleep, list(self._expiries), left)
        for expiry in set(self._expiries):
            expiry.cancel()
            log.error(
                "eval.job_lease shutdown: the expiry %s was still running when the shutdown's bound ended; cancelled, "
                "which stops its job. Its cause is in the line it logged as it began, and its record, without the "
                "writes it had not made, reads lost once its lease lapses",
                expiry.get_name(),
            )

    def _end_lost(self, held: _Held, cause: str) -> bool:
        """Write one held record lost with ``cause`` and no lease, unless it has ended or its lease has passed to another
        holding; whether it was written.

        A record whose lease has passed is another holding's to end, so nothing is written, and this process lets it
        go (:meth:`let_go`): its job, unwinding after this, must not write its own ending, its completeness or anything
        else over the newer holding's record, and no loss on the record will refuse those writes for it.
        """

        def lost(record: Any) -> Any:
            # The loss keeps the epoch it was held at: a take-up holds a higher one.
            loss = JobLoss(at=self._store.store_time().isoformat(), cause=cause, epoch=held.lease.epoch)
            return held.kind.end_lost(record, loss, self._store)

        released = held.lease.release(lost)
        if released.state == "passed":
            self.let_go(held.record_id)
        if released.state != "contended":
            return released.state == "done"
        raise ConflictError(
            f"{held.kind.name} job '{held.record_id}' kept changing while being ended at shutdown",
            remedy="read it again with job_poll once the process has stopped",
        )


__all__ = [
    "ANALYSIS_JOB",
    "LEASE_WRITE_ATTEMPTS",
    "RUN_JOB",
    "SWEEP_JOB",
    "JobLeases",
    "LeaseAnswer",
    "LeaseState",
    "LeasedJobKind",
    "RecordLease",
    "lease_lapsed",
    "note_job_fault",
    "read_to_take_up",
    "reopened_job_fields",
    "request_job_cancel",
    "require_held",
    "settle_job_record",
    "taken_up_meanwhile",
    "write_held_record",
    "write_reopened",
]
