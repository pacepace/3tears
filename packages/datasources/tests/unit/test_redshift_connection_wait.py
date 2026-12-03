"""a statement's wait for one of :class:`RedshiftDriver`'s own connections is bounded, counted, logged and measured.

The driver's connection semaphore (sized to ``connection_cache_size``) makes the (cache_size + 1)th statement wait
before its warehouse ``statement_timeout`` starts. That wait had no bound and no log line (sweep H6): an export queued
behind the worker's other reads waited minutes unseen. These pin that the wait

- ends at the statement's own deadline with :class:`DriverConnectionWaitError` (a ``DriverPoolBusyError``: nothing
  ran, the host answers ``DATASOURCE_BUSY``), naming the semaphore;
- counts against that deadline: the statement runs under what is left of it;
- is logged once it passes a few seconds, with how many were ahead, and recorded as a metric.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from threetears.datasources.config import RedshiftConnectionConfig
from threetears.datasources.drivers import DriverConnectionWaitError, DriverPoolBusyError
from threetears.datasources.drivers import redshift_driver as driver_module
from threetears.datasources.drivers.redshift_driver import RedshiftDriver
from threetears.datasources.entities import DataSourceType

from .helpers.driver_shims import (
    REDSHIFT_TEST_PASSWORD,
    REDSHIFT_TEST_PASSWORD_ENV,
    REDSHIFT_TEST_PASSWORD_REF,
)

#: the statement the fake warehouse holds until the test lets it go
_HOLD = "SELECT 'hold'"

#: the login the driver calls, patched with the fake warehouse
_CONNECT = "threetears.datasources.drivers.redshift_driver.redshift_connector.connect"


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
    """a fake ``redshift_connector.connect``: every statement recorded; :data:`_HOLD` blocks until released."""

    def __init__(self) -> None:
        self.released = threading.Event()
        self.holding = threading.Event()
        self.statements: list[str] = []
        self._lock = threading.Lock()

    def connect(self, **_kwargs: Any) -> MagicMock:
        """open one fake connection.

        :return: the connection
        :rtype: MagicMock
        """
        conn = MagicMock(name="FakeConn")

        def _cursor() -> MagicMock:
            cur = MagicMock(name="FakeCursor")
            cur.description = [("col", None)]

            def _execute(sql: str, *_a: Any) -> None:
                with self._lock:
                    self.statements.append(sql)
                if sql == _HOLD:
                    self.holding.set()
                    assert self.released.wait(10), "the test never released the held statement"

            cur.execute = MagicMock(side_effect=_execute)
            cur.fetchall = MagicMock(return_value=[(1,)])
            cur.fetchone = MagicMock(return_value=(1,))
            cur.close = MagicMock(return_value=None)
            return cur

        conn.cursor = MagicMock(side_effect=_cursor)
        conn.commit = MagicMock(return_value=None)
        conn.rollback = MagicMock(return_value=None)
        conn.close = MagicMock(return_value=None)
        return conn


def _driver(**kwargs: Any) -> RedshiftDriver:
    """a driver with ONE connection, so a second statement waits on the semaphore.

    :param kwargs: the driver's other arguments (its wait's notice threshold, its meter)
    :ptype kwargs: Any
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
        ),
        datasource_name="wait-test",
        **kwargs,
    )


async def _holding(driver: RedshiftDriver, warehouse: _Warehouse) -> asyncio.Task[Any]:
    """start a statement that holds the driver's one connection until the warehouse is released.

    :return: its task
    :rtype: asyncio.Task[Any]
    """
    task = asyncio.ensure_future(driver.fetch(_HOLD))
    assert await asyncio.to_thread(warehouse.holding.wait, 5)
    return task


@pytest.mark.asyncio
async def test_a_wait_for_a_connection_ends_at_the_statements_deadline_naming_the_semaphore() -> None:
    """with every connection held, a statement with a 1 s deadline is refused at about 1 s, not left waiting."""
    warehouse = _Warehouse()
    with patch(_CONNECT, side_effect=warehouse.connect):
        driver = _driver()
        holder = await _holding(driver, warehouse)
        try:
            with pytest.raises(DriverConnectionWaitError) as refused:
                # the old driver waits here with no bound: this outer guard is what it would hit
                await asyncio.wait_for(driver.fetch("SELECT 2", timeout_seconds=1), timeout=4)
            assert isinstance(refused.value, DriverPoolBusyError)
            assert "semaphore" in str(refused.value)
            assert "nothing ran" in str(refused.value)
            assert "SELECT 2" not in warehouse.statements
        finally:
            warehouse.released.set()
            await holder
            await driver.close()


@pytest.mark.asyncio
async def test_the_wait_counts_against_the_statements_timeout() -> None:
    """a statement that waited about 1.5 s for a connection runs under its deadline less that wait."""
    warehouse = _Warehouse()
    with patch(_CONNECT, side_effect=warehouse.connect):
        driver = _driver()
        holder = await _holding(driver, warehouse)
        try:
            asyncio.get_running_loop().call_later(1.5, warehouse.released.set)
            assert await asyncio.wait_for(driver.fetch("SELECT 2", timeout_seconds=10), timeout=8) == [{"col": 1}]
        finally:
            warehouse.released.set()
            await holder
            await driver.close()
    index = warehouse.statements.index("SELECT 2")
    set_local = [sql for sql in warehouse.statements[:index] if "SET LOCAL statement_timeout" in sql][-1]
    # 10 s asked, about 1.5 s of it spent waiting: 9 s left (the old driver issued all 10 s)
    assert "9000" in set_local, set_local


@pytest.mark.asyncio
async def test_a_long_wait_is_logged_with_how_many_were_ahead_and_measured(caplog: pytest.LogCaptureFixture) -> None:
    """a wait past the notice threshold logs while it waits and when it ends, and every wait is a metric sample."""
    samples: list[tuple[float, dict[str, Any]]] = []
    histogram = MagicMock()
    histogram.record = MagicMock(side_effect=lambda value, attributes: samples.append((value, attributes)))
    meter = MagicMock()
    meter.create_histogram = MagicMock(return_value=histogram)
    warehouse = _Warehouse()
    with patch(_CONNECT, side_effect=warehouse.connect):
        driver = _driver(connection_wait_notice_seconds=0.2, meter=meter)
        holder = await _holding(driver, warehouse)
        try:
            caplog.set_level(logging.WARNING, logger=driver_module.log.name)
            asyncio.get_running_loop().call_later(0.6, warehouse.released.set)
            await asyncio.wait_for(driver.fetch("SELECT 2", timeout_seconds=10), timeout=8)
        finally:
            warehouse.released.set()
            await holder
            await driver.close()
    messages = [record.getMessage() for record in caplog.records]
    assert "a statement is waiting for one of this driver's warehouse connections" in messages
    ended = [
        record
        for record in caplog.records
        if record.getMessage() == "a statement waited for one of this driver's warehouse connections"
    ]
    assert len(ended) == 1
    detail = ended[0].extra_data  # type: ignore[attr-defined]
    assert detail["ahead"] == 0
    assert detail["waited_seconds"] >= 0.4
    waited = [value for value, attributes in samples if attributes["outcome"] == "acquired" and value > 0]
    assert len(waited) == 1 and waited[0] >= 0.4


@pytest.mark.asyncio
async def test_a_slow_login_counts_against_the_statements_timeout() -> None:
    """the SET LOCAL is read from the caller's deadline when it is sent: a 1.5 s login leaves 9 s of 10 (R29).

    Nothing waits on the semaphore here; the login alone takes the time. The old driver read the timeout once the
    semaphore was held, before the login, and sent all 10 s: the statement could run on in the warehouse for as long
    as the login took after its caller's deadline.
    """
    warehouse = _Warehouse()

    def _slow_login(**kwargs: Any) -> MagicMock:
        threading.Event().wait(1.5)
        return warehouse.connect(**kwargs)

    with patch(_CONNECT, side_effect=_slow_login):
        driver = _driver()
        try:
            assert await asyncio.wait_for(driver.fetch("SELECT 2", timeout_seconds=10), timeout=8) == [{"col": 1}]
        finally:
            await driver.close()
    index = warehouse.statements.index("SELECT 2")
    set_local = [sql for sql in warehouse.statements[:index] if "SET LOCAL statement_timeout" in sql][-1]
    assert "9000" in set_local, set_local
