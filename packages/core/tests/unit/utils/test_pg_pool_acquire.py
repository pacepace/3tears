"""a platform pool's wait for a connection is bounded, fails loudly and is counted (owner ruling 2026-12-03).

No database. Each pool is the real thing: :func:`create_pool_with_startup_timeout` builds asyncpg's own pool
(a :class:`BoundedAcquirePool`) with ``min_size=0``, so nothing connects at start, and its ``connect`` hook
returns asyncpg's own ``Connection`` over a protocol that answers at once (the shape
``test_described_statement.py`` uses). So every wait below is asyncpg's own wait on its pool's queue, entered
through asyncpg's own ``Pool.fetch`` / ``execute`` / ``acquire``; only the wire is stood in for. What is not
covered here: a pool whose connections are held by real statements on a real server (the queue they wait on
is the same one), and the ``in_use`` count while a holder is still connecting (it counts connections open
and checked out).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import pickle
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import asyncpg
import pytest
from prometheus_client import REGISTRY

from threetears.core.config import DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS
from threetears.core.utils.pg_pool_acquire import BoundedAcquirePool, PoolAcquireTimeoutError
from threetears.core.utils.pg_pool_kwargs import create_pool_with_startup_timeout
from threetears.observe.failures import ResourceBusyError

_LOGGER = "threetears.core.utils.pg_pool_acquire"
_DSN = "postgresql://u:p@127.0.0.1:1/d"
#: the limit a test that waits for it runs under: short, since the wait is asyncpg's own queue wait
_TINY = 0.05


@dataclass
class _Settings:
    server_version: str = "16.4"


@dataclass
class _Protocol:
    """the wire under asyncpg's own ``Connection``: answers every statement at once.

    Stranded (``strand``), it stands for a peer that stopped answering: a statement runs out of its time and its
    cancellation is never acknowledged. Its cancellation wait is asyncpg's own, line for line
    (``protocol.pyx`` 740-772, asyncpg 0.32.0): bounded by the budget it is given, and when that runs out the
    connection is terminated and the timeout raised. Losing the connection completes the wait (asyncpg's
    ``connection_lost`` calls ``_complete_cancel_waiters``, ``protocol.pyx`` 701).
    """

    connected: bool = True
    queries_count: int = 0
    statements: list[str] = field(default_factory=list)
    strand: bool = False
    cancel: asyncio.Future[None] | None = None
    connection: Any = None

    def get_settings(self) -> _Settings:
        return _Settings()

    def is_connected(self) -> bool:
        return self.connected

    def is_in_transaction(self) -> bool:
        return False

    def get_connection(self) -> Any:
        return self.connection

    def _is_cancelling(self) -> bool:
        return self.cancel is not None

    async def _wait_for_cancellation(self, timeout: float | None) -> float | None:
        if self.cancel is not None:
            try:
                async with asyncio.timeout(timeout):
                    await asyncio.shield(self.cancel)
            except TimeoutError:
                self.connection.terminate()
                raise
            self.cancel = None
        return timeout

    async def query(self, query: str, timeout: float | None) -> str:
        self.statements.append(query)
        if self.strand:
            # the statement ran out of its time: asyncpg asks the server to cancel it and raises the timeout
            self.cancel = asyncio.get_running_loop().create_future()
            raise TimeoutError
        return query.split()[0].upper()

    async def close(self, timeout: float | None) -> None:
        self.abort()

    def abort(self) -> None:
        self.connected = False
        if self.cancel is not None and not self.cancel.done():
            self.cancel.set_result(None)


class _Config(NamedTuple):
    """the settings asyncpg's ``Connection`` reads from its client configuration."""

    command_timeout: float | None
    statement_cache_size: int
    max_cached_statement_lifetime: int
    max_cacheable_statement_size: int


async def _connect(*_args: Any, loop: asyncio.AbstractEventLoop, connection_class: type, **_kwargs: Any) -> Any:
    """asyncpg's own connection of the pool's class, over a protocol that answers at once."""
    return connection_class(_Protocol(), None, loop, ("127.0.0.1", 1), _Config(None, 0, 0, 0), None)


def _recording(wires: list[_Protocol]) -> Callable[..., Awaitable[Any]]:
    """a connect hook like :func:`_connect` that keeps each connection's protocol in ``wires``, in order."""

    async def connect(*_args: Any, loop: asyncio.AbstractEventLoop, connection_class: type, **_kwargs: Any) -> Any:
        wire = _Protocol()
        connection = connection_class(wire, None, loop, ("127.0.0.1", 1), _Config(None, 0, 0, 0), None)
        wire.connection = connection
        wires.append(wire)
        return connection

    return connect


async def _connect_times_out(*_args: Any, **_kwargs: Any) -> Any:
    """a connect that runs out of its own bound (a backend that never answered)."""
    raise TimeoutError


PoolMaker = Callable[..., Awaitable[BoundedAcquirePool]]


@pytest.fixture
async def pools() -> AsyncIterator[PoolMaker]:
    """starts pools through the platform helper with no server; each terminated after the test."""
    made: list[asyncpg.Pool] = []

    async def make(name: str, *, sized: bool = True, **kwargs: Any) -> BoundedAcquirePool:
        """a pool of one connection, none opened at start; ``sized=False`` leaves asyncpg's own sizes."""
        sizes: dict[str, Any] = {"min_size": 0, "max_size": 1} if sized else {}
        options: dict[str, Any] = {**sizes, "connect": _connect, **kwargs}
        pool = await create_pool_with_startup_timeout(_DSN, pool_name=name, startup_timeout=2.0, **options)
        made.append(pool)
        assert isinstance(pool, BoundedAcquirePool)
        return pool

    yield make
    for pool in made:
        pool.terminate()


def _timeouts(pool: str) -> float:
    value = REGISTRY.get_sample_value("threetears_pg_pool_acquire_timeouts_total", {"pool": pool})
    return 0.0 if value is None else value


def _waits(pool: str) -> float:
    value = REGISTRY.get_sample_value("threetears_pg_pool_acquire_wait_seconds_count", {"pool": pool})
    return 0.0 if value is None else value


def _terminated(pool: str) -> float:
    value = REGISTRY.get_sample_value("threetears_pg_pool_connections_terminated_on_release_total", {"pool": pool})
    return 0.0 if value is None else value


def _errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == _LOGGER and record.levelno == logging.ERROR]


async def _until_waiting(task: asyncio.Task[Any]) -> None:
    """let ``task`` run until it blocks (it waits on the pool's queue); it must not have finished."""
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()


class TestAFullPool:
    """with every connection held, a wait runs out at the limit as a named, logged, counted error."""

    async def test_an_implicit_acquire_raises_the_named_error_logs_once_and_counts(
        self, pools: PoolMaker, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Flips if ``pool.fetch`` on a full pool waits for ever again (asyncpg's default), raises a bare
        TimeoutError, logs nothing, or counts nothing."""
        pool = await pools("acq_implicit", acquire_timeout=_TINY)
        held = await pool.acquire()
        before = _timeouts("acq_implicit")

        with caplog.at_level(logging.ERROR, logger=_LOGGER), pytest.raises(PoolAcquireTimeoutError) as raised:
            await pool.fetch("SELECT 1")

        error = raised.value
        assert isinstance(error, TimeoutError)
        # it declares a resource it waits for ran out, so a request handler failing with it answers its caller "busy"
        assert isinstance(error, ResourceBusyError)
        assert (error.pool_name, error.max_size, error.in_use, error.limit_seconds) == ("acq_implicit", 1, 1, _TINY)
        assert error.waited_seconds > 0
        assert "acq_implicit" in str(error)
        assert "max_size=1" in str(error)
        assert _timeouts("acq_implicit") == before + 1
        (logged,) = _errors(caplog)
        assert "name=acq_implicit" in logged.getMessage()
        assert "max_size=1 in_use=1" in logged.getMessage()
        assert f"limit={_TINY}s" in logged.getMessage()
        await pool.release(held)

    async def test_every_implicit_acquire_asyncpg_makes_is_bounded(self, pools: PoolMaker) -> None:
        """Pins the asyncpg shape the bound rests on: every ``Pool`` method that takes a connection takes it through
        the public ``self.acquire()`` (asyncpg 0.32.0 ``pool.py`` 708-959). Flips if a release moves one of them
        past ``acquire`` (it would then wait for ever on a full pool, and this test would hang to its own bound)."""
        pool = await pools("acq_every_implicit", acquire_timeout=_TINY)
        held = await pool.acquire()
        calls: dict[str, Callable[[], Awaitable[Any]]] = {
            "execute": lambda: pool.execute("SELECT 1"),
            "executemany": lambda: pool.executemany("SELECT $1", [(1,)]),
            "fetch": lambda: pool.fetch("SELECT 1"),
            "fetchval": lambda: pool.fetchval("SELECT 1"),
            "fetchrow": lambda: pool.fetchrow("SELECT 1"),
            "fetchmany": lambda: pool.fetchmany("SELECT $1", [(1,)]),
            "copy_from_table": lambda: pool.copy_from_table("t", output="/dev/null"),
            "copy_from_query": lambda: pool.copy_from_query("SELECT 1", output="/dev/null"),
            "copy_to_table": lambda: pool.copy_to_table("t", source="/dev/null"),
            "copy_records_to_table": lambda: pool.copy_records_to_table("t", records=[]),
        }
        assert set(calls) == {
            name
            for name, member in inspect.getmembers(asyncpg.Pool, inspect.iscoroutinefunction)
            if "self.acquire()" in inspect.getsource(member)
        }
        before = _timeouts("acq_every_implicit")
        for name, call in calls.items():
            with pytest.raises(PoolAcquireTimeoutError):
                await asyncio.wait_for(call(), timeout=5.0)
            assert _timeouts("acq_every_implicit") == before + 1, name
            before += 1
        await pool.release(held)

    async def test_an_explicit_acquire_entered_or_awaited_raises_the_named_error(self, pools: PoolMaker) -> None:
        """Flips if ``async with pool.acquire()`` or ``await pool.acquire()`` escapes the pool's limit."""
        pool = await pools("acq_explicit_forms", acquire_timeout=_TINY)
        held = await pool.acquire()
        before = _timeouts("acq_explicit_forms")

        with pytest.raises(PoolAcquireTimeoutError):
            async with pool.acquire():
                pytest.fail("a full pool handed out a connection")
        with pytest.raises(PoolAcquireTimeoutError):
            await pool.acquire()

        assert _timeouts("acq_explicit_forms") == before + 2
        await pool.release(held)

    async def test_a_callers_own_timeout_wins_and_runs_out_as_the_same_error(
        self, pools: PoolMaker, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Flips if a caller's ``timeout=`` is overridden by the pool's limit, or its expiry is a bare TimeoutError
        that is neither logged nor counted (every exhausted wait must look the same)."""
        pool = await pools("acq_callers_timeout")
        assert pool.acquire_timeout == DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS
        held = await pool.acquire()
        before = _timeouts("acq_callers_timeout")

        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            with pytest.raises(PoolAcquireTimeoutError) as entered:
                async with pool.acquire(timeout=_TINY):
                    pytest.fail("a full pool handed out a connection")
            with pytest.raises(PoolAcquireTimeoutError) as awaited:
                await pool.acquire(timeout=_TINY)

        assert entered.value.limit_seconds == awaited.value.limit_seconds == _TINY
        assert _timeouts("acq_callers_timeout") == before + 2
        assert len(_errors(caplog)) == 2
        await pool.release(held)


class TestAWaitThatEndsOtherwise:
    async def test_a_wait_that_gets_a_connection_in_time_succeeds_and_is_observed(self, pools: PoolMaker) -> None:
        """Flips if a wait that got its connection is refused, or is missing from the wait histogram."""
        pool = await pools("acq_in_time")
        waits_before = _waits("acq_in_time")
        held = await pool.acquire()
        waiting = asyncio.create_task(pool.execute("SELECT 1"))
        await _until_waiting(waiting)

        await pool.release(held)

        assert await waiting == "SELECT"
        assert _waits("acq_in_time") == waits_before + 2
        assert _timeouts("acq_in_time") == 0

    async def test_an_unbounded_pool_waits(self, pools: PoolMaker) -> None:
        """Flips if ``acquire_timeout=None`` (the explicit opt-out) is bounded after all."""
        pool = await pools("acq_unbounded", acquire_timeout=None)
        assert pool.acquire_timeout is None
        held = await pool.acquire()
        waiting = asyncio.create_task(pool.fetch("SELECT 1"))

        done, _pending = await asyncio.wait({waiting}, timeout=_TINY * 4)

        assert not done
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert _timeouts("acq_unbounded") == 0
        await pool.release(held)

    async def test_a_cancelled_wait_propagates_and_counts_nothing(self, pools: PoolMaker) -> None:
        """Flips if cancelling a waiter is turned into a timeout, or counted or observed as one."""
        pool = await pools("acq_cancelled")
        held = await pool.acquire()
        waits_before = _waits("acq_cancelled")
        waiting = asyncio.create_task(pool.fetch("SELECT 1"))
        await _until_waiting(waiting)

        waiting.cancel()

        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert _timeouts("acq_cancelled") == 0
        assert _waits("acq_cancelled") == waits_before
        await pool.release(held)

    async def test_a_connects_own_timeout_is_not_a_full_pool(self, pools: PoolMaker) -> None:
        """Flips if a TimeoutError from inside the wait (a connect that ran out of its own bound, with the pool
        not full) is reported and counted as the pool having no connection to spare."""
        pool = await pools("acq_connect_timeout", connect=_connect_times_out)

        with pytest.raises(TimeoutError) as raised:
            await pool.fetch("SELECT 1")

        assert not isinstance(raised.value, PoolAcquireTimeoutError)
        assert _timeouts("acq_connect_timeout") == 0


class TestARelease:
    """a release is bounded: a connection whose cancellation is never acknowledged is terminated, not held for ever."""

    def test_the_asyncpg_shape_it_rests_on(self) -> None:
        """Pins asyncpg's route from an acquire's timeout to the release's budget (asyncpg 0.32.0 ``pool.py``). Flips
        if a release stops going through the public ``Pool.release`` or stops defaulting to the acquire's timeout."""
        assert "self.pool.release(con)" in inspect.getsource(asyncpg.pool.PoolAcquireContext.__aexit__)
        assert "timeout = ch._timeout" in inspect.getsource(asyncpg.pool.Pool.release)
        assert "ch._timeout = timeout" in inspect.getsource(asyncpg.pool.Pool)
        holder_release = inspect.getsource(asyncpg.pool.PoolConnectionHolder.release)
        assert "_wait_for_cancellation(" in holder_release
        assert "budget" in holder_release

    async def test_a_stranded_connection_is_terminated_at_the_limit_and_replaced(
        self, pools: PoolMaker, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Flips if a connection whose statement timed out and whose cancel is never acknowledged stays checked out
        for ever (asyncpg's release budget was None for an acquire that named no timeout), or is not counted and
        logged, or the pool does not serve the next acquire on a fresh connection."""
        wires: list[_Protocol] = []
        pool = await pools("rel_stranded", acquire_timeout=_TINY, connect=_recording(wires))
        before = _terminated("rel_stranded")

        with caplog.at_level(logging.ERROR, logger=_LOGGER):
            with pytest.raises(TimeoutError):
                async with pool.acquire() as connection:
                    wires[0].strand = True
                    await connection.execute("SELECT pg_sleep(60)")

        assert not wires[0].connected
        assert _terminated("rel_stranded") == before + 1
        (logged,) = [record for record in _errors(caplog) if "terminated on release" in record.getMessage()]
        assert "name=rel_stranded" in logged.getMessage()
        assert await pool.execute("SELECT 1") == "SELECT"
        assert len(wires) == 2
        assert wires[1].statements[0] == "SELECT 1"

    async def test_a_connection_released_normally_is_kept_and_reused(self, pools: PoolMaker) -> None:
        """Flips if bounding the release costs a healthy connection its place in the pool."""
        wires: list[_Protocol] = []
        pool = await pools("rel_normal", connect=_recording(wires))

        async with pool.acquire() as connection:
            await connection.execute("SELECT 1")
        await pool.execute("SELECT 2")

        assert len(wires) == 1
        assert wires[0].connected
        assert _terminated("rel_normal") == 0

    async def test_a_callers_own_timeout_is_its_releases_budget(self, pools: PoolMaker) -> None:
        """Flips if the pool's limit replaces a caller's own ``timeout=`` as its release's budget: the pool's limit
        here is 30 s, and the release must end at the caller's 0.05 s."""
        wires: list[_Protocol] = []
        pool = await pools("rel_callers", connect=_recording(wires))
        assert pool.acquire_timeout == DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS

        async def stranded_by_the_caller() -> None:
            async with pool.acquire(timeout=_TINY) as connection:
                wires[0].strand = True
                await connection.execute("SELECT pg_sleep(60)")

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(stranded_by_the_caller(), timeout=5.0)
        assert not wires[0].connected
        assert _terminated("rel_callers") == 1

    async def test_an_unbounded_pool_keeps_asyncpgs_unbounded_release(self, pools: PoolMaker) -> None:
        """Flips if ``acquire_timeout=None`` (the explicit opt-out) bounds the release after all: it waits for the
        cancellation until it is acknowledged, then keeps the connection."""
        wires: list[_Protocol] = []
        pool = await pools("rel_unbounded", acquire_timeout=None, connect=_recording(wires))
        connection = await pool.acquire()
        wires[0].strand = True
        with pytest.raises(TimeoutError):
            await connection.execute("SELECT pg_sleep(60)")
        wires[0].strand = False

        releasing = asyncio.create_task(pool.release(connection))
        done, _pending = await asyncio.wait({releasing}, timeout=_TINY * 4)
        assert not done
        assert wires[0].cancel is not None
        wires[0].cancel.set_result(None)
        await releasing

        assert wires[0].connected
        assert _terminated("rel_unbounded") == 0
        await pool.execute("SELECT 1")
        assert len(wires) == 1


class TestTheWaitHistogram:
    async def test_it_resolves_waits_up_to_the_limit_and_past_it(self, pools: PoolMaker) -> None:
        """Flips if the wait histogram loses its bucket at the default limit (prometheus' default buckets stop at 10 s,
        so a wait between 10 s and the limit was only ``+Inf``), resolves nothing between 10 s and the limit, or has
        none above it for a caller's own longer limit. Tied to the constant: a changed limit fails here."""
        pool = await pools("acq_buckets")
        await pool.release(await pool.acquire())
        bounds = sorted(
            float(sample.labels["le"])
            for family in REGISTRY.collect()
            for sample in family.samples
            if sample.name == "threetears_pg_pool_acquire_wait_seconds_bucket"
            and sample.labels["pool"] == "acq_buckets"
        )

        assert DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS in bounds
        between = [bound for bound in bounds if 10.0 < bound < DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS]
        assert len(between) >= 2
        assert any(DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS < bound < float("inf") for bound in bounds)
        assert bounds[0] <= 0.001


class TestThePoolTheHelperBuilds:
    async def test_it_starts_as_asyncpgs_create_pool_would(self, pools: PoolMaker) -> None:
        """Flips if the helper's pool loses asyncpg's own ``create_pool`` defaults (sizes, recycling) or the
        name and limit it was given."""
        defaults = inspect.signature(asyncpg.create_pool).parameters
        pool = await pools("acq_defaults", sized=False)

        assert (pool.get_min_size(), pool.get_max_size()) == (
            defaults["min_size"].default,
            defaults["max_size"].default,
        )
        assert pool.pool_name == "acq_defaults"
        assert pool.acquire_timeout == DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS == 30.0

    @pytest.mark.parametrize("limit", [0, -1.0])
    async def test_a_limit_that_is_not_positive_is_refused(self, pools: PoolMaker, limit: float) -> None:
        """Flips if a zero or negative limit (every wait failing at once) is accepted."""
        with pytest.raises(ValueError, match="acquire_timeout"):
            await pools("acq_bad_limit", acquire_timeout=limit)


def test_an_acquire_timeout_crosses_a_process_whole() -> None:
    """the busy refusal comes back pickled as itself: its type, text and the pool's facts."""
    refused = PoolAcquireTimeoutError(pool_name="l3", max_size=4, in_use=4, waited_seconds=2.5, limit_seconds=2.0)
    back = pickle.loads(pickle.dumps(refused))
    assert type(back) is PoolAcquireTimeoutError
    assert isinstance(back, TimeoutError) and isinstance(back, ResourceBusyError)
    assert str(back) == str(refused)
    assert (back.pool_name, back.max_size, back.in_use, back.waited_seconds, back.limit_seconds) == (
        "l3",
        4,
        4,
        2.5,
        2.0,
    )
