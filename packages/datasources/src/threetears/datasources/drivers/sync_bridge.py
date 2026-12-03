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
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

from threetears.observe import contain, get_logger

__all__ = ["AsyncSyncBridge"]

log = get_logger(__name__)

T = TypeVar("T")


class _WorkerResult[R]:
    """a worker's result, emptied by the one :meth:`take` that hands it to the awaiting caller."""

    __slots__ = ("_value",)

    def __init__(self, value: R) -> None:
        self._value: R | None = value

    def take(self) -> R:
        """the result; this box holds nothing afterwards.

        :return: the callable's result
        :rtype: R
        """
        value, self._value = self._value, None
        return value  # type: ignore[return-value]  # set from fn()'s R; taken once


class _RunOnce[R]:
    """``fn`` for a worker thread, let go of the moment it has run, its result handed over in a box the caller empties.

    A :class:`concurrent.futures.ThreadPoolExecutor` worker keeps its work item -- the callable, and the future with
    its result -- until a moment AFTER the result is set: the awaiting coroutine can resume, return, and its caller
    drop the driver while the worker still holds them. A ``fn`` that is a bound method or closes over the driver then
    keeps the driver alive past its last user reference, and a ``gc.collect()`` in that moment does not run its
    finalize (the ``test_init_registers_finalize`` flake, 2026-12-03: worker -> ``_WorkItem`` -> task -> ``partial``
    -> ``RedshiftDriver._reset_session_sync``). So ``fn`` is dropped as soon as it returns, and the result goes in a
    :class:`_WorkerResult` the caller empties.
    """

    __slots__ = ("_fn",)

    def __init__(self, fn: Callable[[], R]) -> None:
        self._fn: Callable[[], R] | None = fn

    def __call__(self) -> _WorkerResult[R]:
        fn, self._fn = self._fn, None
        if fn is None:
            raise RuntimeError("_RunOnce called twice")
        try:
            return _WorkerResult(fn())
        finally:
            fn = None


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
        future = self._executor.submit(_RunOnce(fn))
        wrapped = asyncio.wrap_future(future, loop=loop)
        try:
            result = await wrapped
        except asyncio.CancelledError:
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
        return result.take()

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
