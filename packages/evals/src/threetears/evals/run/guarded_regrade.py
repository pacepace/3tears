"""One re-grade of a stored result at a time, in any process: the result's re-grade guard, taken, renewed and released.

A claims re-judge writes a result's trace, then the result, each conditional on what it read
(:func:`~threetears.evals.run.lifecycle.rejudge_result`). A second re-judge of the same result can still land its trace
write between the first's two writes, since each condition is on one document: the result then carries one re-grade's
tallies and the trace the other's grades. So the re-judge holds the result's guard
(:class:`~threetears.evals.schema.regrade_guard.EvalRegradeGuard`) from before its first read until it returns or
raises, through :class:`RegradeGuard`:

- **Taken** with a create-only write the first time, and with a conditional write once released or once its lease has
  lapsed in the store's time (:meth:`~threetears.evals.kernel.storage.EvalStorage.store_time`). A guard another
  re-grade holds is refused by name before anything is read, called or written.
- **Renewed** on the loop every :data:`~threetears.evals.schema.job_lease.JOB_LEASE_RENEWAL_FRACTION` of
  :data:`~threetears.evals.schema.job_lease.DEFAULT_JOB_LEASE_S`, with a conditional write on what it read, so a
  re-grade that runs longer than one lease keeps it. A renewal that fails is tried again at the next interval; one
  that finds the guard taken over fences the holder.
- **Confirmed before each write** (:meth:`RegradeGuard.confirm`): extended once more as the holder, so a write goes
  ahead only while the guard is this re-grade's and unlapsed in the store's time. A guard that lapsed is never revived,
  as a job lease never is.
- **Given up once a whole lease has passed unextended** by the holder's own count, whether its renewals failed or the
  store never answered them: each store call is given only what is left of the lease, so a store that hangs holds a
  re-grade no longer than that, and the re-grade writes nothing more.
- **Released** with a conditional write, never a delete, so a holder never removes a guard another re-grade has taken
  since; a released guard is left in the store for the next re-grade. A release that fails, or that the store does not
  answer within what is left of the lease, is logged, and the guard frees itself when its lease lapses.

Taking, extending and releasing are :class:`~threetears.evals.kernel.job_leases.RecordLease`'s, the protocol a job's
lease is kept by.

A build before the guard neither takes nor honours it, so the processes re-grading one store are deployed together.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Executor
from datetime import datetime
from functools import partial
from types import TracebackType
from typing import TYPE_CHECKING, Self

from threetears.evals.kernel.errors import ConflictError, StorageError
from threetears.evals.kernel.job_leases import LeaseAnswer, RecordLease
from threetears.evals.kernel.numbers import spell_declared
from threetears.evals.kernel.offload import run_blocking, wait_through_cancellation
from threetears.evals.schema.job_lease import DEFAULT_JOB_LEASE_S, JOB_LEASE_RENEWAL_FRACTION, JobLease
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.regrade_guard import EvalRegradeGuard, regrade_guard_doc_id
from threetears.evals.schema.stamps import fresh_id

if TYPE_CHECKING:
    from threetears.evals.kernel.storage import EvalStorage

log = get_logger(__name__)


def _kept_changing(result_id: str) -> ConflictError:
    """The refusal of a guard write that lost its race every time it was tried."""
    return ConflictError(
        f"result '{result_id}''s re-grade guard ('{regrade_guard_doc_id(result_id)}') kept changing while it was "
        "written",
        remedy="re-grade it again",
    )


def _why_lost(found: LeaseAnswer[EvalRegradeGuard]) -> str:
    """Why a guard that could not be extended is no longer its holder's, which nothing revives."""
    stored = found.read
    if stored is None or stored.holding is None:
        return "another re-grade took it after its lease lapsed, and has released it"
    if found.state == "passed":
        return f"another re-grade took it after its lease lapsed (held since {stored.taken_at})"
    return f"its lease lapsed at {stored.holding.expires_at} without renewal"


class RegradeGuard:
    """One re-grade's hold on a result's guard, as an async context manager: taken on entry and released on exit.

    Each instance is one holding, with a holder id of its own. While held it is renewed on the loop, and
    :meth:`confirm` is awaited before each write the re-grade makes.
    """

    def __init__(
        self,
        storage: EvalStorage,
        executor: Executor | None,
        result_id: str,
        scope_id: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Name the guard to take; nothing is read until the context is entered.

        :param storage: The store the result and its guard live in.
        :param executor: Where the guard's store calls run off the loop (the host's blocking executor).
        :param result_id: The result to re-grade.
        :param scope_id: The scope it lives in.
        :param clock: This process's own monotonic clock, in seconds, which reckons how long the guard has gone
            unextended; as :class:`~threetears.evals.kernel.JobLeases` takes it.
        :param sleep: How the renewal interval and each bound on a store call pass; handed in with ``clock``.
        """
        self._storage = storage
        self._executor = executor
        self._result_id = result_id
        self._scope_id = scope_id
        self._lease = RecordLease[EvalRegradeGuard](
            holder=str(fresh_id()),
            lease_s=DEFAULT_JOB_LEASE_S,
            load=lambda: storage.load_regrade_guard_with_etag(result_id, scope_id),
            save=lambda guard, token: storage.save_regrade_guard(guard, if_match=token),
            store_time=storage.store_time,
            lease_of=lambda guard: guard.holding,
            with_lease=lambda guard, lease: guard.model_copy(update={"holding": lease}),
            closed=lambda guard: guard.holding is None,
            clock=clock,
            sleep=sleep,
            renewed_at=clock(),
        )
        self._sleep = sleep
        self._lost: str | None = None
        self._renewal: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        """Take the guard and start renewing it.

        :raises ConflictError: Another re-grade holds it (the message names the guard and since when), or it kept
            changing while it was taken.
        :raises StorageError: The guard could not be written, or the store did not answer within a lease.
        """
        self._lease.extended_at(self._lease.clock())  # reckoned from before the take, which may be slow to land
        taken = await self._within_lease(partial(self._lease.take, self._write_taken))
        if taken is None:
            raise StorageError(
                f"result '{self._result_id}''s re-grade guard ('{regrade_guard_doc_id(self._result_id)}') could not be "
                f"taken: the store had not answered in {spell_declared(self._lease.lease_s)}s, a whole lease; nothing "
                "was called or written"
            )
        stored = taken.read
        if taken.state == "contended":
            raise _kept_changing(self._result_id)
        if taken.state == "held" and stored is not None and stored.holding is not None:
            raise ConflictError(
                f"a re-grade of result '{self._result_id}' is running (held since {stored.taken_at}, until "
                f"{stored.holding.expires_at} unless renewed, by its re-grade guard '{stored.id}'): one re-grade "
                "applies to a result at a time, in any process, so this one read, called and wrote nothing",
                remedy="wait for it to end (poll it with job_poll if it is a result_regrade_claims job), then re-grade "
                "again if a claim criterion is still lost",
            )
        if stored is not None and stored.holding is not None:
            log.warning(
                "eval.regrade_guard result=%s taken over from holder %s, whose lease lapsed at %s without renewal",
                self._result_id,
                stored.holding.holder,
                stored.holding.expires_at,
            )
        self._renewal = asyncio.create_task(self._renew_while_held(), name=f"eval-regrade-guard-{self._result_id}")
        return self

    def _write_taken(self, stored: EvalRegradeGuard | None, token: str | None, lease: JobLease, now: datetime) -> None:
        """Write the guard as taken under ``lease``: created when the result has none, else over the one read."""
        self._storage.save_regrade_guard(
            EvalRegradeGuard(
                id=regrade_guard_doc_id(self._result_id),
                scope_id=self._scope_id,
                result_id=self._result_id,
                holding=lease,
                taken_at=now.isoformat(),
            ),
            if_match=token,
            create_only=stored is None,
        )

    async def _within_lease(
        self, call: Callable[[], LeaseAnswer[EvalRegradeGuard]]
    ) -> LeaseAnswer[EvalRegradeGuard] | None:
        """Make one of the guard's store calls off the loop, given only what is left of its lease.

        :return: What it found; ``None`` when the lease ran out by this holder's own count, before the call (which is then
            not made) or while it waited, its worker thread left to finish on its own.
        """
        if self._lease.left() <= 0:
            return None
        calling = asyncio.ensure_future(run_blocking(self._executor, call))
        try:
            return calling.result() if await self._lease.within(calling) else None
        finally:
            del calling  # its error raises through this frame: held here, the two are a cycle only a collection frees

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        """Stop renewing and release the guard, however the re-grade ended; a failed release is logged, not raised.

        The release is made even when this exit is itself cancelled, while the renewal stops or while the release is
        written: a guard left held refuses every re-grade of the result for up to a lease. That cancellation is raised
        once the release has ended.

        :raises asyncio.CancelledError: The exit was cancelled; the release had ended first.
        """
        try:
            if self._renewal is not None:
                self._renewal.cancel()
                # ``asyncio.wait`` never raises the renewal's own outcome, so a CancelledError here is this exit's own.
                await asyncio.wait([self._renewal])
        finally:
            release = asyncio.ensure_future(self._release())
            cancelled = await wait_through_cancellation(release)
            failed = release.exception()
            if failed is not None and not isinstance(failed, Exception):
                raise failed  # an interpreter exit, not a failed write: nothing to contain
            if failed is not None:
                # The re-grade's own outcome stands; the guard frees itself when its lease lapses, within one lease.
                contain(
                    failed,
                    log=log,
                    what=(
                        f"eval.regrade_guard result={self._result_id} could not be released; it lapses within one lease"
                    ),
                    level="error",
                )
            if cancelled:
                raise asyncio.CancelledError

    async def confirm(self, *, stored: str) -> None:
        """Extend the guard as its holder just before a write, or refuse the write.

        :param stored: What the re-grade has stored so far, for the refusal (``"nothing was stored"`` before its first
            write).
        :raises ConflictError: The guard is no longer this re-grade's: another took it after its lease lapsed, or it
            lapsed in the store's time. The message names the guard and says what was stored.
        :raises StorageError: The guard could not be read or written.
        """
        if self._lost is None:
            await self._extend()
        if self._lost is not None:
            raise ConflictError(
                f"result '{self._result_id}''s re-grade guard ('{regrade_guard_doc_id(self._result_id)}') is no longer "
                f"this re-grade's: {self._lost}; {stored}",
                remedy="re-read the result: the re-grade holding its guard now writes it; re-grade again once that one "
                "ends if a claim criterion is still lost",
            )

    async def _extend(self) -> None:
        """Extend the guard by one lease from the store's now, or record why it is no longer this re-grade's.

        :raises ConflictError: It kept changing under every attempt.
        :raises StorageError: The guard could not be read or written.
        """
        issued, last = self._lease.clock(), self._lease.renewed_at
        found = await self._within_lease(self._lease.extend)
        if found is None:
            # The lease as it stood when the call began has run out. A confirm and a renewal wait side by side, so the
            # other may have extended it since, and then it is not lost.
            if self._lease.renewed_at == last:
                self._lose(f"it could not be renewed for {spell_declared(self._lease.lease_s)}s, its whole lease")
            return
        if found.state == "done":
            self._lease.extended_at(issued)
        elif found.state == "contended":
            raise _kept_changing(self._result_id)
        else:
            self._lose(_why_lost(found))

    async def _release(self) -> None:
        """Release the guard while it is this re-grade's; a guard another re-grade holds now is left as it is.

        :raises ConflictError: It kept changing under every attempt.
        :raises StorageError: The guard could not be read or written.
        :raises TimeoutError: The store did not answer within what was left of the lease, or none was left.
        """
        found = await self._within_lease(partial(self._lease.release, lambda guard: guard))
        if found is None:
            raise TimeoutError("the lease ran out before the store answered")
        if found.state == "contended":
            raise _kept_changing(self._result_id)

    def _lose(self, why: str) -> None:
        """Record why the guard is no longer this re-grade's, once: it writes nothing more."""
        if self._lost is None:
            self._lost = why
            log.warning("eval.regrade_guard result=%s lost: %s; it writes nothing more", self._result_id, why)

    async def _renew_while_held(self) -> None:
        """Renew the guard every renewal interval until it is found lost or the context exits."""
        while self._lost is None:
            await self._sleep(self._lease.lease_s * JOB_LEASE_RENEWAL_FRACTION)
            try:
                await self._extend()
            except Exception as failed:
                # A supervisor loop: the next interval tries again, and confirm reads the store before every write.
                contain(
                    failed,
                    log=log,
                    what=f"eval.regrade_guard result={self._result_id} renewal failed; it is tried again next interval",
                    level="error",
                )


__all__ = ["RegradeGuard"]
