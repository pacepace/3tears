"""a bounded wait to get a connection from a platform PostgreSQL pool, failing loudly and counted.

asyncpg's ``Pool.acquire(timeout=None)`` waits on the pool's queue with no limit (asyncpg 0.32.0
``pool.py``: ``Pool.acquire`` 969-992 returns ``PoolAcquireContext(self, timeout)``; ``Pool._acquire``
994-1017 awaits ``self._queue.get()`` directly when ``timeout is None`` and only wraps it in
``compat.wait_for`` otherwise). Every implicit acquire takes that route: ``Pool.execute``,
``executemany``, ``fetch``, ``fetchval``, ``fetchrow``, ``fetchmany`` and the ``copy_*`` methods each do
``async with self.acquire() as con`` with no timeout (``pool.py`` 708-959). So with every connection
held, a request hung: no error, no log line, no metric (owner ruling 2026-12-03).

:class:`BoundedAcquirePool` is the one place that wait is bounded. Every pool
:func:`~threetears.core.utils.pg_pool_kwargs.create_pool_with_startup_timeout` builds is one, and
``tests/enforcement/test_pools_are_built_by_the_helper.py`` refuses any other pool construction in a
package's ``src``.

**The override point is the public ``Pool.acquire``.** Every acquire, explicit (``async with
pool.acquire()``, ``await pool.acquire()``) or implicit (the ``Pool.fetch`` family above), calls
``self.acquire()``, so overriding it covers them all without binding to asyncpg's private
``Pool._acquire``. It returns asyncpg's own ``PoolAcquireContext`` wrapped: the wait is asyncpg's
own, untouched; the wrapper only bounds it, times it and names it when it runs out.

**What a caller sees.** A wait that names no ``timeout`` is cut off at the pool's limit
(:data:`~threetears.core.config.DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS` unless the pool was built with
another). A wait that runs out, at that limit or at a caller's own ``timeout=``, raises
:class:`PoolAcquireTimeoutError` -- a :class:`TimeoutError`, so a caller that already answers a
``TimeoutError`` from ``acquire`` with "pool busy" answers this the same -- logs one ERROR and counts
one ``threetears_pg_pool_acquire_timeouts_total{pool}``. Every wait that gets a connection or runs out
is one sample of ``threetears_pg_pool_acquire_wait_seconds{pool}``, so a pool filling up shows before
it times out. A cancelled wait propagates :class:`asyncio.CancelledError` and counts nothing.

**The release is bounded by the same limit.** asyncpg keeps an acquire's ``timeout`` on the connection's
holder (``Pool._acquire``, ``pool.py`` 1004-1006: ``ch._timeout = timeout``) and uses it as the release's
budget when the release names none (``Pool.release`` 1049-1050), which is every release:
``PoolAcquireContext.__aexit__`` calls ``self.pool.release(con)`` with no timeout (1186-1194). The holder's
release spends that budget waiting for a statement's cancellation to be acknowledged
(``PoolConnectionHolder.release`` 253-258, ``protocol.pyx`` ``_wait_for_cancellation`` 746-772) and then on the
reset (269-274); when it runs out, asyncpg terminates the connection (``protocol.pyx`` 759-765, or the
``except`` at ``pool.py`` 275-286) and the pool opens a fresh one on the next acquire. An acquire that named
no timeout used to leave that budget None: a statement cancelled on a peer that vanished without a reset
left its connection checked out for ever, and the pool looked full for ever. So a wait that names no
``timeout`` hands the pool's limit to asyncpg as the acquire's own (the same bound, and the release's
budget with it), and :meth:`BoundedAcquirePool.release` counts and logs, once at ERROR, a release that ran out
of its budget (``threetears_pg_pool_connections_terminated_on_release_total{pool}``), then raises asyncpg's
``TimeoutError`` as asyncpg always has. A caller's own ``timeout=`` is its release's budget, as before; a pool
built with ``acquire_timeout=None`` keeps asyncpg's unbounded release.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator
from types import TracebackType
from typing import Any, Final

import asyncpg

from threetears.core.config import DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS
from threetears.interfaces.errors import PicklesWhole
from threetears.observe.failures import ResourceBusyError
from threetears.observe import get_logger
from threetears.observe.metrics import counter, histogram

__all__ = ["BoundedAcquirePool", "PoolAcquireTimeoutError"]

log = get_logger(__name__)

_ACQUIRE_TIMEOUTS = counter(
    "threetears_pg_pool_acquire_timeouts_total",
    description="waits for a pool connection that ran out of time with every connection held, by pool",
    label_names=("pool",),
)
#: the wait histogram's bucket bounds, in seconds. Prometheus' default stops at 10 s, so every wait between 10 s and the
#: pool's 30 s limit landed in ``+Inf`` alone: a pool filling up was invisible exactly while it was about to fail. These
#: resolve the whole 0-30 s range: fine at the bottom (a healthy acquire is under a millisecond to a few), every 5 s
#: from 10 s, one at the default limit (:data:`DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS`; a test ties the two together), and
#: one above it, for a caller whose own ``timeout=`` is longer (up to 35 s) and a wait timed a little past its limit.
_ACQUIRE_WAIT_BUCKETS_SECONDS: Final = (
    0.001,
    0.005,
    0.025,
    0.1,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    15.0,
    20.0,
    25.0,
    30.0,
    35.0,
)
_ACQUIRE_WAIT_SECONDS = histogram(
    "threetears_pg_pool_acquire_wait_seconds",
    description="seconds a caller waited to get a pool connection (those that got one and those that ran out), by pool",
    label_names=("pool",),
    buckets=_ACQUIRE_WAIT_BUCKETS_SECONDS,
)


_TERMINATED_ON_RELEASE = counter(
    "threetears_pg_pool_connections_terminated_on_release_total",
    description="pool connections asyncpg terminated because their release ran out of its budget (a statement's "
    "cancellation never acknowledged, or a reset never answered), by pool",
    label_names=("pool",),
)


class PoolAcquireTimeoutError(PicklesWhole, TimeoutError, ResourceBusyError):
    """no connection of a platform pool came free within the wait's limit; nothing ran.

    A :class:`TimeoutError`, so a caller that answers a timed-out ``acquire`` with "pool busy" (the
    hub's broker doors; :class:`threetears.datasources.drivers.asyncpg_driver.AsyncpgDriver` on a
    borrowed pool, which raises its ``DriverPoolBusyError`` from it) answers this the same. A
    :class:`~threetears.observe.failures.ResourceBusyError`, so a request handler that fails with
    it answers its caller "busy" (``threetears.nats.RequestBusyError``), not "something broke": the statement that
    waited did not run, though earlier steps of the same handler may have.

    :param pool_name: the pool's name (``create_pool_with_startup_timeout(pool_name=...)``)
    :ptype pool_name: str
    :param max_size: the pool's ``max_size``
    :ptype max_size: int
    :param in_use: connections open and checked out when the wait ran out
    :ptype in_use: int
    :param waited_seconds: how long the caller waited
    :ptype waited_seconds: float
    :param limit_seconds: the limit it waited under: the caller's ``timeout=``, else the pool's
    :ptype limit_seconds: float
    """

    def __init__(
        self, *, pool_name: str, max_size: int, in_use: int, waited_seconds: float, limit_seconds: float
    ) -> None:
        super().__init__(
            f"pg pool {pool_name!r} had no free connection within {limit_seconds}s "
            f"(waited {waited_seconds:.2f}s; {in_use} of max_size={max_size} connections checked out); nothing ran. "
            "Look at what holds this pool's connections (long transactions, slow statements, a connection not "
            "released), its max_size, and threetears_pg_pool_acquire_wait_seconds for how long waits have been growing"
        )
        self.pool_name = pool_name
        self.max_size = max_size
        self.in_use = in_use
        self.waited_seconds = waited_seconds
        self.limit_seconds = limit_seconds


class _BoundedAcquire:
    """asyncpg's ``PoolAcquireContext``, its wait bounded and timed by its pool; awaited or entered alike.

    :param inner: asyncpg's own acquire context, made with the caller's ``timeout``
    :ptype inner: Any
    :param bounded: the pool's bounding of one wait (:meth:`BoundedAcquirePool._bounded`)
    :ptype bounded: Callable[[Awaitable[Any], float | None], Awaitable[Any]]
    :param timeout: the caller's own ``timeout=``, or None
    :ptype timeout: float | None
    """

    __slots__ = ("_bounded", "_inner", "_timeout")

    def __init__(
        self,
        inner: Any,
        bounded: Callable[[Awaitable[Any], float | None], Awaitable[Any]],
        timeout: float | None,
    ) -> None:
        self._inner = inner
        self._bounded = bounded
        self._timeout = timeout

    async def __aenter__(self) -> Any:
        """the connection, waited for under the bound.

        :return: the pool connection
        :rtype: Any
        :raises PoolAcquireTimeoutError: when no connection came free within the limit
        """
        return await self._bounded(self._inner.__aenter__(), self._timeout)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """release the connection to the pool, as asyncpg's own context does.

        :param exc_type: the exception type leaving the block, or None
        :ptype exc_type: type[BaseException] | None
        :param exc_val: the exception, or None
        :ptype exc_val: BaseException | None
        :param exc_tb: its traceback, or None
        :ptype exc_tb: TracebackType | None
        :return: nothing
        :rtype: None
        """
        await self._inner.__aexit__(exc_type, exc_val, exc_tb)

    def __await__(self) -> Generator[Any, None, Any]:
        """``await pool.acquire()``: the connection, waited for under the bound; the caller releases it.

        :return: the awaitable's iterator
        :rtype: Generator[Any, None, Any]
        """
        return self._bounded(self._awaited(), self._timeout).__await__()

    async def _awaited(self) -> Any:
        """asyncpg's own ``await pool.acquire()``.

        :return: the pool connection
        :rtype: Any
        """
        return await self._inner


class BoundedAcquirePool(asyncpg.Pool):  # type: ignore[misc]
    """an asyncpg pool whose wait for a connection is bounded, logged and counted when it runs out.

    Built only by :func:`~threetears.core.utils.pg_pool_kwargs.create_pool_with_startup_timeout`, which
    passes asyncpg's own ``create_pool`` arguments through unchanged; see the module docstring for what
    a caller sees.

    :param connect_args: asyncpg's positional pool arguments (the dsn)
    :ptype connect_args: Any
    :param pool_name: the pool's name: the error's, the log line's and the metrics' ``pool`` label
    :ptype pool_name: str
    :param acquire_timeout: the limit on a wait that names no ``timeout=``, in seconds (> 0); None waits
        without limit, an explicit opt-out
    :ptype acquire_timeout: float | None
    :param pool_kwargs: asyncpg's ``Pool`` keywords, as ``asyncpg.create_pool`` passes them
    :ptype pool_kwargs: Any
    :raises ValueError: when ``acquire_timeout`` is not positive
    """

    def __init__(
        self,
        *connect_args: Any,
        pool_name: str,
        acquire_timeout: float | None = DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS,
        **pool_kwargs: Any,
    ) -> None:
        if acquire_timeout is not None and not acquire_timeout > 0:
            raise ValueError(f"acquire_timeout must be positive seconds or None, got {acquire_timeout!r}")
        super().__init__(*connect_args, **pool_kwargs)
        self._pool_name = pool_name
        self._acquire_timeout = acquire_timeout
        # the labelled children, looked up once: a wait then costs one clock read and one observe
        self._wait_seconds = _ACQUIRE_WAIT_SECONDS.labels(pool=pool_name)
        self._timeouts = _ACQUIRE_TIMEOUTS.labels(pool=pool_name)
        self._terminated_on_release = _TERMINATED_ON_RELEASE.labels(pool=pool_name)

    @property
    def pool_name(self) -> str:
        """the pool's name, as its error, log line and metrics carry it.

        :return: the name
        :rtype: str
        """
        return self._pool_name

    @property
    def acquire_timeout(self) -> float | None:
        """the limit on a wait that names no ``timeout=``, in seconds; None when unbounded.

        :return: the limit
        :rtype: float | None
        """
        return self._acquire_timeout

    def acquire(self, *, timeout: float | None = None) -> _BoundedAcquire:
        """a connection from the pool, entered (``async with``) or awaited, its wait bounded.

        :param timeout: this wait's own limit in seconds; None for the pool's
            (:attr:`acquire_timeout`)
        :ptype timeout: float | None
        :return: the acquire, to enter or await
        :rtype: _BoundedAcquire
        """
        # asyncpg is handed the pool's limit when the caller names none: it keeps it as the release's budget
        # (module docstring). The wait itself is still bounded and named by ``_bounded``, whose own timer is
        # armed first, so it is the one that has expired whenever asyncpg's fires.
        handed = self._acquire_timeout if timeout is None else timeout
        return _BoundedAcquire(super().acquire(timeout=handed), self._bounded, timeout)

    async def release(self, connection: Any, *, timeout: float | None = None) -> None:
        """release ``connection`` to the pool, as asyncpg does; one that ran out of its budget is counted and logged.

        The budget is ``timeout``, else the acquire's (the caller's own ``timeout=``, else the pool's limit). A
        release that runs out of it has had its connection terminated by asyncpg; the pool opens a fresh one on
        demand.

        :param connection: the connection the pool handed out
        :ptype connection: Any
        :param timeout: this release's budget in seconds; None for the acquire's
        :ptype timeout: float | None
        :return: nothing
        :rtype: None
        :raises TimeoutError: asyncpg's own, when the release ran out of its budget and the connection was terminated
        """
        try:
            await super().release(connection, timeout=timeout)
        except TimeoutError:
            self._terminated_on_release.inc()
            log.error(
                f"pg pool connection terminated on release: name={self._pool_name} max_size={self.get_max_size()}: "
                "its release ran out of its budget (a statement's cancellation never acknowledged, or the reset never "
                "answered: a database peer that stopped answering); the pool opens a fresh connection on demand",
                extra={"extra_data": {"pool_name": self._pool_name, "max_size": self.get_max_size()}},
            )
            raise

    async def _bounded(self, acquiring: Awaitable[Any], timeout: float | None) -> Any:
        """``acquiring``, cut off at the limit, timed; a wait that ran out is logged, counted and named.

        A caller's own ``timeout`` is asyncpg's to apply, as it always was (asyncpg also keeps it as the
        release's default bound), so this adds no second timer for it; every ``TimeoutError`` from such a
        wait is read as the wait running out, as asyncpg's ``wait_for`` and every caller already read it.
        A wait with no ``timeout`` runs under the pool's own limit here, and only that limit expiring is
        the wait running out: a ``TimeoutError`` from inside (a connect's own bound) stays itself. asyncpg is
        handed the same limit (for the release's budget) and arms its timer after this one, at a deadline no
        earlier: the event loop runs every timer due by a given moment together, so whenever asyncpg's has
        fired, this one has too, and ``window.expired()`` reads it.

        :param acquiring: asyncpg's acquire, not yet started
        :ptype acquiring: Awaitable[Any]
        :param timeout: the caller's own limit, or None
        :ptype timeout: float | None
        :return: the pool connection
        :rtype: Any
        :raises PoolAcquireTimeoutError: when the wait ran out
        """
        limit = self._acquire_timeout if timeout is None else timeout
        loop = asyncio.get_running_loop()
        started = loop.time()
        window = asyncio.timeout(limit if timeout is None else None)
        ran_out = False
        try:
            async with window:
                connection = await acquiring
        except TimeoutError:
            ran_out = timeout is not None or window.expired()
            if not ran_out:
                raise
        waited = loop.time() - started
        self._wait_seconds.observe(waited)
        if ran_out:
            raise self._ran_out(waited, limit)
        return connection

    def _ran_out(self, waited: float, limit: float | None) -> PoolAcquireTimeoutError:
        """the error a wait that ran out raises, counted and logged once at ERROR.

        :param waited: seconds waited
        :ptype waited: float
        :param limit: the limit waited under
        :ptype limit: float | None
        :return: the error to raise
        :rtype: PoolAcquireTimeoutError
        """
        self._timeouts.inc()
        max_size = self.get_max_size()
        in_use = self.get_size() - self.get_idle_size()
        limit_seconds = waited if limit is None else limit
        error = PoolAcquireTimeoutError(
            pool_name=self._pool_name,
            max_size=max_size,
            in_use=in_use,
            waited_seconds=waited,
            limit_seconds=limit_seconds,
        )
        log.error(
            f"pg pool acquire timed out: name={self._pool_name} max_size={max_size} in_use={in_use} "
            f"limit={limit_seconds}s waited={waited:.2f}s",
            extra={
                "extra_data": {
                    "pool_name": self._pool_name,
                    "max_size": max_size,
                    "in_use": in_use,
                    "limit_seconds": limit_seconds,
                    "waited_seconds": waited,
                }
            },
        )
        return error
