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
  as a job lease never is. A holder whose renewals failed for a whole lease therefore writes nothing: by the store's
  time its guard has lapsed.
- **Released** with a conditional write, never a delete, so a holder never removes a guard another re-grade has taken
  since; a released guard is left in the store for the next re-grade. A release that fails is logged, and the guard
  frees itself when its lease lapses.

A build before the guard neither takes nor honours it, so the processes re-grading one store are deployed together.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Executor
from datetime import datetime, timedelta
from types import TracebackType
from typing import TYPE_CHECKING, Self

from threetears.evals.kernel.errors import ConflictError
from threetears.evals.kernel.job_leases import LEASE_WRITE_ATTEMPTS
from threetears.evals.kernel.offload import run_blocking, wait_through_cancellation
from threetears.evals.schema.job_lease import DEFAULT_JOB_LEASE_S, JOB_LEASE_RENEWAL_FRACTION, JobLease
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.regrade_guard import EvalRegradeGuard, regrade_guard_doc_id
from threetears.evals.schema.stamps import fresh_id

if TYPE_CHECKING:
    from threetears.evals.kernel.storage import EvalStorage

log = get_logger(__name__)


def _expiry(now: datetime) -> str:
    """When a guard taken or renewed at ``now`` lapses: one job lease later, in the store's time."""
    return (now + timedelta(seconds=DEFAULT_JOB_LEASE_S)).isoformat()


def _kept_changing(result_id: str) -> ConflictError:
    """The refusal of a guard write that lost its race every time it was tried."""
    return ConflictError(
        f"result '{result_id}''s re-grade guard ('{regrade_guard_doc_id(result_id)}') kept changing while it was "
        "written",
        remedy="re-grade it again",
    )


def _take(storage: EvalStorage, result_id: str, scope_id: str, holder: str) -> None:
    """Take the result's guard for ``holder``: created when it has none, else taken once released or lapsed.

    :raises ConflictError: Another re-grade holds it, its lease not lapsed in the store's time; or it kept changing.
    """
    for _ in range(LEASE_WRITE_ATTEMPTS):
        stored, etag = storage.load_regrade_guard_with_etag(result_id, scope_id)
        now = storage.store_time()
        held = stored.holding if stored is not None else None
        if stored is not None and held is not None and held.expires() > now:
            raise ConflictError(
                f"a re-grade of result '{result_id}' is running (held since {stored.taken_at}, until "
                f"{held.expires_at} unless renewed, by its re-grade guard '{stored.id}'): one re-grade applies to a "
                "result at a time, in any process, so this one read, called and wrote nothing",
                remedy="wait for it to end (poll it with job_poll if it is a result_regrade_claims job), then re-grade "
                "again if a claim criterion is still lost",
            )
        guard = EvalRegradeGuard(
            id=regrade_guard_doc_id(result_id),
            scope_id=scope_id,
            result_id=result_id,
            holding=JobLease(holder=holder, expires_at=_expiry(now)),
            taken_at=now.isoformat(),
        )
        try:
            storage.save_regrade_guard(guard, if_match=etag, create_only=stored is None)
        except ConflictError:
            # NOSILENT: another re-grade wrote the guard first; the re-read names it
            continue
        if held is not None:
            log.warning(
                "eval.regrade_guard result=%s taken over from holder %s, whose lease lapsed at %s without renewal",
                result_id,
                held.holder,
                held.expires_at,
            )
        return
    raise _kept_changing(result_id)


def _extend(storage: EvalStorage, result_id: str, scope_id: str, holder: str) -> str | None:
    """Extend the guard ``holder`` holds by one lease from the store's now.

    :return: ``None`` when it was extended; otherwise why it is no longer ``holder``'s, which nothing revives.
    :raises ConflictError: It kept changing under every attempt.
    """
    for _ in range(LEASE_WRITE_ATTEMPTS):
        stored, etag = storage.load_regrade_guard_with_etag(result_id, scope_id)
        now = storage.store_time()
        if stored is None or stored.holding is None:
            return "another re-grade took it after its lease lapsed, and has released it"
        if stored.holding.holder != holder:
            return f"another re-grade took it after its lease lapsed (held since {stored.taken_at})"
        if stored.holding.expires() <= now:
            return f"its lease lapsed at {stored.holding.expires_at} without renewal"
        renewed = stored.model_copy(update={"holding": JobLease(holder=holder, expires_at=_expiry(now))})
        try:
            storage.save_regrade_guard(renewed, if_match=etag)
        except ConflictError:
            # NOSILENT: the holder's renewal and its own confirm raced on the guard; the re-read decides
            continue
        return None
    raise _kept_changing(result_id)


def _release(storage: EvalStorage, result_id: str, scope_id: str, holder: str) -> None:
    """Release the guard while ``holder`` still holds it; a guard another re-grade holds now is left as it is.

    :raises ConflictError: It kept changing under every attempt.
    """
    for _ in range(LEASE_WRITE_ATTEMPTS):
        stored, etag = storage.load_regrade_guard_with_etag(result_id, scope_id)
        if stored is None or stored.holding is None or stored.holding.holder != holder:
            return
        try:
            storage.save_regrade_guard(stored.model_copy(update={"holding": None}), if_match=etag)
        except ConflictError:
            # NOSILENT: the holder's last renewal landed first; the re-read decides
            continue
        return
    raise _kept_changing(result_id)


class RegradeGuard:
    """One re-grade's hold on a result's guard, as an async context manager: taken on entry and released on exit.

    Each instance is one holding, with a holder id of its own. While held it is renewed on the loop, and
    :meth:`confirm` is awaited before each write the re-grade makes.
    """

    def __init__(self, storage: EvalStorage, executor: Executor | None, result_id: str, scope_id: str) -> None:
        """Name the guard to take; nothing is read until the context is entered.

        :param storage: The store the result and its guard live in.
        :param executor: Where the guard's store calls run off the loop (the host's blocking executor).
        :param result_id: The result to re-grade.
        :param scope_id: The scope it lives in.
        """
        self._storage = storage
        self._executor = executor
        self._result_id = result_id
        self._scope_id = scope_id
        self._holder = str(fresh_id())
        self._lost: str | None = None
        self._renewal: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        """Take the guard and start renewing it.

        :raises ConflictError: Another re-grade holds it (the message names the guard and since when), or it kept
            changing while it was taken.
        :raises StorageError: The guard could not be written.
        """
        await run_blocking(self._executor, _take, self._storage, self._result_id, self._scope_id, self._holder)
        self._renewal = asyncio.create_task(self._renew_while_held(), name=f"eval-regrade-guard-{self._result_id}")
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        """Stop renewing and release the guard, however the re-grade ended; a failed release is logged, not raised.

        The release is made even when this exit is itself cancelled, while the renewal stops or while the release is
        written: a guard left held refuses every re-grade of the result for up to a lease. That cancellation is raised
        once the release has ended.

        :raises asyncio.CancelledError: The exit was cancelled; the guard was released first.
        """
        try:
            if self._renewal is not None:
                self._renewal.cancel()
                # ``asyncio.wait`` never raises the renewal's own outcome, so a CancelledError here is this exit's own.
                await asyncio.wait([self._renewal])
        finally:
            release = asyncio.ensure_future(
                run_blocking(self._executor, _release, self._storage, self._result_id, self._scope_id, self._holder)
            )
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
            self._lost = await run_blocking(
                self._executor, _extend, self._storage, self._result_id, self._scope_id, self._holder
            )
        if self._lost is not None:
            raise ConflictError(
                f"result '{self._result_id}''s re-grade guard ('{regrade_guard_doc_id(self._result_id)}') is no longer "
                f"this re-grade's: {self._lost}; {stored}",
                remedy="re-read the result: the re-grade holding its guard now writes it; re-grade again once that one "
                "ends if a claim criterion is still lost",
            )

    async def _renew_while_held(self) -> None:
        """Renew the guard every renewal interval until it is found lost or the context exits."""
        while self._lost is None:
            await asyncio.sleep(DEFAULT_JOB_LEASE_S * JOB_LEASE_RENEWAL_FRACTION)
            try:
                lost = await run_blocking(
                    self._executor, _extend, self._storage, self._result_id, self._scope_id, self._holder
                )
            except Exception as failed:
                # A supervisor loop: the next interval tries again, and confirm reads the store before every write.
                contain(
                    failed,
                    log=log,
                    what=f"eval.regrade_guard result={self._result_id} renewal failed; it is tried again next interval",
                    level="error",
                )
                continue
            if lost is not None:
                self._lost = lost
                log.warning("eval.regrade_guard result=%s lost: %s; it writes nothing more", self._result_id, lost)


__all__ = ["RegradeGuard"]
