"""The steps the blind read's door and the claim read's take alike, over whichever document each keeps.

Both doors (:mod:`threetears.evals.ops.blind_reads`, :mod:`threetears.evals.ops.claim_reads`) draw a read under a seed
nobody chose, keep it as one durable document that people answer at once, close it once, and have a model work on it in
a job the read names. How a read is loaded, written back when another answer landed meanwhile, refused once closed,
counted among the earlier draws of its population and claimed by a job is here once, so a fix to a step reaches both. What
each read is, what makes two draws one population, and the words a refusal uses are the door's own
(:class:`ReadDoor`'s fields).
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from threetears.evals.kernel.errors import ConflictError, NotFoundError
from threetears.evals.kernel.host.eval_host import EvalHost
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.kernel.storage import EvalStorage
from threetears.evals.ops.host import OpsHost
from threetears.evals.ops.jobs import ACTION_JOB_PREFIX, AdmittedJob, JobsStarted, job_poll, start_job
from threetears.evals.run.job_work import JobRecorder
from threetears.evals.schema.blind_read import BlindRead
from threetears.evals.schema.claim_read import ClaimRead
from threetears.evals.schema.models import EvalRun

__all__ = ["ReadDoor", "named_runs", "read_seed"]

#: How often a write that lost its race to another answer is read again and applied again before it is refused.
_WRITE_ATTEMPTS: Final = 3


def named_runs(host: EvalHost, run_ids: Sequence[str], scope_id: str) -> list[EvalRun]:
    """The runs a draw names, each once, in the order named.

    :param host: The host whose store holds them.
    :param run_ids: The runs.
    :param scope_id: The caller's scope.
    :return: The runs.
    :raises NotFoundError: A run named is not stored.
    """
    runs: list[EvalRun] = []
    for run_id in dict.fromkeys(run_ids):
        run = host.storage.load_eval_run(run_id, scope_id)
        if run is None:
            raise NotFoundError("run", run_id, remedy="runs_list names this scope's runs")
        runs.append(run)
    return runs


def read_seed(kind: str, *drawn_over: str, earlier: int) -> int:
    """The seed of the next read over a population.

    A stored read's order is drawn again only from the same number, so what is digested here never changes: ``kind``,
    each of ``drawn_over`` and ``earlier``, in that order, joined by ``|``.

    :param kind: Which door's seed it is (``blind-read-seed``), so two doors over one population never share an order.
    :param drawn_over: What the draw is over: its population's digest, and the choices that make it another draw.
    :param earlier: How many reads were drawn over the population before.
    :return: The seed.
    """
    said = "|".join([kind, *drawn_over, str(earlier)])
    return int(hashlib.sha256(said.encode()).hexdigest()[:15], 16)


@dataclass(frozen=True)
class ReadDoor[R: (BlindRead, ClaimRead)]:
    """One read document's door: how it is stored, and the words its refusals use.

    :ivar noun: What a refusal calls the read (``blind read``).
    :ivar find: The remedy naming where a read's id is found.
    :ivar redraw: The remedy for a read that is closed.
    :ivar load: Loads a read and its etag from the store: ``(storage, read_id, scope_id)``.
    :ivar save: Writes a read back only if nothing wrote since it was loaded: ``(storage, read, etag)``.
    :ivar same_population: Whether two reads were drawn over one population, so the second is another draw of it.
    :ivar work: What the read's job does, as a refusal says it (``review``).
    :ivar job_field: The read's field naming that job's record.
    :ivar get: The action that names the job.
    """

    noun: str
    find: str
    redraw: str
    load: Callable[[EvalStorage, str, str], tuple[R | None, str | None]]
    save: Callable[[EvalStorage, R, str], None]
    same_population: Callable[[R, R], bool]
    work: str
    job_field: str
    get: str

    def loaded(self, host: EvalHost, read_id: str, scope_id: str) -> tuple[R, str]:
        """The read and its etag.

        :raises NotFoundError: No such read in the scope.
        """
        read, etag = self.load(host.storage, read_id, scope_id)
        if read is None or etag is None:
            raise NotFoundError(self.noun, read_id, remedy=self.find)
        return read, etag

    def refuse_closed(self, read: R, what: str) -> None:
        """Refuse ``what`` (``answer``) of a read that is closed.

        :raises ConflictError: The read is closed.
        """
        if read.closed_at is not None:
            raise ConflictError(
                f"{self.noun} {read.id} was closed at {read.closed_at}, so it takes no {what}", remedy=self.redraw
            )

    def drawn_over(self, reads: Sequence[R], probe: R) -> int:
        """How many of ``reads`` were drawn over ``probe``'s population: what its next draw's seed counts."""
        return sum(1 for other in reads if self.same_population(probe, other))

    def earlier(self, reads: Sequence[R], read: R) -> int:
        """How many of ``reads`` were drawn over ``read``'s population before it."""
        return self.drawn_over(
            [other for other in reads if other.id != read.id and other.created_at <= read.created_at], read
        )

    def rewrite(self, host: EvalHost, read_id: str, scope_id: str, apply: Callable[[R], R]) -> R:
        """Read the read, apply ``apply`` and write it back conditionally, again on a lost race, a few times.

        :param host: The host whose store holds the read.
        :param read_id: The read.
        :param scope_id: Its scope.
        :param apply: The change, made to the read as stored each time it is read; what it raises writes nothing.
        :return: The read as written.
        :raises NotFoundError: No such read.
        :raises ConflictError: Every attempt lost its race.
        """
        for attempt in range(_WRITE_ATTEMPTS):
            read, etag = self.loaded(host, read_id, scope_id)
            changed = apply(read)
            try:
                self.save(host.storage, changed, etag)
            except ConflictError:
                if attempt + 1 == _WRITE_ATTEMPTS:
                    raise
                continue
            return changed
        raise AssertionError("unreachable: the last attempt returns or raises")

    def job_of(self, read: R) -> str | None:
        """The record id of the read's latest job; None where none was started."""
        record_id: str | None = getattr(read, self.job_field)
        return record_id

    async def refuse_under_way(self, host: OpsHost, read: R) -> None:
        """Refuse to start a job on a read whose latest one is still running.

        A job whose record is gone has ended: a core reset deletes job records and keeps the reads, which are durable,
        and a read that waited on a record nothing will write again could never be taken up. A record still being written
        is never read as gone: :meth:`start` writes it before the read names the job.

        :param host: The host whose store holds the job's record.
        :param read: The read.
        :raises ConflictError: Its job is running.
        """
        record_id = self.job_of(read)
        if record_id is None:
            return
        job_id = f"{ACTION_JOB_PREFIX}{record_id}"
        try:
            ended = (await job_poll(host, job_id, read.scope_id)).done
        except NotFoundError:
            ended = True
        if not ended:
            raise ConflictError(
                f"{self.noun} {read.id}'s {self.work} is running as job {job_id}",
                remedy="poll it (job_poll) and ask again once it ends",
            )

    async def start(
        self,
        host: OpsHost,
        read: R,
        job: AdmittedJob,
        discard: Callable[[], Awaitable[None]],
        *,
        admits: Callable[[R], None] | None = None,
    ) -> JobsStarted:
        """Start ``job``, and name it on the read before it asks anything.

        The job's record is written first, so a job a read names has one from the start: a record that is not there was
        deleted, never one still to be written (:meth:`refuse_under_way`). The job then waits until the read names it,
        since what it makes is kept only from inside the job the read names. Of two calls started at once, one names
        its job and the other's ends ``failed`` having asked nothing.

        :param host: The host whose job manager runs it.
        :param read: The read, as it was when the job was admitted.
        :param job: The admitted job.
        :param discard: Releases the clients the job was admitted with, where the read could not be claimed.
        :param admits: Raises where the read, as stored now, takes no such job; None where it always does.
        :return: The started job.
        :raises ConflictError: Another call started one on the read since it was read.
        :raises StorageError: The job's record could not be written; nothing started, and the read is as it was.
        """
        eval_host = host.eval_host
        before, mine = self.job_of(read), job.work.record_id
        decided = asyncio.Event()
        named = False

        def claim(current: R) -> R:
            if admits is not None:
                admits(current)
            if self.job_of(current) != before:
                raise ConflictError(
                    f"{self.noun} {read.id}'s {self.work} was started by another call as this one was",
                    remedy=f"poll its job ({self.get} names it) and ask again once it ends",
                )
            return current.model_copy(update={self.job_field: mine})

        async def once_named(recorder: JobRecorder[Any]) -> Any:
            try:
                await decided.wait()
                if not named:
                    raise ConflictError(
                        f"{self.noun} {read.id} was not given to this {self.work}, so it asked nothing",
                        remedy=f"poll the job the read names ({self.get} names it)",
                    )
            # prawduct:ok-broad-except — not handled: the admitted clients are released, and what stopped it is re-raised
            except BaseException:
                await discard()
                raise
            return await job.work.run(recorder)

        started = await start_job(host, replace(job, work=replace(job.work, run=once_named)))
        try:
            await run_blocking(eval_host.blocking_executor, self.rewrite, eval_host, read.id, read.scope_id, claim)
            named = True
        finally:
            decided.set()
        return started
