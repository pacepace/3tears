"""unit tests for :class:`RedshiftDriver` against a mocked ``redshift_connector``.

scope: driver construction + close-concurrency + cache routing +
SQL-constant + secret-resolution + cancellation-callback code paths
that don't need a real Redshift cluster.

live cancellation against a real cluster is covered by
``tests/integration/test_redshift_driver_live.py``. these unit tests
mock the connector module so cancellation paths can be exercised
deterministically.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import socket
import threading
import weakref
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from redshift_connector.error import InterfaceError, ProgrammingError

from threetears.datasources.config import RedshiftConnectionConfig
from threetears.datasources.drivers import (
    DriverAuthError,
    DriverConnectError,
    DriverMissingCredentialError,
)
from threetears.datasources.drivers import redshift_driver as redshift_driver_module
from threetears.datasources.drivers.redshift_driver import RedshiftDriver
from threetears.datasources.drivers.sync_bridge import AsyncSyncBridge
from threetears.datasources.entities import DataSourceType

from .helpers.driver_shims import RedshiftConnectionWithSocket
from .helpers.executor_shims import keep_executor_work


def _is_set_stmt_timeout(sql: str) -> bool:
    """test helper: classify a SQL string as the SET statement_timeout call.

    Redshift rejects bind parameters in ``SET``, so the driver inlines
    the integer milliseconds value into the SQL text. tests filter
    on the canonical prefix rather than an exact-match constant.

    :param sql: SQL text from a ``cursor.execute`` call
    :ptype sql: str
    :return: True iff this is the SET statement_timeout call
    :rtype: bool
    """
    return sql.startswith("SET statement_timeout")


def _is_open_setup_stmt(sql: str) -> bool:
    """test helper: classify a SQL string as a connection-open setup call.

    the driver issues a handful of statements at connection-open time
    that are NOT the caller's query: ``SET statement_timeout``,
    ``SET search_path``, and ``SELECT pg_backend_pid()`` (the last
    captures the server-side backend pid so the cancel path can issue
    ``pg_terminate_backend``). tests that want only the caller's query
    filter these out.

    :param sql: SQL text from a ``cursor.execute`` call
    :ptype sql: str
    :return: True iff this is an open-time setup statement
    :rtype: bool
    """
    return sql.startswith("SET ") or sql.startswith("SELECT pg_backend_pid")


#: the privilege test every catalog query applies: the datasource's own user can SELECT the table,
#: named schema-qualified and quoted so a mixed-case or keyword name resolves to itself
_SELECTABLE = (
    "CASE WHEN has_schema_privilege(current_user, table_schema, 'USAGE') "
    "THEN has_table_privilege(current_user, quote_ident(table_schema) || '.' || quote_ident(table_name), 'SELECT') "
    "ELSE FALSE END"
)

#: the error a relation dropped between SVV_TABLES' listing and the privilege check raises
_UNDEFINED_RELATION = {"S": "ERROR", "C": "42P01", "M": 'relation "s1.doomed" does not exist'}

_BASE_LOGGER = "threetears.datasources.drivers.base"


def _left_out(caplog: pytest.LogCaptureFixture) -> list[str]:
    """the messages saying the catalog left relations out for want of a grant."""
    return [r.getMessage() for r in caplog.records if r.name == _BASE_LOGGER and "cannot SELECT" in r.getMessage()]


# ---------------------------------------------------------------------------
# Mock builder
# ---------------------------------------------------------------------------


def _build_mock_connection(
    *,
    fetchall_rows: list[tuple[Any, ...]] | None = None,
    description: list[tuple[str, Any]] | None = None,
    fetchone_row: tuple[Any, ...] | None = None,
    fetchmany_chunks: list[list[tuple[Any, ...]]] | None = None,
) -> MagicMock:
    """build a MagicMock that behaves like a ``redshift_connector.Connection``.

    cursor + connection cycles work as expected; ``execute`` / ``fetchall``
    / ``fetchmany`` / ``fetchone`` return the configured sequences.

    :param fetchall_rows: rows ``cursor.fetchall()`` returns
    :ptype fetchall_rows: list[tuple] | None
    :param description: ``cursor.description`` value (list of column
        descriptors; only the first element of each is used)
    :ptype description: list[tuple] | None
    :param fetchone_row: row ``cursor.fetchone()`` returns
    :ptype fetchone_row: tuple | None
    :param fetchmany_chunks: successive return values for fetchmany;
        the final element should be ``[]`` to terminate the loop
    :ptype fetchmany_chunks: list[list[tuple]] | None
    :return: connection mock with cursor/close/commit wired; the cursor every
        ``conn.cursor()`` call returns is on ``conn.recorded_cursor``
    :rtype: MagicMock
    """
    conn = MagicMock(name="MockRedshiftConn")
    cursor = MagicMock(name="MockRedshiftCursor")
    cursor.description = description or []
    cursor.fetchall = MagicMock(return_value=fetchall_rows or [])
    cursor.fetchone = MagicMock(return_value=fetchone_row)
    if fetchmany_chunks is not None:
        cursor.fetchmany = MagicMock(side_effect=fetchmany_chunks)
    else:
        cursor.fetchmany = MagicMock(return_value=[])
    cursor.execute = MagicMock(return_value=None)
    cursor.close = MagicMock(return_value=None)
    conn.cursor = MagicMock(return_value=cursor)
    conn.commit = MagicMock(return_value=None)
    conn.close = MagicMock(return_value=None)
    # surface the cursor on the conn mock for assertions.
    conn.recorded_cursor = cursor
    return conn


#: the env var every config in this module resolves its password from. the driver
#: refuses to connect without one -- an empty password is a failed login Redshift
#: counts toward locking the account -- so even the mocked path carries a real ref.
_TEST_PASSWORD_ENV = "TEST_REDSHIFT_DRIVER_PW"
_TEST_PASSWORD_REF = f"env://{_TEST_PASSWORD_ENV}"
_TEST_PASSWORD = "unit-test-redshift-password"


@pytest.fixture(autouse=True)
def _redshift_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """make :data:`_TEST_PASSWORD_REF` resolvable for every test in this module.

    :param monkeypatch: pytest's environment patcher
    :ptype monkeypatch: pytest.MonkeyPatch
    :return: None
    :rtype: None
    """
    monkeypatch.setenv(_TEST_PASSWORD_ENV, _TEST_PASSWORD)


@pytest.fixture
def redshift_config() -> RedshiftConnectionConfig:
    """default :class:`RedshiftConnectionConfig` for the unit tests.

    carries a resolvable ``password_ref``: the driver refuses a connect with no
    password before calling ``redshift_connector.connect`` at all.
    """
    return RedshiftConnectionConfig(
        datasource_type=DataSourceType.REDSHIFT,
        host="rs.example.com",
        port=5439,
        database="analytics",
        username="rs_user",
        password_ref=_TEST_PASSWORD_REF,
        executor_max_workers=2,
        connection_cache_size=2,
        query_timeout_seconds=60,
    )


async def _fetch_without_a_password(**driver_kwargs: Any) -> None:
    """run one query on a driver whose config names no password, so it refuses by name.

    the refusal names the datasource the driver was built for, which is how a test reads
    the ``datasource_name`` a driver carries without reaching into it.

    :param driver_kwargs: keyword arguments for :class:`RedshiftDriver`
    :ptype driver_kwargs: Any
    :return: nothing; raises :class:`DriverMissingCredentialError`
    :rtype: None
    """
    config = RedshiftConnectionConfig(
        datasource_type=DataSourceType.REDSHIFT,
        host="rs.example.com",
        database="analytics",
        username="rs_user",
        password_ref=None,
    )
    driver = RedshiftDriver(config, **driver_kwargs)
    try:
        await driver.fetch("SELECT 1")
    finally:
        await driver.close()


def _signals_its_close(conn: MagicMock) -> threading.Event:
    """an event ``conn``'s ``close`` sets, on whichever thread calls it.

    the GC-time drain runs on the thread whose collection frees the driver. a bridge worker's
    collection can free it first, so the close lands on that thread after the test's own
    ``gc.collect()`` has returned: a test waits on this event rather than asserting at once.

    :param conn: a connection mock from :func:`_build_mock_connection`
    :ptype conn: MagicMock
    :return: the event, set by the first close
    :rtype: threading.Event
    """
    closed = threading.Event()
    conn.close.side_effect = lambda *args, **kwargs: closed.set()
    return closed


async def _wait_for(closed: threading.Event) -> None:
    """wait, off the loop thread, until ``closed`` is set; fail if the drain never runs.

    :param closed: an event from :func:`_signals_its_close`
    :ptype closed: threading.Event
    :return: nothing
    :rtype: None
    """
    assert await asyncio.to_thread(closed.wait, 10.0), "the driver was collected but its cached connection never closed"


async def _cache_both(driver: RedshiftDriver, first: MagicMock, second: MagicMock) -> None:
    """put two connections in ``driver``'s cache the way production does: two concurrent queries.

    each query's statement waits until both are in flight, so the driver must open a second
    connection rather than reuse the first; both go back to the cache on release.

    :param driver: a driver with ``connection_cache_size`` of at least two
    :ptype driver: RedshiftDriver
    :param first: the connection the first login returns
    :ptype first: MagicMock
    :param second: the connection the second login returns
    :ptype second: MagicMock
    :return: nothing
    :rtype: None
    """
    both_in_flight = threading.Barrier(2, timeout=5.0)

    def _wait_for_the_other(*args: Any, **kwargs: Any) -> None:
        if args and _is_open_setup_stmt(args[0]):
            return
        both_in_flight.wait()

    for conn in (first, second):
        conn.recorded_cursor.execute.side_effect = _wait_for_the_other
    with patch(
        "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
        side_effect=[first, second],
    ):
        await asyncio.gather(driver.fetch("SELECT 1"), driver.fetch("SELECT 2"))


async def _assert_next_query_logs_in_afresh(driver: RedshiftDriver, evicted: MagicMock) -> None:
    """assert ``evicted`` is out of the cache: the next query logs in again and never runs on it.

    :param driver: the driver that should have dropped ``evicted``
    :ptype driver: RedshiftDriver
    :param evicted: the connection that must not be handed out again
    :ptype evicted: MagicMock
    :return: nothing
    :rtype: None
    """
    fresh = _build_mock_connection(fetchall_rows=[], description=[])
    with patch(
        "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
        return_value=fresh,
    ) as connect_mock:
        await driver.fetch("SELECT 'after eviction'")
    connect_mock.assert_called_once()
    assert any(c.args and c.args[0] == "SELECT 'after eviction'" for c in fresh.recorded_cursor.execute.call_args_list)
    assert not any(
        c.args and c.args[0] == "SELECT 'after eviction'" for c in evicted.recorded_cursor.execute.call_args_list
    )


class _SetOnWarning(logging.Handler):
    """a log handler that sets an event when a WARNING whose message contains a phrase is logged."""

    def __init__(self, event: threading.Event, *, containing: str) -> None:
        """
        :param event: the event to set
        :ptype event: threading.Event
        :param containing: the phrase, matched case-insensitively
        :ptype containing: str
        """
        super().__init__(level=logging.WARNING)
        self._event = event
        self._containing = containing.lower()

    def emit(self, record: logging.LogRecord) -> None:
        """set the event when ``record`` is the awaited WARNING.

        :param record: the record logged
        :ptype record: logging.LogRecord
        :return: None
        :rtype: None
        """
        if record.levelno == logging.WARNING and self._containing in record.getMessage().lower():
            self._event.set()


# ---------------------------------------------------------------------------
# Construction + lifecycle
# ---------------------------------------------------------------------------


class TestConstruction:
    """``__init__`` captures config + bridge + cache; no I/O."""

    @pytest.mark.asyncio
    async def test_init_does_not_open_connection(self, redshift_config: RedshiftConnectionConfig) -> None:
        """constructing the driver opens nothing; the first query opens one, with the config's identity."""
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(redshift_config)
            connect_mock.assert_not_called()
            # not closed at construction: a query goes through, and it is a cache MISS
            # (the cache starts empty), logging in with the config it was built from.
            await driver.fetch("SELECT 1")
            connect_mock.assert_called_once()
            kwargs = connect_mock.call_args.kwargs
            assert (kwargs["host"], kwargs["port"], kwargs["database"], kwargs["user"]) == (
                redshift_config.host,
                redshift_config.port,
                redshift_config.database,
                redshift_config.username,
            )
            await driver.close()

    def test_init_bridge_sized_from_config(self, redshift_config: RedshiftConnectionConfig) -> None:
        """the bridge is built with ``executor_max_workers`` from the config."""
        with patch.object(
            redshift_driver_module,
            "AsyncSyncBridge",
            wraps=AsyncSyncBridge,
        ) as bridge_cls:
            RedshiftDriver(redshift_config)
        assert bridge_cls.call_args.kwargs["max_workers"] == 2

    @pytest.mark.asyncio
    async def test_init_datasource_name_default_is_unknown(self) -> None:
        """omitting ``datasource_name`` defaults to ``"unknown"`` -- the name a refusal reports."""
        with pytest.raises(DriverMissingCredentialError, match="datasource 'unknown'"):
            await _fetch_without_a_password()

    @pytest.mark.asyncio
    async def test_init_datasource_name_captured(self) -> None:
        """a passed ``datasource_name`` is the name the driver reports itself under."""
        with pytest.raises(DriverMissingCredentialError, match="datasource 'ots'"):
            await _fetch_without_a_password(datasource_name="ots")

    @pytest.mark.asyncio
    async def test_init_registers_finalize(self, redshift_config: RedshiftConnectionConfig) -> None:
        """a driver collected without ``close`` still closes its cached connection (pod-crash mitigation)."""
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
        conn.close.assert_not_called()
        closed = _signals_its_close(conn)
        del driver
        gc.collect()
        await _wait_for(closed)
        conn.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_finalize_runs_while_executors_keep_their_work(
        self,
        redshift_config: RedshiftConnectionConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """an executor still holding its finished work does not keep the driver alive: one collection closes it."""
        kept = keep_executor_work(monkeypatch)
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
        assert kept, "the fetch ran no work on an executor"
        conn.close.assert_not_called()
        del driver
        gc.collect()
        conn.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_failed_statement_kept_by_its_executor_does_not_keep_the_driver(
        self,
        redshift_config: RedshiftConnectionConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """a failed statement's error, still held by its executor, does not keep the driver alive."""
        kept = keep_executor_work(monkeypatch)
        conn = _build_mock_connection(fetchall_rows=[], description=[])

        def _execute(sql: str, *args: Any) -> None:
            if sql == "SELECT 1":
                raise ProgrammingError("boom")

        conn.recorded_cursor.execute.side_effect = _execute
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            failed = False
            try:
                await driver.fetch("SELECT 1")
            except ProgrammingError:
                failed = True
        assert failed
        assert kept, "the fetch ran no work on an executor"
        gone = weakref.ref(driver)
        del driver
        gc.collect()
        assert gone() is None

    @pytest.mark.asyncio
    async def test_finalize_drains_cache_added_after_init(
        self,
        redshift_config: RedshiftConnectionConfig,
    ) -> None:
        """finalize closes connections added to the cache POST-init.

        regression guard for the bug where ``weakref.finalize`` was
        registered with a snapshot of the cache at init time, when the
        cache is empty due to lazy-fill. the finalize MUST see the live
        cache state at GC time so connections added between init and GC
        actually get closed.
        """
        driver = RedshiftDriver(redshift_config)
        c1 = _build_mock_connection()
        c2 = _build_mock_connection()
        await _cache_both(driver, c1, c2)
        c1_closed, c2_closed = _signals_its_close(c1), _signals_its_close(c2)
        del driver
        gc.collect()
        await _wait_for(c1_closed)
        await _wait_for(c2_closed)
        c1.close.assert_called_once()
        c2.close.assert_called_once()


class TestClose:
    """close() concurrency contract per DS-09-12 / DS-11-10."""

    @pytest.mark.asyncio
    async def test_close_idempotent(self, redshift_config: RedshiftConnectionConfig) -> None:
        """second :meth:`close` is a no-op: it neither raises nor closes anything twice."""
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
        await driver.close()
        with pytest.raises(RuntimeError, match="closed"):
            await driver.fetch("SELECT 1")
        # second call: no-op
        await driver.close()
        conn.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_drains_cache(self, redshift_config: RedshiftConnectionConfig) -> None:
        """every cached connection has ``close`` called on close(), exactly once."""
        driver = RedshiftDriver(redshift_config)
        c1 = _build_mock_connection()
        c2 = _build_mock_connection()
        await _cache_both(driver, c1, c2)
        await driver.close()
        c1.close.assert_called_once()
        c2.close.assert_called_once()
        # nothing is left behind for the GC-time drain to close again.
        del driver
        gc.collect()
        c1.close.assert_called_once()
        c2.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_methods_reject_after_close(self, redshift_config: RedshiftConnectionConfig) -> None:
        """every public method raises :class:`RuntimeError` post-close."""
        driver = RedshiftDriver(redshift_config)
        await driver.close()
        with pytest.raises(RuntimeError, match="closed"):
            await driver.fetch("SELECT 1")
        with pytest.raises(RuntimeError, match="closed"):
            await driver.execute("SELECT 1")
        with pytest.raises(RuntimeError, match="closed"):
            await driver.list_tables(["s"])
        with pytest.raises(RuntimeError, match="closed"):
            await driver.list_columns(["s"])
        with pytest.raises(RuntimeError, match="closed"):
            await driver.table_hashes(["s"])
        with pytest.raises(RuntimeError, match="closed"):
            await driver.test_connection()

    @pytest.mark.asyncio
    async def test_fetch_iter_rejects_after_close(self, redshift_config: RedshiftConnectionConfig) -> None:
        """:meth:`fetch_iter` (async generator) also raises post-close."""
        driver = RedshiftDriver(redshift_config)
        await driver.close()
        with pytest.raises(RuntimeError, match="closed"):
            async for _row in driver.fetch_iter("SELECT 1"):
                pass  # pragma: no cover

    @pytest.mark.asyncio
    async def test_close_detaches_finalize(self, redshift_config: RedshiftConnectionConfig) -> None:
        """post-close, the GC-time drain is detached: a closed connection is not closed again."""
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
        await driver.close()
        conn.close.assert_called_once()
        del driver
        gc.collect()
        conn.close.assert_called_once()


# ---------------------------------------------------------------------------
# Connection caching
# ---------------------------------------------------------------------------


class TestConnectionCaching:
    """cache hit/miss + release routing."""

    @pytest.mark.asyncio
    async def test_first_fetch_misses_then_caches(self, redshift_config: RedshiftConnectionConfig) -> None:
        """initial fetch: opens a fresh connection + caches it on release."""
        conn = _build_mock_connection(
            fetchall_rows=[(1, "alpha")],
            description=[("a", None), ("b", None)],
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(redshift_config)
            rows = await driver.fetch("SELECT a, b FROM t")
            assert rows == [{"a": 1, "b": "alpha"}]
            # connect called once on miss
            connect_mock.assert_called_once()
            # connection released back to cache: the next query reuses it
            await driver.fetch("SELECT a, b FROM t")
            connect_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_connect_passes_default_sslmode(self, redshift_config: RedshiftConnectionConfig) -> None:
        """the config's sslmode (default verify-ca) is passed to connect."""
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
            assert connect_mock.call_args.kwargs["sslmode"] == "verify-ca"

    @pytest.mark.asyncio
    async def test_connect_passes_aggressive_tcp_keepalive(self, redshift_config: RedshiftConnectionConfig) -> None:
        """the config's TCP keepalive tuning is applied so the OS detects a half-dead
        socket in ~1 min (not the ~2h system default). redshift_connector.connect (2.1.7)
        accepts ONLY the tcp_keepalive bool, so the granular idle/interval/count are set
        via setsockopt on the underlying socket -- passing them as connect kwargs raises
        TypeError (the regression that silently broke every datasource connection).
        """
        conn = RedshiftConnectionWithSocket(_build_mock_connection(fetchall_rows=[], description=[]))
        # the socket the connection carries where redshift_connector keeps it.
        usock = conn.socket
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
            kwargs = connect_mock.call_args.kwargs
            # only the supported bool reaches connect; the granular knobs must NOT
            # (they raise TypeError against the real redshift_connector).
            assert kwargs["tcp_keepalive"] is True
            assert "tcp_keepalive_idle" not in kwargs
            assert "tcp_keepalive_interval" not in kwargs
            assert "tcp_keepalive_count" not in kwargs
            # the granular tuning is applied via setsockopt on the underlying socket.
            opts = {(call.args[0], call.args[1]): call.args[2] for call in usock.setsockopt.call_args_list}
            # SO_KEEPALIVE is always enabled.
            assert opts[(socket.SOL_SOCKET, socket.SO_KEEPALIVE)] == 1
            # each granular option is applied when the platform exposes it -- Linux (hub
            # container) has all three; macOS lacks TCP_KEEPIDLE. the driver skips an
            # absent option (getattr-guarded), so the test mirrors that guard.
            expected_granular = {"TCP_KEEPIDLE": 30, "TCP_KEEPINTVL": 10, "TCP_KEEPCNT": 3}
            applied_any = False
            for opt_name, value in expected_granular.items():
                opt = getattr(socket, opt_name, None)
                if opt is not None:
                    assert opts[(socket.IPPROTO_TCP, opt)] == value
                    applied_any = True
            assert applied_any, "no granular keepalive option applied on this platform"

    @staticmethod
    async def _applied_keepalive(cfg: RedshiftConnectionConfig) -> dict[str, int]:
        """open one connection with ``cfg`` and read back the keepalive the driver set.

        :param cfg: the connection config to open with
        :ptype cfg: RedshiftConnectionConfig
        :return: ``{"TCP_KEEPIDLE" | "TCP_KEEPINTVL" | "TCP_KEEPCNT": value}`` for each
            option this platform exposes
        :rtype: dict[str, int]
        """
        conn = RedshiftConnectionWithSocket(_build_mock_connection(fetchall_rows=[], description=[]))
        usock = conn.socket
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            await RedshiftDriver(cfg).fetch("SELECT 1")
        opts = {(call.args[0], call.args[1]): call.args[2] for call in usock.setsockopt.call_args_list}
        applied: dict[str, int] = {}
        for opt_name in ("TCP_KEEPIDLE", "TCP_KEEPINTVL", "TCP_KEEPCNT"):
            opt = getattr(socket, opt_name, None)
            if opt is not None:
                applied[opt_name] = opts[(socket.IPPROTO_TCP, opt)]
        return applied

    @pytest.mark.asyncio
    async def test_keepalive_never_gives_up_before_the_statement_ceiling(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """a connection whose keepalive probes go unanswered is not declared dead while the
        warehouse may still be running its statement.

        the local devx stack runs the hub under Docker Desktop, whose VM network answers no
        TCP keepalive probe (measured: a socket to the cluster, or to any outside host, dies
        with ``ETIMEDOUT`` after exactly idle + count x interval, while the same socket from
        the macOS host lives on). there the keepalive window IS a statement timeout: with the
        30s + 3 x 10s defaults every statement the warehouse is silent on for 60s died with
        ``TimeoutError: [Errno 110]``, under a 300s statement ceiling -- the hub's table-hash
        probe on ``geography-warehouse`` failed that way on every sweep, 61s after the
        warehouse's last message. the probe count rises until the window reaches the
        ceiling; idle and interval stay, so the probe cadence is unchanged.
        """
        cfg = redshift_config.model_copy(update={"query_timeout_seconds": 300})
        applied = await self._applied_keepalive(cfg)
        idle = applied.get("TCP_KEEPIDLE", cfg.tcp_keepalive_idle_seconds)
        assert idle == 30
        assert applied["TCP_KEEPINTVL"] == 10
        assert idle + applied["TCP_KEEPCNT"] * applied["TCP_KEEPINTVL"] >= 300
        # no more probes than reaching the ceiling takes
        assert idle + (applied["TCP_KEEPCNT"] - 1) * applied["TCP_KEEPINTVL"] < 300

    @pytest.mark.asyncio
    async def test_keepalive_window_past_the_probe_count_limit_widens_the_interval(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """a build datasource's hour-long ceiling needs more than Linux's 127 probes at 10s, so the
        count stops at 127 and the interval widens to still reach the ceiling."""
        cfg = redshift_config.model_copy(update={"query_timeout_seconds": 3600})
        applied = await self._applied_keepalive(cfg)
        idle = applied.get("TCP_KEEPIDLE", cfg.tcp_keepalive_idle_seconds)
        assert applied["TCP_KEEPCNT"] == 127
        assert idle + applied["TCP_KEEPCNT"] * applied["TCP_KEEPINTVL"] >= 3600

    @pytest.mark.asyncio
    async def test_keepalive_window_already_past_the_ceiling_is_kept(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """a configured window already longer than the ceiling is applied exactly as configured."""
        cfg = redshift_config.model_copy(
            update={
                "query_timeout_seconds": 60,
                "tcp_keepalive_idle_seconds": 120,
                "tcp_keepalive_interval_seconds": 15,
                "tcp_keepalive_count": 4,
            }
        )
        applied = await self._applied_keepalive(cfg)
        assert applied.get("TCP_KEEPIDLE", 120) == 120
        assert applied["TCP_KEEPINTVL"] == 15
        assert applied["TCP_KEEPCNT"] == 4

    @pytest.mark.asyncio
    async def test_connect_passes_verify_full_sslmode(self, redshift_config: RedshiftConnectionConfig) -> None:
        """verify-full (for a proxy-fronted cluster) reaches connect unchanged."""
        cfg = redshift_config.model_copy(update={"sslmode": "verify-full"})
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(cfg)
            await driver.fetch("SELECT 1")
            assert connect_mock.call_args.kwargs["sslmode"] == "verify-full"

    @pytest.mark.asyncio
    async def test_second_fetch_hits_cache(self, redshift_config: RedshiftConnectionConfig) -> None:
        """second fetch reuses the cached connection (no second connect)."""
        conn = _build_mock_connection(
            fetchall_rows=[],
            description=[],
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
            await driver.fetch("SELECT 2")
            # connect called exactly once across both fetches
            connect_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_set_statement_timeout_applied_on_open(self, redshift_config: RedshiftConnectionConfig) -> None:
        """fresh connection has ``SET statement_timeout`` issued once."""
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
            # the cursor saw at least one execute call with the
            # statement_timeout SQL (plus the fetch's own execute).
            calls = conn.recorded_cursor.execute.call_args_list
            stmt_timeout_calls = [c for c in calls if c.args and _is_set_stmt_timeout(c.args[0])]
            assert len(stmt_timeout_calls) == 1
            # ms value is inlined into the SQL (Redshift rejects
            # parameter binding in SET statements). assert the value
            # is present in the SQL text.
            expected_ms = redshift_config.query_timeout_seconds * 1000
            assert str(expected_ms) in stmt_timeout_calls[0].args[0]


class TestSetSearchPathOnOpen:
    """``allowed_schemas`` config flows into a ``SET search_path`` at open.

    contract: a non-empty ``allowed_schemas`` causes the connection-open
    path to issue exactly one ``SET search_path TO "schema1", "schema2"``
    cursor.execute alongside the existing ``SET statement_timeout``. an
    empty list issues no search_path statement (the backend default
    applies). identifier quoting is the standard Postgres double-quote
    form (internal quotes doubled) so arbitrary schema names cannot
    smuggle SQL.
    """

    @pytest.mark.asyncio
    async def test_search_path_issued_when_allowed_schemas_non_empty(self) -> None:
        """non-empty allowed_schemas issues one SET search_path on open."""
        config = RedshiftConnectionConfig(
            datasource_type=DataSourceType.REDSHIFT,
            host="rs.example.com",
            port=5439,
            database="analytics",
            username="rs_user",
            password_ref=_TEST_PASSWORD_REF,
            allowed_schemas=["reporting_prod", "audit"],
        )
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(config)
            await driver.fetch("SELECT 1")
            calls = conn.recorded_cursor.execute.call_args_list
            search_path_calls = [c for c in calls if c.args and c.args[0].startswith("SET search_path")]
            assert len(search_path_calls) == 1, (
                f"expected exactly one SET search_path on open, got {len(search_path_calls)}: "
                f"{[c.args[0] for c in search_path_calls]}"
            )
            sql = search_path_calls[0].args[0]
            # leftmost-wins schema ordering preserved; each name is
            # identifier-quoted (no naked names that could collide with
            # SQL keywords like 'user' / 'order')
            assert sql == 'SET search_path TO "reporting_prod", "audit"'

    @pytest.mark.asyncio
    async def test_search_path_reapplied_on_cache_hit(self) -> None:
        """a reused (cache-hit) connection re-applies search_path.

        a recycled redshift session can lose the SET issued at open, surfacing as
        intermittent "relation does not exist" on unqualified names. the driver
        re-applies search_path on every acquisition, so two fetches over one cached
        connection issue the SET twice (open + cache-hit), not once.
        """
        config = RedshiftConnectionConfig(
            datasource_type=DataSourceType.REDSHIFT,
            host="rs.example.com",
            port=5439,
            database="analytics",
            username="rs_user",
            password_ref=_TEST_PASSWORD_REF,
            allowed_schemas=["reporting_prod"],
        )
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(config)
            await driver.fetch("SELECT 1")  # miss -> open (SET on open)
            await driver.fetch("SELECT 2")  # hit -> re-apply (SET on cache-hit)
            connect_mock.assert_called_once()  # second fetch reused the connection
            calls = conn.recorded_cursor.execute.call_args_list
            search_path_calls = [c for c in calls if c.args and c.args[0].startswith("SET search_path")]
            assert len(search_path_calls) == 2, (
                f"expected SET search_path on open AND cache-hit, got {len(search_path_calls)}"
            )

    @pytest.mark.asyncio
    async def test_no_search_path_when_allowed_schemas_empty(
        self,
        redshift_config: RedshiftConnectionConfig,
    ) -> None:
        """empty allowed_schemas issues no SET search_path; backend default applies."""
        # the default redshift_config fixture has allowed_schemas=[] -- no
        # explicit assignment needed
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
            calls = conn.recorded_cursor.execute.call_args_list
            search_path_calls = [c for c in calls if c.args and c.args[0].startswith("SET search_path")]
            assert search_path_calls == [], (
                f"expected zero SET search_path statements, got: {[c.args[0] for c in search_path_calls]}"
            )

    @pytest.mark.asyncio
    async def test_search_path_quotes_schema_names_safely(self) -> None:
        """schema names with double-quotes are SQL-injection-safe via doubled-quote escape."""
        config = RedshiftConnectionConfig(
            datasource_type=DataSourceType.REDSHIFT,
            host="rs.example.com",
            port=5439,
            database="analytics",
            username="rs_user",
            password_ref=_TEST_PASSWORD_REF,
            # adversarial schema name carrying an embedded double quote
            allowed_schemas=['my"schema'],
        )
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(config)
            await driver.fetch("SELECT 1")
            calls = conn.recorded_cursor.execute.call_args_list
            search_path_calls = [c for c in calls if c.args and c.args[0].startswith("SET search_path")]
            assert len(search_path_calls) == 1
            # internal double-quote is doubled per SQL-standard quoting
            assert search_path_calls[0].args[0] == 'SET search_path TO "my""schema"'

    @pytest.mark.asyncio
    async def test_search_path_applied_after_statement_timeout(self) -> None:
        """on a fresh connection, SET statement_timeout fires before SET search_path.

        timeout must apply to the whole session including the search_path
        statement itself, so the order matters: timeout first, then any
        other session config.
        """
        config = RedshiftConnectionConfig(
            datasource_type=DataSourceType.REDSHIFT,
            host="rs.example.com",
            port=5439,
            database="analytics",
            username="rs_user",
            password_ref=_TEST_PASSWORD_REF,
            allowed_schemas=["reporting_prod"],
        )
        conn = _build_mock_connection(fetchall_rows=[], description=[])
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(config)
            await driver.fetch("SELECT 1")
            calls = conn.recorded_cursor.execute.call_args_list
            set_calls = [c.args[0] for c in calls if c.args and c.args[0].startswith("SET ")]
            assert len(set_calls) >= 2
            timeout_idx = next(i for i, s in enumerate(set_calls) if _is_set_stmt_timeout(s))
            search_idx = next(i for i, s in enumerate(set_calls) if s.startswith("SET search_path"))
            assert timeout_idx < search_idx, (
                f"expected SET statement_timeout before SET search_path, got order: {set_calls}"
            )


# ---------------------------------------------------------------------------
# Query routing
# ---------------------------------------------------------------------------


class TestQueryRouting:
    """fetch / execute / list_* route through the mocked connection."""

    @pytest.mark.asyncio
    async def test_fetch_translates_placeholders_dollar_to_percent_s(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """``$1, $2`` becomes ``%s, %s`` for DB-API."""
        conn = _build_mock_connection(
            fetchall_rows=[],
            description=[],
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT $1, $2", 1, "x")
            # find the non-statement_timeout execute call
            calls = [
                c for c in conn.recorded_cursor.execute.call_args_list if c.args and not _is_open_setup_stmt(c.args[0])
            ]
            assert len(calls) == 1
            assert calls[0].args[0] == "SELECT %s, %s"
            assert calls[0].args[1] == (1, "x")

    @pytest.mark.asyncio
    async def test_list_tables_uses_tables_sql(self, redshift_config: RedshiftConnectionConfig) -> None:
        """:meth:`list_tables` issues the canonical tables SQL."""
        conn = _build_mock_connection(
            fetchall_rows=[("s1", "t1", True)],
            description=[("table_schema", None), ("table_name", None), ("selectable", None)],
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            rows = await driver.list_tables(["s1"])
            assert rows == [{"table_schema": "s1", "table_name": "t1"}]
            calls = [
                c for c in conn.recorded_cursor.execute.call_args_list if c.args and not _is_open_setup_stmt(c.args[0])
            ]
            # one parameterized IN-clause placeholder per schema, the schema bound, never inlined
            sql = calls[0].args[0]
            assert "FROM SVV_TABLES" in sql
            assert "WHERE table_schema IN (%s)" in sql
            assert "table_type = 'BASE TABLE'" in sql
            assert "s1" not in sql
            assert calls[0].args[1] == ("s1",)

    @pytest.mark.asyncio
    async def test_list_columns_preserves_raw_is_nullable(self, redshift_config: RedshiftConnectionConfig) -> None:
        """``is_nullable`` is the raw warehouse string, NOT a bool."""
        conn = _build_mock_connection(
            fetchall_rows=[
                ("s1", "t1", "c1", "INT4", "NO", 1),
                ("s1", "t1", "c2", "VARCHAR", "YES", 2),
            ],
            description=[
                ("table_schema", None),
                ("table_name", None),
                ("column_name", None),
                ("data_type", None),
                ("is_nullable", None),
                ("ordinal_position", None),
            ],
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            rows = await driver.list_columns(["s1"])
            assert rows[0]["is_nullable"] == "NO"
            assert rows[1]["is_nullable"] == "YES"
            assert isinstance(rows[0]["is_nullable"], str)
            calls = [
                c for c in conn.recorded_cursor.execute.call_args_list if c.args and not _is_open_setup_stmt(c.args[0])
            ]
            columns_calls = [c for c in calls if "FROM SVV_COLUMNS" in c.args[0]]
            assert len(columns_calls) == 1
            sql = columns_calls[0].args[0]
            assert "WHERE table_schema IN (%s)" in sql
            assert columns_calls[0].args[1] == ("s1",)

    async def _catalog_statements(
        self,
        redshift_config: RedshiftConnectionConfig,
        method: str,
        schemas: list[str],
        fetchall_results: list[list[tuple[Any, ...]]] | None = None,
        description: list[tuple[str, Any]] | None = None,
    ) -> tuple[Any, list[tuple[str, tuple[Any, ...]]]]:
        """run one introspection method on a mocked connection: its result and every statement it issued.

        :param fetchall_results: successive ``fetchall`` answers, one per statement, in order
        """
        conn = _build_mock_connection(description=description)
        if fetchall_results is not None:
            conn.recorded_cursor.fetchall = MagicMock(side_effect=fetchall_results)
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            result = await getattr(driver, method)(schemas)
        statements = [
            (c.args[0], c.args[1])
            for c in conn.recorded_cursor.execute.call_args_list
            if c.args and not _is_open_setup_stmt(c.args[0])
        ]
        return result, statements

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["list_tables", "list_columns", "table_hashes"])
    async def test_introspection_catalogs_only_tables_the_user_can_select(
        self, redshift_config: RedshiftConnectionConfig, method: str
    ) -> None:
        """the warehouse users are least-privilege: a table they cannot SELECT never enters the catalog.

        ``allowed_schemas`` names a whole schema while the grants name a few of its tables, so an
        unfiltered catalog sent every later read of the rest into ``42501`` permission denied.
        """
        _result, statements = await self._catalog_statements(redshift_config, method, ["s1", "s2"])
        checked = [(sql, binds) for sql, binds in statements if _SELECTABLE in sql]
        assert len(checked) == 1
        for sql, binds in statements:
            # bound, never inlined
            assert "s1" not in sql
            assert binds == ("s1", "s2")
            assert "IN (%s, %s)" in sql

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["list_tables", "list_columns", "table_hashes"])
    async def test_the_privilege_check_never_shares_a_statement_with_compute_node_work(
        self, redshift_config: RedshiftConnectionConfig, method: str
    ) -> None:
        """``has_table_privilege`` is leader-node-only; a statement mixing it with compute-node work fails.

        joined into the hash query, the check made Redshift refuse the whole statement
        (``0A000 Specified types or functions ... not supported on Redshift tables``) -- the
        ``LISTAGG`` runs on the compute nodes. so the check runs in a statement over
        ``SVV_TABLES`` alone: no ``LISTAGG``, no aggregate, no ``SVV_COLUMNS``, no join.
        """
        _result, statements = await self._catalog_statements(redshift_config, method, ["s1"])
        for sql, _binds in statements:
            if "has_table_privilege(" in sql:
                upper = sql.upper()
                assert "LISTAGG" not in upper
                assert "SVV_COLUMNS" not in upper
                assert "GROUP BY" not in upper
                assert " JOIN " not in f" {upper} "
                assert upper.count("FROM ") == 1 and "FROM SVV_TABLES" in upper
            if "LISTAGG" in sql.upper():
                assert "has_table_privilege" not in sql

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["list_tables", "list_columns", "table_hashes"])
    async def test_the_privilege_test_only_reaches_relations_redshift_can_check(
        self, redshift_config: RedshiftConnectionConfig, method: str
    ) -> None:
        """``has_table_privilege`` raises on a relation outside ``pg_class`` (a Spectrum external table).

        one such row would fail the catalog query for every table in scope, so the call sits
        behind a ``CASE`` on the relation's type -- SQL evaluates a ``CASE`` branch only when it
        is taken, where an ``AND`` gives no order.
        """
        _result, statements = await self._catalog_statements(redshift_config, method, ["s1"])
        (sql,) = [sql for sql, _binds in statements if "has_table_privilege(" in sql]
        assert "CASE WHEN table_type" in sql
        assert sql.index("CASE WHEN table_type") < sql.index("has_table_privilege(")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["list_tables", "list_columns", "table_hashes"])
    async def test_the_privilege_test_only_reaches_tables_in_a_schema_the_user_can_use(
        self, redshift_config: RedshiftConnectionConfig, method: str
    ) -> None:
        """``has_table_privilege`` raises ``42501`` on a table in a schema the user has no USAGE on.

        ``SVV_TABLES`` lists such tables anyway, and one row failed the catalog read for every schema
        in scope. the table check therefore sits inside a ``CASE`` on the schema's USAGE, which answers
        false instead of raising.

        Flips if: the table check is reached for a schema without USAGE, or the guard moves into an
        ``AND``, whose operands Redshift may evaluate in any order.
        """
        _result, statements = await self._catalog_statements(redshift_config, method, ["s1"])
        (sql,) = [sql for sql, _binds in statements if "has_table_privilege(" in sql]
        guard = "CASE WHEN has_schema_privilege(current_user, table_schema, 'USAGE') THEN "
        assert guard in sql
        assert sql.index(guard) < sql.index("has_table_privilege(")
        assert sql.index("has_table_privilege(") < sql.index("ELSE FALSE END")

    @pytest.mark.asyncio
    async def test_list_columns_drops_the_columns_of_a_table_the_user_cannot_select(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        selectable = [("s1", "granted", True), ("s1", "ungranted", False)]
        columns = [("s1", "granted", "id", "INT4", "NO", 1), ("s1", "ungranted", "token", "VARCHAR", "YES", 1)]
        description = [
            ("table_schema", None),
            ("table_name", None),
            ("column_name", None),
            ("data_type", None),
            ("is_nullable", None),
            ("ordinal_position", None),
        ]
        rows, _statements = await self._catalog_statements(
            redshift_config, "list_columns", ["s1"], [selectable, columns], description
        )
        assert [(r["table_name"], r["column_name"]) for r in rows] == [("granted", "id")]

    @pytest.mark.asyncio
    async def test_table_hashes_drops_a_table_the_user_cannot_select(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        selectable = [("s1", "granted", True), ("s1", "ungranted", False)]
        hashes = [("s1", "granted", "h1"), ("s1", "ungranted", "h2")]
        description = [("table_schema", None), ("table_name", None), ("column_hash", None)]
        result, _statements = await self._catalog_statements(
            redshift_config, "table_hashes", ["s1"], [selectable, hashes], description
        )
        assert result == {("s1", "granted"): "h1"}

    @pytest.mark.asyncio
    async def test_list_tables_keeps_only_the_selectable_and_says_what_it_left_out(
        self, redshift_config: RedshiftConnectionConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        rows = [("s1", "granted", True)] + [("s1", f"ungranted_{i}", False) for i in range(6)]
        description = [("table_schema", None), ("table_name", None), ("selectable", None)]
        with caplog.at_level("INFO", logger=_BASE_LOGGER):
            tables, _statements = await self._catalog_statements(
                redshift_config, "list_tables", ["s1"], [rows], description
            )
        assert tables == [{"table_schema": "s1", "table_name": "granted"}]
        (message,) = _left_out(caplog)
        assert "6 relation" in message
        assert "list_tables" in message
        assert message.count("s1.ungranted_") == 5

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["list_columns", "table_hashes"])
    async def test_the_column_queries_say_what_they_left_out(
        self, redshift_config: RedshiftConnectionConfig, caplog: pytest.LogCaptureFixture, method: str
    ) -> None:
        selectable = [("s1", "granted", True), ("s1", "ungranted", False)]
        with caplog.at_level("INFO", logger=_BASE_LOGGER):
            await self._catalog_statements(redshift_config, method, ["s1"], [selectable, []])
        (message,) = _left_out(caplog)
        assert "1 relation" in message
        assert "s1.ungranted" in message
        assert method in message

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["list_tables", "list_columns", "table_hashes"])
    async def test_a_relation_dropped_mid_read_is_retried_not_fatal(
        self, redshift_config: RedshiftConnectionConfig, method: str
    ) -> None:
        """``has_table_privilege`` resolves a name against the CURRENT catalog, not the statement's.

        a table a dbt promote drops or renames while ``SVV_TABLES`` is read raises ``42P01``
        and fails the statement for every table in scope. SVV_TABLES exposes no OID to ask by
        instead, so the privilege statement is run again -- in a fresh transaction, where the
        dropped relation is no longer listed -- a bounded number of times.
        """
        conn = _build_mock_connection(description=[("table_schema", None), ("table_name", None), ("selectable", None)])
        raised = {"n": 0}
        last = {"sql": ""}
        # the privilege statement answers a granted table; the column statement, no rows
        conn.recorded_cursor.fetchall = MagicMock(
            side_effect=lambda: [] if "SVV_COLUMNS" in last["sql"] else [("s1", "granted", True)]
        )

        def execute(sql: str, *args: Any) -> None:
            last["sql"] = sql
            if "has_table_privilege(" in sql and raised["n"] == 0:
                raised["n"] += 1
                raise ProgrammingError(_UNDEFINED_RELATION)

        conn.recorded_cursor.execute.side_effect = execute
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            result = await getattr(driver, method)(["s1"])
        assert raised["n"] == 1
        assert result is not None
        if method == "list_tables":
            assert result == [{"table_schema": "s1", "table_name": "granted"}]
        conn.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_the_retry_is_bounded(self, redshift_config: RedshiftConnectionConfig) -> None:
        conn = _build_mock_connection()
        attempts = {"n": 0}

        def execute(sql: str, *args: Any) -> None:
            if "has_table_privilege(" in sql:
                attempts["n"] += 1
                raise ProgrammingError(_UNDEFINED_RELATION)

        conn.recorded_cursor.execute.side_effect = execute
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            with pytest.raises(ProgrammingError):
                await driver.table_hashes(["s1"])
        assert attempts["n"] == redshift_driver_module.NAME_RACE_ATTEMPTS

    @pytest.mark.asyncio
    async def test_any_other_error_is_not_retried(self, redshift_config: RedshiftConnectionConfig) -> None:
        conn = _build_mock_connection()
        attempts = {"n": 0}

        def execute(sql: str, *args: Any) -> None:
            if "has_table_privilege(" in sql:
                attempts["n"] += 1
                raise ProgrammingError({"S": "ERROR", "C": "42501", "M": "permission denied"})

        conn.recorded_cursor.execute.side_effect = execute
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            with pytest.raises(ProgrammingError):
                await driver.list_tables(["s1"])
        assert attempts["n"] == 1

    @pytest.mark.asyncio
    async def test_a_fingerprint_renders_the_relations_boolean_columns_without_a_cast(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """Redshift refuses ``CAST(boolean AS VARCHAR)``, so the driver asks which columns are booleans first."""
        conn = _build_mock_connection(fetchall_rows=[("incumbent",)], fetchone_row=(7, 99))
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            first = await driver.relation_fingerprint("s1.results", ["race", "incumbent"], {"state": "VA"})
            await driver.relation_fingerprint("s1.results", ["race", "incumbent"], {"state": "TX"})
            assert (first["row_count"], first["digest"]) == (7, "99")
            calls = [
                c for c in conn.recorded_cursor.execute.call_args_list if c.args and not _is_open_setup_stmt(c.args[0])
            ]
            lookups = [c for c in calls if "FROM SVV_COLUMNS" in c.args[0]]
            prints = [c for c in calls if "AS digest" in c.args[0]]
            # the column types are read once per relation, bound rather than inlined
            assert len(lookups) == 1
            assert "data_type = 'boolean'" in lookups[0].args[0]
            assert lookups[0].args[1] == ("s1", "results")
            assert len(prints) == 2
            assert "CAST(incumbent AS VARCHAR)" not in prints[0].args[0]
            assert "WHEN incumbent THEN 'true' ELSE 'false' END" in prints[0].args[0]
            assert "CAST(race AS VARCHAR)" in prints[0].args[0]

    @pytest.mark.asyncio
    async def test_a_mixed_case_relation_finds_its_columns_as_redshift_stores_them(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """an unquoted name is folded to lower case, and SVV_COLUMNS holds it so (checked on the warehouse)."""
        conn = _build_mock_connection(fetchall_rows=[], fetchone_row=(1, 1))
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.relation_fingerprint("Reporting_Prod.Report_Results", ["race"])
            await driver.relation_fingerprint("Report_Results", ["race"])
        lookups = [c for c in conn.recorded_cursor.execute.call_args_list if c.args and "FROM SVV_COLUMNS" in c.args[0]]
        assert lookups[0].args[1] == ("reporting_prod", "report_results")
        assert "current_schemas(false)" in lookups[1].args[0]
        assert lookups[1].args[1] == ("report_results",)

    @pytest.mark.asyncio
    async def test_boolean_columns_are_read_again_after_a_fingerprint_fails(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """an answer that let a fingerprint fail is not kept: a column turned boolean is learned on the next call."""
        conn = _build_mock_connection(fetchall_rows=[], fetchone_row=(3, 9))
        statements: list[str] = []
        failing = {"on": False}

        def execute(sql: str, *args: Any) -> None:
            statements.append(sql)
            if failing["on"] and "AS digest" in sql:
                raise ProgrammingError("cannot cast type boolean to character varying")

        conn.recorded_cursor.execute.side_effect = execute
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.relation_fingerprint("s1.results", ["race", "incumbent"])
            failing["on"] = True
            with pytest.raises(ProgrammingError):
                await driver.relation_fingerprint("s1.results", ["race", "incumbent"])
            failing["on"] = False
            await driver.relation_fingerprint("s1.results", ["race", "incumbent"])
        lookups = [sql for sql in statements if "FROM SVV_COLUMNS" in sql]
        assert len(lookups) == 2, "the boolean columns were not read again after the fingerprint failed"

    @pytest.mark.asyncio
    async def test_boolean_columns_are_not_kept_from_a_fingerprint_that_failed(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        conn = _build_mock_connection(fetchall_rows=[], fetchone_row=(3, 9))
        statements: list[str] = []
        calls = {"n": 0}

        def execute(sql: str, *args: Any) -> None:
            statements.append(sql)
            if "AS digest" in sql:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise ProgrammingError("relation is being rebuilt")

        conn.recorded_cursor.execute.side_effect = execute
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            with pytest.raises(ProgrammingError):
                await driver.relation_fingerprint("s1.results", ["race"])
            await driver.relation_fingerprint("s1.results", ["race"])
        assert len([sql for sql in statements if "FROM SVV_COLUMNS" in sql]) == 2

    @pytest.mark.asyncio
    async def test_fetch_at_most_keeps_no_more_rows_than_asked(self, redshift_config: RedshiftConnectionConfig) -> None:
        """the rows taken off the cursor stop at the bound; nothing past it is turned into a reply row."""
        conn = _build_mock_connection(description=[("n", None)])
        conn.recorded_cursor.fetchmany = MagicMock(return_value=[(0,), (1,), (2,)])
        conn.recorded_cursor.fetchall = MagicMock(side_effect=AssertionError("read every row"))
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            rows = await driver.fetch_at_most("SELECT n FROM big", max_rows=3, timeout_seconds=30)
        assert rows == [{"n": 0}, {"n": 1}, {"n": 2}]
        conn.recorded_cursor.fetchmany.assert_called_once_with(3)

    @pytest.mark.asyncio
    async def test_table_hashes_returns_dict_keyed_by_schema_table(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """:meth:`table_hashes` keys on ``(schema, table)``."""
        conn = _build_mock_connection(
            fetchall_rows=[("s1", "t1", "abc123")],
            description=[
                ("table_schema", None),
                ("table_name", None),
                ("column_hash", None),
            ],
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            hashes = await driver.table_hashes(["s1"])
            assert hashes == {("s1", "t1"): "abc123"}
            calls = [
                c for c in conn.recorded_cursor.execute.call_args_list if c.args and not _is_open_setup_stmt(c.args[0])
            ]
            hash_calls = [c for c in calls if "FROM SVV_COLUMNS" in c.args[0]]
            assert len(hash_calls) == 1
            sql = hash_calls[0].args[0]
            # the per-column pre-hash is load-bearing (Redshift's LISTAGG ceiling)
            assert "MD5(LISTAGG(MD5(" in sql
            assert "WHERE table_schema IN (%s)" in sql
            assert hash_calls[0].args[1] == ("s1",)

    @pytest.mark.asyncio
    async def test_execute_commits(self, redshift_config: RedshiftConnectionConfig) -> None:
        """:meth:`execute` issues ``conn.commit()`` so DDL/DML lands."""
        conn = _build_mock_connection()
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.execute("INSERT INTO t VALUES ($1)", 1)
            conn.commit.assert_called()

    @pytest.mark.asyncio
    async def test_execute_answers_the_cursors_rowcount(self, redshift_config: RedshiftConnectionConfig) -> None:
        """Flips if a statement's reported rowcount is not what :meth:`execute` answers."""
        conn = _build_mock_connection()
        conn.recorded_cursor.rowcount = 42
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            assert await driver.execute("INSERT INTO t SELECT * FROM u") == 42

    @pytest.mark.asyncio
    async def test_a_ctas_with_no_rowcount_reads_stl_insert_for_the_sessions_last_query(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """Flips if a CREATE TABLE AS whose driver reports no rowcount (-1) is answered without Redshift's own
        record of it, or that record is read other than as the session's last query, before the commit."""
        conn = _build_mock_connection()
        cursor = conn.recorded_cursor
        cursor.rowcount = -1
        cursor.fetchone.return_value = (1234,)
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            rows = await driver.execute("CREATE TABLE s.t AS SELECT * FROM s.u")
        assert rows == 1234
        statements = [c.args[0] for c in cursor.execute.call_args_list if not _is_open_setup_stmt(c.args[0])]
        assert statements[-1] == "SELECT sum(rows) FROM stl_insert WHERE query = pg_last_query_id()"

    @pytest.mark.asyncio
    async def test_a_ddl_statement_answers_none_and_reads_no_log(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """Flips if a statement that writes no rows is answered a count, or makes a second round trip."""
        conn = _build_mock_connection()
        cursor = conn.recorded_cursor
        cursor.rowcount = -1
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            assert await driver.execute("GRANT SELECT ON t TO g") is None
        assert not any("stl_insert" in c.args[0] for c in cursor.execute.call_args_list)


class _ScriptedFingerprintCursor:
    """the answers a fingerprint's cursor gives, by statement: the boolean columns, then the digest rows.

    Wired onto the mocked connection's cursor (the lowest seam the driver reaches), so the driver's
    own statement building, binding and decoding run unchanged.
    """

    def __init__(
        self,
        conn: MagicMock,
        *,
        booleans: list[tuple[Any, ...]],
        groups: list[tuple[Any, ...]],
        whole: tuple[Any, ...] = (0, 0),
    ) -> None:
        self.statements: list[tuple[str, Any]] = []
        self.fail_digest = False
        self._booleans = booleans
        self._groups = groups
        self._whole = whole
        self._last = ""
        cursor = conn.recorded_cursor
        cursor.execute.side_effect = self._execute
        cursor.fetchall = MagicMock(side_effect=self._fetchall)
        cursor.fetchone = MagicMock(side_effect=lambda: self._whole)

    def _execute(self, sql: str, *args: Any) -> None:
        if _is_open_setup_stmt(sql):
            return
        self.statements.append((sql, args[0] if args else None))
        self._last = sql
        if self.fail_digest and "AS digest" in sql:
            raise ProgrammingError("cannot cast type boolean to character varying")

    def _fetchall(self) -> list[tuple[Any, ...]]:
        return self._booleans if "FROM SVV_COLUMNS" in self._last else self._groups

    def digests(self) -> list[tuple[str, Any]]:
        return [(sql, params) for sql, params in self.statements if "AS digest" in sql]

    def lookups(self) -> list[str]:
        return [sql for sql, _ in self.statements if "FROM SVV_COLUMNS" in sql]


class TestGroupedFingerprint:
    """``relation_fingerprint_groups`` over the connector's cursor: the statement, the binding, the decoding."""

    @pytest.mark.asyncio
    async def test_one_statement_groups_by_the_column_filters_bound_and_booleans_rendered(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        conn = _build_mock_connection()
        script = _ScriptedFingerprintCursor(
            conn, booleans=[("incumbent",)], groups=[("VA", 3, 11), (None, 1, 7), (2024, 2, 5)]
        )
        with patch("threetears.datasources.drivers.redshift_driver.redshift_connector.connect", return_value=conn):
            driver = RedshiftDriver(redshift_config)
            groups = await driver.relation_fingerprint_groups(
                "s1.results", ["race", "incumbent"], "state", where={"race": "r1"}, where_in={"state": ["VA", "TX"]}
            )
        assert {value: (f["row_count"], f["digest"]) for value, f in groups.items()} == {
            "VA": (3, "11"),
            None: (1, "7"),
            "2024": (2, "5"),
        }, "a group's value is its text, NULL is None, and each count and digest is decoded"
        [(sql, params)] = script.digests()
        assert sql.startswith("SELECT g, COUNT(*) AS row_count, ")
        assert "SELECT state AS g, " in sql
        assert sql.endswith(" GROUP BY g")
        assert "WHERE race = %s AND state IN (%s, %s)" in sql
        assert list(params) == ["r1", "VA", "TX"]
        assert "WHEN incumbent THEN 'true' ELSE 'false' END" in sql
        assert "CAST(incumbent AS VARCHAR)" not in sql
        assert "CAST(STRTOL(SUBSTRING(MD5(k), 1, 8), 16) AS DECIMAL(38,0))" in sql

    @pytest.mark.asyncio
    async def test_each_group_is_digested_exactly_as_the_single_fingerprint_digests_its_rows(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """the grouped statement is the single one with the group column added, nothing else changed."""
        conn = _build_mock_connection()
        script = _ScriptedFingerprintCursor(conn, booleans=[("incumbent",)], groups=[], whole=(0, 0))
        with patch("threetears.datasources.drivers.redshift_driver.redshift_connector.connect", return_value=conn):
            driver = RedshiftDriver(redshift_config)
            await driver.relation_fingerprint("s1.results", ["race", "incumbent"], {"race": "r1"})
            await driver.relation_fingerprint_groups("s1.results", ["race", "incumbent"], "state", where={"race": "r1"})
        (single, single_params), (grouped, grouped_params) = script.digests()
        ungrouped = (
            grouped.replace("SELECT g, ", "SELECT ", 1).replace("state AS g, ", "", 1).removesuffix(" GROUP BY g")
        )
        assert ungrouped == single
        assert list(grouped_params) == list(single_params)

    @pytest.mark.asyncio
    async def test_an_empty_relation_has_no_groups(self, redshift_config: RedshiftConnectionConfig) -> None:
        conn = _build_mock_connection()
        _ScriptedFingerprintCursor(conn, booleans=[], groups=[])
        with patch("threetears.datasources.drivers.redshift_driver.redshift_connector.connect", return_value=conn):
            driver = RedshiftDriver(redshift_config)
            assert await driver.relation_fingerprint_groups("s1.results", ["race"], "state") == {}

    @pytest.mark.asyncio
    async def test_the_boolean_answer_is_dropped_after_a_grouped_fingerprint_fails_and_kept_after_one_succeeds(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        conn = _build_mock_connection()
        script = _ScriptedFingerprintCursor(conn, booleans=[], groups=[("VA", 1, 1)])
        with patch("threetears.datasources.drivers.redshift_driver.redshift_connector.connect", return_value=conn):
            driver = RedshiftDriver(redshift_config)
            await driver.relation_fingerprint_groups("s1.results", ["race", "incumbent"], "state")
            await driver.relation_fingerprint_groups("s1.results", ["race", "incumbent"], "state")
            assert len(script.lookups()) == 1, "an answer that carried a fingerprint through was not kept"
            script.fail_digest = True
            with pytest.raises(ProgrammingError):
                await driver.relation_fingerprint_groups("s1.results", ["race", "incumbent"], "state")
            script.fail_digest = False
            await driver.relation_fingerprint_groups("s1.results", ["race", "incumbent"], "state")
        assert len(script.lookups()) == 2, "the boolean columns were not read again after the fingerprint failed"

    @pytest.mark.asyncio
    async def test_a_closed_driver_refuses(self, redshift_config: RedshiftConnectionConfig) -> None:
        driver = RedshiftDriver(redshift_config)
        await driver.close()
        with pytest.raises(RuntimeError, match="closed"):
            await driver.relation_fingerprint_groups("s1.results", ["race"], "state")


# ---------------------------------------------------------------------------
# test_connection sanitization
# ---------------------------------------------------------------------------


class TestTestConnection:
    """:meth:`test_connection` issues PING + sanitizes failures."""

    @pytest.mark.asyncio
    async def test_test_connection_happy_path(self, redshift_config: RedshiftConnectionConfig) -> None:
        """successful round-trip returns None silently."""
        conn = _build_mock_connection(
            fetchone_row=(1,),
            description=[("?column?", None)],
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.test_connection()
            # the PING SQL was issued
            calls = [
                c for c in conn.recorded_cursor.execute.call_args_list if c.args and not _is_open_setup_stmt(c.args[0])
            ]
            assert any(c.args[0] == "SELECT 1" for c in calls)

    @pytest.mark.asyncio
    async def test_test_connection_sanitizes_connect_failure(self, redshift_config: RedshiftConnectionConfig) -> None:
        """``redshift_connector.connect`` failure wraps in :class:`DriverConnectError`."""
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            side_effect=RuntimeError("kapow"),
        ):
            driver = RedshiftDriver(redshift_config)
            with pytest.raises(DriverConnectError) as exc_info:
                await driver.test_connection()
            # ``from None`` clears __cause__
            assert exc_info.value.__cause__ is None
            assert "rs.example.com" in str(exc_info.value)
            # the original error MESSAGE stays sanitized (may carry sensitive detail)...
            assert "kapow" not in str(exc_info.value)
            # ...but the exception TYPE is surfaced (a class name, never sensitive) so a
            # config / library error is diagnosable, not masked as a bare "connection failed".
            assert "RuntimeError" in str(exc_info.value)


class TestALoginIsNeverSpentBlind:
    """the driver never sends a login the warehouse will count against the account for nothing.

    Redshift locks a user after five consecutive failed logins and never unlocks it by
    itself. A connect with no password is one of those failures, and so is every retry of
    a refused login -- so a missing credential is refused before any network attempt, and
    a refusal carries the server's reason and its own type so a caller can stop at once.
    """

    @pytest.mark.asyncio
    async def test_no_password_reference_is_refused_before_connect(self) -> None:
        config = RedshiftConnectionConfig(
            datasource_type=DataSourceType.REDSHIFT,
            host="rs.example.com",
            database="analytics",
            username="rs_user",
            password_ref=None,
        )
        with patch("threetears.datasources.drivers.redshift_driver.redshift_connector.connect") as connect_mock:
            driver = RedshiftDriver(config, datasource_name="central-reporting")
            try:
                with pytest.raises(DriverMissingCredentialError) as exc_info:
                    await driver.fetch("SELECT 1")
            finally:
                await driver.close()

        connect_mock.assert_not_called()
        assert "central-reporting" in str(exc_info.value)
        assert "rs.example.com" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_a_reference_that_resolves_to_nothing_is_refused_before_connect(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("ABSENT_REDSHIFT_PW", raising=False)
        config = RedshiftConnectionConfig(
            datasource_type=DataSourceType.REDSHIFT,
            host="rs.example.com",
            database="analytics",
            username="rs_user",
            password_ref="env://ABSENT_REDSHIFT_PW",
        )
        with patch("threetears.datasources.drivers.redshift_driver.redshift_connector.connect") as connect_mock:
            driver = RedshiftDriver(config, datasource_name="influencers-build")
            try:
                with pytest.raises(DriverMissingCredentialError) as exc_info:
                    await driver.test_connection()
            finally:
                await driver.close()

        connect_mock.assert_not_called()
        assert "influencers-build" in str(exc_info.value)
        assert exc_info.value.__cause__ is None

    @pytest.mark.asyncio
    async def test_a_refused_login_is_an_auth_error_carrying_the_servers_reason(
        self,
        redshift_config: RedshiftConnectionConfig,
    ) -> None:
        """the shape ``redshift_connector`` raises for a server ErrorResponse with SQLSTATE 28000."""
        refused = InterfaceError({"S": "FATAL", "C": "28000", "M": 'password authentication failed for user "rs_user"'})
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            side_effect=refused,
        ):
            driver = RedshiftDriver(redshift_config)
            try:
                with pytest.raises(DriverAuthError) as exc_info:
                    await driver.test_connection()
            finally:
                await driver.close()

        assert exc_info.value.__cause__ is None
        assert exc_info.value.sqlstate == "28000"
        assert 'password authentication failed for user "rs_user"' in str(exc_info.value)
        assert _TEST_PASSWORD not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_a_refused_login_reaches_a_query_caller_with_its_type(
        self,
        redshift_config: RedshiftConnectionConfig,
    ) -> None:
        """a query that opens the connection sees the same auth type the probe does."""
        refused = InterfaceError({"S": "FATAL", "C": "28000", "M": "user rs_user is locked"})
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            side_effect=refused,
        ):
            driver = RedshiftDriver(redshift_config)
            try:
                with pytest.raises(DriverAuthError) as exc_info:
                    await driver.fetch("SELECT 1")
            finally:
                await driver.close()

        assert "user rs_user is locked" in str(exc_info.value)


# ---------------------------------------------------------------------------
# fetch_iter streaming
# ---------------------------------------------------------------------------


class TestFetchIter:
    """:meth:`fetch_iter` streams via DB-API ``fetchmany``."""

    @pytest.mark.asyncio
    async def test_fetch_iter_yields_chunks_correctly(self, redshift_config: RedshiftConnectionConfig) -> None:
        """multiple fetchmany chunks are concatenated correctly."""
        conn = _build_mock_connection(
            description=[("a", None)],
            fetchmany_chunks=[
                [(1,), (2,)],
                [(3,)],
                [],  # end of stream
            ],
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            rows: list[dict[str, Any]] = []
            async for row in driver.fetch_iter("SELECT a FROM t"):
                rows.append(row)
            assert rows == [{"a": 1}, {"a": 2}, {"a": 3}]

    @pytest.mark.asyncio
    async def test_fetch_iter_sets_arraysize(self, redshift_config: RedshiftConnectionConfig) -> None:
        """cursor.arraysize is set before iteration (server-side fetchmany)."""
        conn = _build_mock_connection(
            description=[("a", None)],
            fetchmany_chunks=[[]],
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            async for _row in driver.fetch_iter("SELECT a FROM t"):
                pass  # pragma: no cover
            # arraysize attribute was set on the cursor (>=1000 per
            # module constant; we don't import to avoid coupling, just
            # check it's a positive int)
            assert isinstance(conn.recorded_cursor.arraysize, int)
            assert conn.recorded_cursor.arraysize > 0


# ---------------------------------------------------------------------------
# Cancellation contract (DS-11-08)
# ---------------------------------------------------------------------------


class TestCancellation:
    """cancellation routes through wait_for + conn.close + observability."""

    @pytest.mark.asyncio
    async def test_cancellation_closes_connection_and_evicts(self, redshift_config: RedshiftConnectionConfig) -> None:
        """cancellation closes the connection + evicts from cache."""
        conn = _build_mock_connection()

        # make the cursor.execute block forever to simulate a slow query
        execute_blocked = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _blocking_execute(*args: Any, **kwargs: Any) -> None:
            if args and _is_open_setup_stmt(args[0]):
                return
            # signal that the slow path is engaged, then block.
            # set from the worker thread: only call_soon_threadsafe wakes the loop waiting on it
            loop.call_soon_threadsafe(execute_blocked.set)
            # in the real thread this blocks indefinitely; mock by
            # spinning until the connection is closed (cancel cb).
            import time

            for _ in range(100):
                if conn.close.called:
                    return
                time.sleep(0.05)
            # safety bail
            return

        conn.recorded_cursor.execute.side_effect = _blocking_execute

        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            task = asyncio.create_task(driver.fetch("SELECT pg_sleep(60)"))
            # let the task progress to the blocking execute
            await asyncio.wait_for(execute_blocked.wait(), timeout=2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # the connection was closed via the cancel path
            conn.close.assert_called()
            # the poisoned connection is not handed to the next caller
            await _assert_next_query_logs_in_afresh(driver, conn)
            await driver.close()

    @pytest.mark.asyncio
    async def test_cancellation_callback_failure_observable(
        self,
        redshift_config: RedshiftConnectionConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """if conn.close hangs past the timeout, WARNING is logged + cancellation.failed.

        we make conn.close hang, simulating a hung terminate; the wait_for guard should
        fire and log a WARNING. the driver is built with a short cancel bound so the close
        outlasts it quickly. a close off the event loop's thread hangs until that WARNING is
        logged, so it outlasts the guard by construction; the bridge's own cancel callback
        closes on the loop's thread, where a hang would stall the loop itself, and returns.
        """
        cancel_timeout = 0.2
        conn = _build_mock_connection()

        # make execute block so cancel actually has something to cancel
        execute_blocked = asyncio.Event()
        loop = asyncio.get_running_loop()
        loop_thread = threading.current_thread()

        def _blocking_execute(*args: Any, **kwargs: Any) -> None:
            if args and _is_open_setup_stmt(args[0]):
                return
            # set from the worker thread: only call_soon_threadsafe wakes the loop waiting on it
            loop.call_soon_threadsafe(execute_blocked.set)
            import time

            for _ in range(200):
                if close_started.is_set():
                    return
                time.sleep(0.05)

        close_started = asyncio.Event()
        close_released = threading.Event()

        def _hanging_close() -> None:
            # signal that close started, then hang
            loop.call_soon_threadsafe(close_started.set)
            if threading.current_thread() is not loop_thread:
                close_released.wait(timeout=30)

        conn.recorded_cursor.execute.side_effect = _blocking_execute
        conn.close.side_effect = _hanging_close
        release_on_warning = _SetOnWarning(close_released, containing="cancel")
        logging.getLogger().addHandler(release_on_warning)

        try:
            with patch(
                "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
                return_value=conn,
            ):
                driver = RedshiftDriver(redshift_config, cancel_timeout_seconds=cancel_timeout)
                task = asyncio.create_task(driver.fetch("SELECT slow"))
                await asyncio.wait_for(execute_blocked.wait(), timeout=2.0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                # the WARNING log carries the "cancel ... failed" marker.
                warnings = [r for r in caplog.records if r.levelname == "WARNING"]
                assert any("cancel" in r.getMessage().lower() for r in warnings)
                await driver.close()
        finally:
            logging.getLogger().removeHandler(release_on_warning)
            close_released.set()


# ---------------------------------------------------------------------------
# Server-side backend termination on cancel
# ---------------------------------------------------------------------------


class TestBackendPidCancel:
    """cancellation terminates the SERVER-SIDE backend via a fresh connection.

    closing the CLIENT socket (``conn.close``) does NOT kill a running
    Redshift query -- an abandoned query kept running for 7.4 hours in
    production, leaking a connection-pool slot. the driver captures each
    connection's backend pid at open (``SELECT pg_backend_pid()``) and,
    on cancel, opens a FRESH short-lived connection to issue
    ``SELECT pg_terminate_backend(<pid>)`` (our DB user is not a
    superuser so ``CANCEL`` does not work; ``pg_terminate_backend``
    does). these tests pin the pid-capture + fresh-connection-terminate
    contract.
    """

    @pytest.mark.asyncio
    async def test_backend_pid_captured_on_open(self, redshift_config: RedshiftConnectionConfig) -> None:
        """``pg_backend_pid()`` is read at open and stored keyed on the connection."""
        conn = _build_mock_connection(
            fetchall_rows=[],
            description=[],
            fetchone_row=(4242,),
        )
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            await driver.fetch("SELECT 1")
            await driver.close()
        # the pid is read once, at open, on the connection itself; the cancel path terminating
        # exactly this pid is pinned by the test below.
        pid_reads = [
            c for c in conn.recorded_cursor.execute.call_args_list if c.args and c.args[0] == "SELECT pg_backend_pid()"
        ]
        assert len(pid_reads) == 1

    @pytest.mark.asyncio
    async def test_cancellation_terminates_backend_via_fresh_connection(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """on cancel a FRESH connection issues ``pg_terminate_backend(<pid>)``."""
        # main_conn runs the (blocking) query; its pg_backend_pid() read
        # returns 4242. terminate_conn is the distinct fresh connection
        # opened by the cancel path to issue pg_terminate_backend.
        terminate_conn = _build_mock_connection()
        main_conn = _build_mock_connection(fetchone_row=(4242,))

        execute_blocked = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _blocking_execute(*args: Any, **kwargs: Any) -> None:
            # SET statement_timeout / SET search_path / pg_backend_pid
            # must return immediately; only the real query blocks.
            if args and _is_set_stmt_timeout(args[0]):
                return
            if args and "pg_backend_pid" in args[0]:
                return
            # set from the worker thread: only call_soon_threadsafe wakes the loop waiting on it
            loop.call_soon_threadsafe(execute_blocked.set)
            import time

            for _ in range(100):
                if main_conn.close.called:
                    return
                time.sleep(0.05)
            return

        main_conn.recorded_cursor.execute.side_effect = _blocking_execute

        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            side_effect=[main_conn, terminate_conn],
        ) as connect_mock:
            driver = RedshiftDriver(redshift_config)
            task = asyncio.create_task(driver.fetch("SELECT pg_sleep(60)"))
            await asyncio.wait_for(execute_blocked.wait(), timeout=2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # a second connection was opened (the fresh terminate conn)
            assert connect_mock.call_count >= 2
            # the fresh connection executed pg_terminate_backend(4242)
            terminate_calls = [
                c.args[0]
                for c in terminate_conn.recorded_cursor.execute.call_args_list
                if c.args and "pg_terminate_backend" in c.args[0]
            ]
            assert len(terminate_calls) == 1
            assert "4242" in terminate_calls[0]
            # the client socket is still closed + evicted (unchanged path)
            main_conn.close.assert_called()
        await _assert_next_query_logs_in_afresh(driver, main_conn)
        await driver.close()

    @pytest.mark.asyncio
    async def test_backend_terminate_failure_is_nonfatal(
        self,
        redshift_config: RedshiftConnectionConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """fresh-connection terminate failure does not escape; WARNING logged."""
        main_conn = _build_mock_connection(fetchone_row=(4242,))

        execute_blocked = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _blocking_execute(*args: Any, **kwargs: Any) -> None:
            if args and _is_set_stmt_timeout(args[0]):
                return
            if args and "pg_backend_pid" in args[0]:
                return
            # set from the worker thread: only call_soon_threadsafe wakes the loop waiting on it
            loop.call_soon_threadsafe(execute_blocked.set)
            import time

            for _ in range(100):
                if main_conn.close.called:
                    return
                time.sleep(0.05)
            return

        main_conn.recorded_cursor.execute.side_effect = _blocking_execute

        # first connect returns the main conn; the cancel path's fresh
        # connect raises -- the terminate must degrade non-fatally.
        def _connect_side_effect(*args: Any, **kwargs: Any) -> Any:
            if not _connect_state["opened_main"]:
                _connect_state["opened_main"] = True
                return main_conn
            raise RuntimeError("fresh connect for terminate failed")

        _connect_state = {"opened_main": False}

        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            side_effect=_connect_side_effect,
        ):
            driver = RedshiftDriver(redshift_config)
            task = asyncio.create_task(driver.fetch("SELECT pg_sleep(60)"))
            await asyncio.wait_for(execute_blocked.wait(), timeout=2.0)
            task.cancel()
            # the task still cancels cleanly -- no exception escapes the
            # best-effort terminate.
            with pytest.raises(asyncio.CancelledError):
                await task
            warnings = [r for r in caplog.records if r.levelname == "WARNING"]
            assert any("terminate" in r.getMessage().lower() for r in warnings)
            # the client socket close + evict still ran.
            main_conn.close.assert_called()
        await _assert_next_query_logs_in_afresh(driver, main_conn)
        await driver.close()

    @pytest.mark.asyncio
    async def test_backend_pid_read_failure_nonfatal_on_open(
        self,
        redshift_config: RedshiftConnectionConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """a failed ``pg_backend_pid()`` read does not break open; pid simply absent."""
        conn = _build_mock_connection(
            fetchall_rows=[(1,)],
            description=[("ok", None)],
        )

        def _fetchone_side_effect(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("pg_backend_pid read failed")

        conn.recorded_cursor.fetchone.side_effect = _fetchone_side_effect

        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(redshift_config)
            # the connection still opens and the fetch succeeds despite
            # the pid read failing.
            rows = await driver.fetch("SELECT 1 AS ok")
            assert rows == [{"ok": 1}]
            warnings = [r for r in caplog.records if r.levelname == "WARNING"]
            assert any("pid" in r.getMessage().lower() for r in warnings)

            # pid absent because the read failed: cancelling a query on this
            # connection has no backend to terminate, so no terminate login is made.
            execute_blocked = asyncio.Event()
            loop = asyncio.get_running_loop()

            def _blocking_execute(*args: Any, **kwargs: Any) -> None:
                if args and _is_open_setup_stmt(args[0]):
                    return
                loop.call_soon_threadsafe(execute_blocked.set)
                import time

                for _ in range(100):
                    if conn.close.called:
                        return
                    time.sleep(0.05)

            conn.recorded_cursor.execute.side_effect = _blocking_execute
            task = asyncio.create_task(driver.fetch("SELECT pg_sleep(60)"))
            await asyncio.wait_for(execute_blocked.wait(), timeout=2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            connect_mock.assert_called_once()
            conn.close.assert_called()
            await driver.close()


# ---------------------------------------------------------------------------
# Rollback on query error
# ---------------------------------------------------------------------------


class TestRollbackOnError:
    """on query error the connection is rolled back before release.

    Redshift uses :mod:`redshift_connector` with the DB-API default of
    ``autocommit=False``: every statement implicitly opens a
    transaction and a failed statement leaves that transaction in
    ``aborted`` state. without an explicit ``ROLLBACK`` the server
    rejects every subsequent statement on the connection with
    ``25P02: current transaction is aborted, commands ignored until
    end of transaction block``. these tests pin the driver's
    rollback-before-release contract: a single bad query must not
    poison the cached connection for the next caller.
    """

    @pytest.mark.asyncio
    async def test_query_error_triggers_rollback_and_releases_connection(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """failed SELECT runs ROLLBACK and returns conn to cache (not evicted)."""
        conn = _build_mock_connection()

        # build a fresh exception type so the assertion below can match
        # by identity instead of accidentally matching one raised
        # elsewhere in the driver.
        class _ProgrammingError(Exception):
            pass

        def _execute_side_effect(*args: Any, **kwargs: Any) -> None:
            if args and _is_open_setup_stmt(args[0]):
                return
            raise _ProgrammingError("relation does not exist")

        conn.recorded_cursor.execute.side_effect = _execute_side_effect

        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(redshift_config)
            with pytest.raises(_ProgrammingError, match="relation does not exist"):
                await driver.fetch("SELECT * FROM missing")
            # rollback fired exactly once on the connection that ran
            # the bad query
            conn.rollback.assert_called_once()
            # connection survived: it's the one in the cache, ready
            # for the next caller (post-rollback the session is clean)
            # -- the next query runs on it, with no new login.
            with pytest.raises(_ProgrammingError):
                await driver.fetch("SELECT * FROM missing_again")
            connect_mock.assert_called_once()
            assert any(
                c.args and c.args[0] == "SELECT * FROM missing_again"
                for c in conn.recorded_cursor.execute.call_args_list
            )
            await driver.close()

    @pytest.mark.asyncio
    async def test_rollback_failure_evicts_connection_and_logs_warning(
        self,
        redshift_config: RedshiftConnectionConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """rollback raising drops the conn from cache + logs WARNING, original error still raised."""
        conn = _build_mock_connection()

        class _ProgrammingError(Exception):
            pass

        class _RollbackError(Exception):
            pass

        def _execute_side_effect(*args: Any, **kwargs: Any) -> None:
            if args and _is_open_setup_stmt(args[0]):
                return
            raise _ProgrammingError("relation does not exist")

        conn.recorded_cursor.execute.side_effect = _execute_side_effect
        conn.rollback.side_effect = _RollbackError("connection broken")

        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            # the caller sees the ORIGINAL query error, not the
            # rollback's secondary error -- callers act on the real
            # failure, the rollback failure is observability only.
            with pytest.raises(_ProgrammingError, match="relation does not exist"):
                await driver.fetch("SELECT * FROM missing")
            # the doubly-poisoned connection is NOT in the cache:
            # never hand a broken connection to the next caller.
            await _assert_next_query_logs_in_afresh(driver, conn)
            # WARNING captured so the rollback failure is not silently
            # swallowed even though it does not replace the raised
            # exception. matches the project no-silent-swallow rule.
            warnings = [r for r in caplog.records if r.levelname == "WARNING"]
            assert any("rollback" in r.getMessage().lower() for r in warnings)
            await driver.close()

    @pytest.mark.asyncio
    async def test_second_fetch_after_first_failure_succeeds_on_cached_conn(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """end-to-end shape: first fetch raises, second fetch succeeds on same cached conn.

        this is the user-observed shape of the bug -- a single bad
        SELECT in the agent's tool-loop used to poison every
        subsequent SELECT in the same conversation with ``25P02``.
        post-fix the cached connection is rolled back so the next
        ``fetch`` runs cleanly and ``redshift_connector.connect`` is
        called only once across both queries.

        NB since dsd-task-01 the release path rolls back on the SUCCESS
        path too (DSD-01-05: a completed ``SELECT`` must not return a
        connection to the cache holding an open snapshot), so the
        rollback count here is one per checkout, not one per failure.
        """
        conn = _build_mock_connection(
            fetchall_rows=[(1,)],
            description=[("ok", None)],
        )

        class _ProgrammingError(Exception):
            pass

        # first non-SET execute raises; subsequent ones succeed.
        call_count = {"non_set": 0}

        def _execute_side_effect(*args: Any, **kwargs: Any) -> None:
            if args and _is_open_setup_stmt(args[0]):
                return
            call_count["non_set"] += 1
            if call_count["non_set"] == 1:
                raise _ProgrammingError("relation does not exist")
            return None

        conn.recorded_cursor.execute.side_effect = _execute_side_effect

        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ) as connect_mock:
            driver = RedshiftDriver(redshift_config)
            with pytest.raises(_ProgrammingError):
                await driver.fetch("SELECT * FROM missing")
            # second call must succeed on the cached (rolled-back)
            # connection; if rollback had not fired the connection
            # would be in the aborted-transaction state and this call
            # would never have reached the cached-hit path with
            # working semantics.
            rows = await driver.fetch("SELECT 1 AS ok")
            assert rows == [{"ok": 1}]
            # exactly one connect: cache hit on the second fetch
            # proves the same connection was reused without eviction
            connect_mock.assert_called_once()
            # one rollback per checkout: the failed fetch's release and
            # the successful fetch's release. the success-path rollback
            # is the read-path fix, not an accident.
            assert conn.rollback.call_count == 2
            await driver.close()


# ---------------------------------------------------------------------------
# a statement's columns, from the result's description
# ---------------------------------------------------------------------------


class TestStatementColumns:
    """:meth:`RedshiftDriver.statement_columns` answers the description of a result and takes no row."""

    @pytest.mark.asyncio
    async def test_a_statements_columns_come_from_its_description_and_no_row_is_taken(
        self, redshift_config: RedshiftConnectionConfig
    ) -> None:
        """the statement runs as given, its columns are named and typed from the cursor's description and its row
        description's modifiers, and neither ``fetchall`` nor ``fetchmany`` is called."""
        conn = _build_mock_connection(description=[("state", 1043), ("share", 1700), ("at", 1114)])
        cursor = conn.recorded_cursor
        cursor.ps = {
            "row_desc": [{"type_modifier": 2 + 4}, {"type_modifier": ((18 << 16) | 4) + 4}, {"type_modifier": -1}]
        }
        with patch(
            "threetears.datasources.drivers.redshift_driver.redshift_connector.connect",
            return_value=conn,
        ):
            driver = RedshiftDriver(redshift_config)
            columns = await driver.statement_columns("SELECT * FROM s.t WHERE 1 = 0")
            await driver.close()
        assert [(c.name, c.type_name, c.precision, c.scale, c.length) for c in columns] == [
            ("state", "character varying", None, None, 2),
            ("share", "numeric", 18, 4, None),
            ("at", "timestamp without time zone", None, None, None),
        ]
        sent = [c.args[0] for c in cursor.execute.call_args_list if c.args and not _is_open_setup_stmt(c.args[0])]
        assert sent == ["SELECT * FROM s.t WHERE 1 = 0"]
        cursor.fetchall.assert_not_called()
        cursor.fetchmany.assert_not_called()
