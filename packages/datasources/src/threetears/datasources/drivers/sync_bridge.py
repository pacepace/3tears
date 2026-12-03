"""async-to-sync executor bridge for drivers backed by sync backend libraries.

three of the planned 3tears drivers ship a sync backend library:

- :class:`RedshiftDriver` -- ``redshift_connector`` is blocking
- :class:`SnowflakeDriver` -- ``snowflake.connector`` is blocking
- :class:`BigQueryDriver` -- ``google.cloud.bigquery.Client`` is blocking

each of them needs the same shape: a bounded
:class:`concurrent.futures.ThreadPoolExecutor`, a method that submits a
sync callable + wraps the resulting future as an awaitable, and
cancellation that fires the backend's sync cancel hook on
:class:`asyncio.CancelledError`. :class:`AsyncSyncBridge` is that
shape, factored out so the three drivers reuse one tested
implementation instead of three drifting copies (reuse-review I5).

design points:

- bounded executor sized by the driver's ConnectionConfig
  (``executor_max_workers``); never default in the driver code -- the
  ``test_no_hardcoded_pool_params`` enforcement test catches drift.
- ``close()`` uses ``shutdown(wait=False)``. ``wait=True`` deadlocks
  the asyncio event loop because the executor's worker threads may be
  awaiting a coroutine that can't run while the loop is blocked. the
  threads drain naturally once their current call returns.
- cancellation: ``to_thread_with_cancel`` fires ``cancel_cb`` on
  :class:`asyncio.CancelledError`. ``cancel_cb`` MUST be safe to call
  from the event loop (i.e. fast / non-blocking), and it MUST NOT
  imply an abort the backend library cannot perform.
  ``redshift_connector`` exposes NO ``cancel`` on either connection or
  cursor, so the Redshift driver's hook terminates the server-side
  backend from a fresh connection and closes the socket. never write
  ``cancel_cb=conn.cancel``: that method does not exist on any backend
  this package drives, and the resulting :class:`AttributeError` is
  swallowed as a warning (see dsd-task-02).
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

from threetears.observe import contain, get_logger

__all__ = ["AsyncSyncBridge", "to_thread"]

log = get_logger(__name__)

T = TypeVar("T")


class _Outcome[R]:
    """what a :class:`_RunOnce` call came to, emptied by the one :meth:`take` that hands it to the awaiting caller."""

    __slots__ = ("_error", "_value")

    def __init__(self, value: R | None, error: Exception | None) -> None:
        self._value = value
        self._error = error

    def take(self) -> R:
        """the call's result, or raise its error; either way this outcome holds neither afterwards.

        :return: the callable's result
        :rtype: R
        :raises Exception: whatever the callable raised
        """
        value, error = self._value, self._error
        self.drop()
        if error is not None:
            try:
                raise error
            finally:
                error = None
        return value  # type: ignore[return-value]  # set from fn()'s R whenever there is no error

    def drop(self) -> None:
        """let go of the result or error; the caller that would have taken it has left.

        :return: nothing
        :rtype: None
        """
        self._value = self._error = None


class _RunOnce[R]:
    """``fn`` for a worker thread, let go of the moment it has run, its outcome handed over in a box the caller empties.

    A :class:`concurrent.futures.ThreadPoolExecutor` worker keeps its work item -- the callable, and the future with
    its result or exception -- until a moment AFTER the result is set: the awaiting coroutine can resume, return, and
    its caller drop the driver while the worker still holds them. A ``fn`` that is a bound method or closes over the
    driver then keeps the driver alive past its last user reference, and a ``gc.collect()`` in that moment does not
    run its finalize (the ``test_init_registers_finalize`` flake, 2026-12-03: worker -> ``_WorkItem`` -> task ->
    ``partial`` -> ``RedshiftDriver._reset_session_sync``). An exception is held the same way, and its traceback
    reaches every frame it passed through -- ``fn``'s, ``self`` among their locals, and the caller's coroutines.

    So ``fn`` is dropped as soon as it returns, nothing is ever raised into the future, and the :class:`_Outcome`
    the future holds is emptied by the caller that takes it -- or, when the caller left (:meth:`abandon`), as soon
    as it exists. The lock orders an abandon against the worker's finish; nothing else shares this object.
    """

    __slots__ = ("_abandoned", "_fn", "_lock", "_outcome")

    def __init__(self, fn: Callable[[], R]) -> None:
        self._fn: Callable[[], R] | None = fn
        self._lock = threading.Lock()
        self._abandoned = False
        self._outcome: _Outcome[R] | None = None

    def __call__(self) -> _Outcome[R]:
        fn, self._fn = self._fn, None
        outcome: _Outcome[R]
        if fn is None:
            outcome = _Outcome(None, RuntimeError("_RunOnce called twice"))
        else:
            try:
                outcome = _Outcome(fn(), None)
            except Exception as exc:  # noqa: BLE001 -- handed whole to the awaiting caller by _Outcome.take
                # an Exception only: SystemExit / KeyboardInterrupt in a worker go to the future as raised
                outcome = _Outcome(None, exc)
            # this frame stays in the error's traceback: it must not keep ``fn`` there
            fn = None
        with self._lock:
            if self._abandoned:
                outcome.drop()
            else:
                self._outcome = outcome
        return outcome

    def abandon(self) -> None:
        """the caller left: drop the outcome now if the work finished, or the moment it does.

        :return: nothing
        :rtype: None
        """
        with self._lock:
            self._abandoned = True
            if self._outcome is not None:
                self._outcome.drop()


def _leave(run: _RunOnce[Any], inner: asyncio.Future[Any]) -> None:
    """the caller left: stop the work if it has not started, and let go of its outcome.

    :param run: the work
    :ptype run: _RunOnce[Any]
    :param inner: the future its outcome comes on
    :ptype inner: asyncio.Future[Any]
    :return: nothing
    :rtype: None
    """
    run.abandon()
    inner.cancel()


async def to_thread(fn: Callable[[], T]) -> T:
    """:func:`asyncio.to_thread` for a driver's own work: the default executor keeps nothing of it once run.

    Use it for any ``fn`` that references a driver (a bound method, a closure over ``self``); see :class:`_RunOnce`.
    The executor's future is awaited through :func:`asyncio.shield` for the same reason as in
    :meth:`AsyncSyncBridge.to_thread_with_cancel`.

    :param fn: zero-arg sync callable to run in the default executor
    :ptype fn: Callable[[], T]
    :return: the callable's result
    :rtype: T
    :raises Exception: whatever ``fn`` raised
    """
    run = _RunOnce(fn)
    inner: asyncio.Future[_Outcome[T]] = asyncio.get_running_loop().run_in_executor(None, run)
    try:
        outcome = await asyncio.shield(inner)
    except asyncio.CancelledError:
        _leave(run, inner)
        raise
    return outcome.take()


class AsyncSyncBridge:
    """bounded executor + cancel-aware ``to_thread`` for sync-backed drivers.

    one bridge per driver instance; concrete drivers construct the
    bridge in their ``__init__`` from the relevant ConnectionConfig
    field and close it from their ``close()``.

    example (shape concrete drivers follow)::

        class RedshiftDriver(Driver):
            def __init__(self, config: RedshiftConnectionConfig) -> None:
                self._bridge = AsyncSyncBridge(
                    max_workers=config.executor_max_workers,
                    name="rs-bridge",
                )

            async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
                conn = await self._acquire_connection()
                return await self._bridge.to_thread_with_cancel(
                    lambda: _sync_fetch(conn, sql, params),
                    # a hook the backend can actually honour -- NOT
                    # ``conn.cancel``, which redshift_connector has never had
                    cancel_cb=lambda: self._cancel_checkout(checkout),
                )

            async def close(self) -> None:
                await self._bridge.close()

    :param max_workers: bounded executor size. drivers MUST source
        this from their ConnectionConfig (the enforcement test catches
        inlined literals)
    :ptype max_workers: int
    :param name: thread-name prefix; surfaces in stack traces and
        process listings. drivers pass a short identifier
        (``"rs-bridge"`` / ``"sf-bridge"`` / ``"bq-bridge"``)
    :ptype name: str
    """

    def __init__(self, *, max_workers: int, name: str) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix=name,
        )
        self._name = name
        self._max_workers = max_workers
        self._closed = False

    @property
    def max_workers(self) -> int:
        """configured executor ceiling.

        :return: max worker count set at construction
        :rtype: int
        """
        return self._max_workers

    @property
    def name(self) -> str:
        """thread-name prefix.

        :return: prefix string used for worker thread names
        :rtype: str
        """
        return self._name

    async def to_thread_with_cancel(
        self,
        fn: Callable[[], T],
        *,
        cancel_cb: Callable[[], Any],
    ) -> T:
        """submit ``fn`` to the executor; await result; cancel on cancellation.

        on :class:`asyncio.CancelledError` the bridge calls
        ``cancel_cb`` (the backend's "abort the in-flight statement"
        hook) BEFORE re-raising the cancellation. callbacks may be
        sync or async; sync callables whose return is a coroutine are
        awaited.

        the bridge does NOT wait for the underlying executor future
        to finish after cancellation -- the worker thread continues
        until its current syscall returns, but the asyncio caller is
        released immediately. the ``cancel_cb`` is the only signal
        that prompts the worker to bail out promptly.

        :param fn: zero-arg sync callable to run in the executor
        :ptype fn: Callable[[], T]
        :param cancel_cb: backend cancel hook to invoke on
            :class:`asyncio.CancelledError`. may be sync or async;
            sync callables returning a coroutine are awaited
        :ptype cancel_cb: Callable[[], Any]
        :return: the callable's result
        :rtype: T
        :raises RuntimeError: if the bridge was previously closed
        :raises asyncio.CancelledError: re-raised after best-effort
            backend cancellation
        """
        if self._closed:
            raise RuntimeError(f"AsyncSyncBridge[{self._name}] is closed; cannot submit new work")
        loop = asyncio.get_running_loop()
        # _RunOnce: the worker must not keep ``fn`` -- often bound to the driver -- after the result is set
        run = _RunOnce(fn)
        inner = asyncio.wrap_future(self._executor.submit(run), loop=loop)
        try:
            # shielded: a cancel lands on the shield's own future, never on ``inner``. ``inner`` is reachable from the
            # worker's future (its done callback), and a cancelled future keeps the CancelledError it raised, whose
            # traceback holds the caller's frames -- the driver among them. _leave cancels ``inner`` without raising.
            outcome = await asyncio.shield(inner)
        except asyncio.CancelledError:
            _leave(run, inner)
            try:
                cancel_result = cancel_cb()
                if asyncio.iscoroutine(cancel_result):
                    await cancel_result
            except Exception as exc:  # noqa: BLE001 -- the CancelledError below is the caller's answer
                # The cancellation still propagates, but the work it was meant to stop may not have
                # stopped: a failed driver-side cancel can leave a statement running server-side
                # while this side reports cancelled.
                contain(
                    exc,
                    log=log,
                    what="cancel callback failed; work may still be running",
                    extra={"bridge": self._name, "error": str(exc)},
                )
            raise
        return outcome.take()

    async def close(self) -> None:
        """release the executor.

        uses ``shutdown(wait=False)`` per DS-09-12. workers in-flight
        at close time continue until their current call returns;
        callers waiting on a ``to_thread_with_cancel`` result will
        see their wrapped future complete or cancel naturally.

        idempotent: calling ``close()`` twice is a no-op on the
        second call.

        :return: nothing
        :rtype: None
        """
        if not self._closed:
            self._closed = True
            self._executor.shutdown(wait=False)
