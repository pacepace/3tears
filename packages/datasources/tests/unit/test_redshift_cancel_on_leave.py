"""a statement :class:`RedshiftDriver` sent is cancelled on the warehouse when its caller leaves.

The caller leaves by having its task cancelled: its own wait expired, it was stopped, or its host gave up on it.
Closing the client socket does not end a Redshift statement; ``pg_terminate_backend`` from a second login does
(the docs: "You can terminate a session owned by your user."). These pin that, when the caller leaves a sent
statement,

- the session is terminated on the warehouse BEFORE the client socket is closed, so the terminate reaches the
  session the statement runs in, and the cancel is not reported failed for a socket the bridge already closed;
- each such statement is one ``datasource.driver.statement.cancelled_on_leave`` count, by outcome;
- one the warehouse may still be running (no pid) is a WARNING saying so;
- a streamed read (``fetch_iter``) is terminated the same way, not only closed;
- the connection is never handed to the next statement.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import threading
import weakref
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from threetears.datasources.config import RedshiftConnectionConfig
from threetears.datasources.drivers import redshift_driver as driver_module
from threetears.datasources.drivers.redshift_driver import RedshiftDriver
from threetears.datasources.entities import DataSourceType
from threetears.datasources.export import ExportConfig

from .helpers.driver_shims import (
    REDSHIFT_TEST_PASSWORD,
    REDSHIFT_TEST_PASSWORD_ENV,
    REDSHIFT_TEST_PASSWORD_REF,
)
from .helpers.executor_shims import keep_executor_work

#: the login the driver calls, patched with the fake warehouse
_CONNECT = "threetears.datasources.drivers.redshift_driver.redshift_connector.connect"

#: the statement the fake warehouse runs until its session is terminated (or the test gives up)
_HOLD = "SELECT 42 AS held"


@pytest.fixture(autouse=True)
def _redshift_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """make :data:`REDSHIFT_TEST_PASSWORD_REF` resolvable for every test in this module.

    :param monkeypatch: pytest's environment patcher
    :ptype monkeypatch: pytest.MonkeyPatch
    :return: None
    :rtype: None
    """
    monkeypatch.setenv(REDSHIFT_TEST_PASSWORD_ENV, REDSHIFT_TEST_PASSWORD)


class _Warehouse:
    """a fake ``redshift_connector.connect``: each login a session with its own pid, every event in order.

    A statement containing :data:`_HOLD` runs until ``pg_terminate_backend(<its pid>)`` arrives on another
    session, or its own socket is closed. ``events`` records ``("sql", pid, text)``, ``("close", pid, "")``.
    """

    def __init__(self, *, read_pids: bool = True) -> None:
        self.read_pids = read_pids
        self.events: list[tuple[str, int, str]] = []
        self.holding = threading.Event()
        self._ended: dict[int, threading.Event] = {}
        self._lock = threading.Lock()
        self._next_pid = 100

    def _record(self, event: tuple[str, int, str]) -> None:
        with self._lock:
            self.events.append(event)

    def connect(self, **_kwargs: Any) -> MagicMock:
        """open one fake session.

        :return: the connection
        :rtype: MagicMock
        """
        with self._lock:
            self._next_pid += 1
            pid = self._next_pid
            ended = threading.Event()
            self._ended[pid] = ended
        conn = MagicMock(name=f"FakeConn{pid}")

        def _cursor() -> MagicMock:
            cur = MagicMock(name="FakeCursor")
            cur.description = [("col", None)]
            row: list[Any] = [None]

            def _execute(sql: str, *_a: Any) -> None:
                self._record(("sql", pid, sql))
                if sql == "SELECT pg_backend_pid()":
                    if not self.read_pids:
                        raise RuntimeError("pid read refused")
                    row[0] = (pid,)
                elif sql.startswith("SELECT pg_terminate_backend("):
                    target = int(sql[len("SELECT pg_terminate_backend(") : -1])
                    self._ended[target].set()
                elif _HOLD in sql:
                    self.holding.set()
                    assert ended.wait(10), "the held statement was never ended"
                    raise RuntimeError("terminating connection due to administrator command")
                else:
                    row[0] = (1,)

            cur.execute = MagicMock(side_effect=_execute)
            cur.fetchall = MagicMock(return_value=[(1,)])
            cur.fetchone = MagicMock(side_effect=lambda: row[0])
            cur.fetchmany = MagicMock(return_value=[])
            cur.close = MagicMock(return_value=None)
            return cur

        def _close() -> None:
            self._record(("close", pid, ""))
            ended.set()

        conn.cursor = MagicMock(side_effect=_cursor)
        conn.commit = MagicMock(return_value=None)
        conn.rollback = MagicMock(return_value=None)
        conn.close = MagicMock(side_effect=_close)
        return conn

    def first_event(self, kind: str, pid: int, contains: str = "") -> int:
        """the index of the first event of ``kind`` for ``pid`` whose text contains ``contains``.

        :return: its index
        :rtype: int
        """
        with self._lock:
            for at, (what, on, text) in enumerate(self.events):
                if what == kind and on == pid and contains in text:
                    return at
        raise AssertionError(f"no {kind} event for pid {pid} containing {contains!r}: {self.events}")

    def statements(self) -> list[str]:
        """every statement sent, in order.

        :return: their texts
        :rtype: list[str]
        """
        with self._lock:
            return [text for what, _pid, text in self.events if what == "sql"]


def _driver(meter: Any = None) -> RedshiftDriver:
    """a driver with one connection and an export configured.

    :param meter: the meter its own instruments are made on (:func:`_counted`); None for the drivers' shared one
    :ptype meter: Any
    :return: the driver
    :rtype: RedshiftDriver
    """
    return RedshiftDriver(
        RedshiftConnectionConfig(
            datasource_type=DataSourceType.REDSHIFT,
            host="rs.example.com",
            port=5439,
            database="analytics",
            username="rs_user",
            password_ref=REDSHIFT_TEST_PASSWORD_REF,
            executor_max_workers=4,
            connection_cache_size=1,
            query_timeout_seconds=60,
            export=ExportConfig(bucket="bl-test-export"),
        ),
        datasource_name="leave-test",
        cancel_timeout_seconds=2.0,
        meter=meter,
    )


def _counted() -> tuple[Any, list[dict[str, Any]]]:
    """a meter to hand the driver (``RedshiftDriver(meter=)``), and the ``cancelled_on_leave`` counts made on it.

    :return: the meter, and each count's attributes, as it is made
    :rtype: tuple[Any, list[dict[str, Any]]]
    """
    counts: list[dict[str, Any]] = []
    meter = MagicMock()

    def counter(*, name: str, **_kwargs: Any) -> Any:
        instrument = MagicMock()
        if name == "datasource.driver.statement.cancelled_on_leave":
            instrument.add = MagicMock(side_effect=lambda _n, attributes: counts.append(attributes))
        return instrument

    meter.create_counter = MagicMock(side_effect=counter)
    return meter, counts


async def _leave(task: asyncio.Task[Any], warehouse: _Warehouse) -> None:
    """cancel ``task`` once its statement is held on the warehouse, and see the cancel through.

    :return: nothing
    :rtype: None
    """
    assert await asyncio.to_thread(warehouse.holding.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=8)


@pytest.mark.asyncio
async def test_a_left_export_is_terminated_on_the_warehouse_before_its_socket_closes_and_counted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """an UNLOAD whose caller left: pg_terminate_backend of its pid from another session, then the close; counted."""
    meter, counts = _counted()
    warehouse = _Warehouse()
    caplog.set_level(logging.WARNING, logger=driver_module.log.name)
    with patch(_CONNECT, side_effect=warehouse.connect):
        driver = _driver(meter)
        try:
            task = asyncio.ensure_future(driver.unload(_HOLD, "lsf/x", timeout_seconds=30))
            await _leave(task, warehouse)
            statement_pid = 101
            terminated = warehouse.first_event("sql", 102, f"pg_terminate_backend({statement_pid})")
            closed = warehouse.first_event("close", statement_pid)
            # the old driver closed the socket first (the bridge's cancel callback), then terminated
            assert terminated < closed, warehouse.events
            assert counts == [{"driver_type": "redshift", "datasource_name": "leave-test", "outcome": "terminated"}]
            # the socket the cancel closed is the cancel's own close, not a second one that fails
            assert not [r for r in caplog.records if "conn.close) failed" in r.getMessage()]
            # never handed to the next statement: it logs in afresh
            await driver.fetch("SELECT 2")
            assert warehouse.first_event("sql", 103, "SELECT 2")
        finally:
            await driver.close()


@pytest.mark.asyncio
async def test_a_terminated_statement_kept_by_its_executor_does_not_keep_the_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """the leave path's login and terminate, held by their executors after they ran, do not keep the driver alive."""
    kept = keep_executor_work(monkeypatch)
    warehouse = _Warehouse()
    with patch(_CONNECT, side_effect=warehouse.connect):
        driver = _driver()
        task = asyncio.ensure_future(driver.fetch(_HOLD, timeout_seconds=30))
        assert await asyncio.to_thread(warehouse.holding.wait, 5)
        task.cancel()
        # waited on, not awaited: the CancelledError, with the driver's frames in its traceback, stays on the task
        # instead of being raised into this test's own coroutine, which asyncio holds until its next step
        await asyncio.wait([task], timeout=8)
        assert task.cancelled()
        del task
    assert warehouse.first_event("sql", 102, "pg_terminate_backend(101)") >= 0
    assert kept, "the leave ran no work on an executor"
    gone = weakref.ref(driver)
    del driver
    gc.collect()
    assert gone() is None


@pytest.mark.asyncio
async def test_a_left_statement_with_no_pid_is_a_warning_and_counted(caplog: pytest.LogCaptureFixture) -> None:
    """with no pid read at open nothing can reach the statement on the warehouse: said at WARNING, counted no_pid."""
    meter, counts = _counted()
    warehouse = _Warehouse(read_pids=False)
    caplog.set_level(logging.WARNING, logger=driver_module.log.name)
    with patch(_CONNECT, side_effect=warehouse.connect):
        driver = _driver(meter)
        try:
            task = asyncio.ensure_future(driver.fetch(_HOLD, timeout_seconds=30))
            await _leave(task, warehouse)
        finally:
            await driver.close()
    assert counts == [{"driver_type": "redshift", "datasource_name": "leave-test", "outcome": "no_pid"}]
    assert any(
        "could not be cancelled on the warehouse" in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_a_left_streamed_read_is_terminated_on_the_warehouse() -> None:
    """fetch_iter's statement whose caller left is terminated on the warehouse, not only its socket closed."""
    meter, counts = _counted()
    warehouse = _Warehouse()
    with patch(_CONNECT, side_effect=warehouse.connect):
        driver = _driver(meter)

        async def _stream() -> None:
            async for _row in driver.fetch_iter(_HOLD):
                pass  # pragma: no cover -- the statement never ends before the cancel

        try:
            task = asyncio.ensure_future(_stream())
            await _leave(task, warehouse)
            assert warehouse.first_event("sql", 102, "pg_terminate_backend(101)") >= 0
            assert counts == [{"driver_type": "redshift", "datasource_name": "leave-test", "outcome": "terminated"}]
        finally:
            await driver.close()
