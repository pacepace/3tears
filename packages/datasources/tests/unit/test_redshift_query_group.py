"""every statement :class:`RedshiftDriver` sends carries a fixed warehouse label of its kind (sweep R29).

Redshift's ``query_group`` "Applies a user-defined label to a group of queries ... This label is captured in the
query logs", so one query of the warehouse's history shows which statements were ours and of what kind. These pin
that each kind of statement is labelled, with ``SET LOCAL`` (it unwinds with the statement's transaction, so a
cached connection carries no label to the next statement), from the fixed labels only.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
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
    """a fake ``redshift_connector.connect``: every statement recorded with the cursor it ran on."""

    def __init__(self) -> None:
        self.statements: list[tuple[int, str]] = []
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
                    self.statements.append((id(cur), sql))

            cur.execute = MagicMock(side_effect=_execute)
            cur.fetchall = MagicMock(return_value=[])
            cur.fetchone = MagicMock(return_value=(1,))
            cur.fetchmany = MagicMock(return_value=[])
            cur.close = MagicMock(return_value=None)
            return cur

        conn.cursor = MagicMock(side_effect=_cursor)
        conn.commit = MagicMock(return_value=None)
        conn.rollback = MagicMock(return_value=None)
        conn.close = MagicMock(return_value=None)
        return conn

    def label_before(self, marker: str) -> str:
        """the ``SET LOCAL query_group`` sent on the same cursor before the first statement containing ``marker``.

        :return: that SET's text
        :rtype: str
        """
        with self._lock:
            at = next(i for i, (_c, sql) in enumerate(self.statements) if marker in sql)
            cursor = self.statements[at][0]
            labels = [sql for c, sql in self.statements[:at] if c == cursor and sql.startswith("SET LOCAL query_group")]
        assert labels, f"no query_group label before {marker!r}: {self.statements}"
        return labels[-1]


def _driver() -> RedshiftDriver:
    """a driver with an export configured.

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
            executor_max_workers=2,
            connection_cache_size=1,
            query_timeout_seconds=60,
            export=ExportConfig(bucket="bl-test-export"),
        ),
        datasource_name="label-test",
    )


async def _streamed(driver: RedshiftDriver) -> None:
    """read a statement through ``fetch_iter`` to its end.

    :return: nothing
    :rtype: None
    """
    async for _row in driver.fetch_iter("SELECT 'streamed'"):
        pass  # pragma: no cover -- the fake answers no rows


#: each kind of statement, what the call sends (a marker in its text), and the label it must carry
_CASES: list[tuple[str, Callable[[RedshiftDriver], Awaitable[Any]], str, str]] = [
    ("fetch", lambda d: d.fetch("SELECT 'read'", timeout_seconds=30), "SELECT 'read'", driver_module.QUERY_GROUP_READ),
    (
        "fetch_at_most",
        lambda d: d.fetch_at_most("SELECT 'most'", max_rows=5, timeout_seconds=30),
        "SELECT 'most'",
        driver_module.QUERY_GROUP_READ,
    ),
    ("fetch_iter", _streamed, "SELECT 'streamed'", driver_module.QUERY_GROUP_READ),
    (
        "execute",
        lambda d: d.execute("ANALYZE s.t", timeout_seconds=30),
        "ANALYZE s.t",
        driver_module.QUERY_GROUP_HOUSEKEEPING,
    ),
    (
        "unload",
        lambda d: d.unload("SELECT 'exported'", "lsf/x", timeout_seconds=30),
        "UNLOAD",
        driver_module.QUERY_GROUP_EXPORT,
    ),
    ("test_connection", lambda d: d.test_connection(), "SELECT 1", driver_module.QUERY_GROUP_HOUSEKEEPING),
    ("table_hashes", lambda d: d.table_hashes(["s"]), "has_table_privilege", driver_module.QUERY_GROUP_FINGERPRINT),
    ("list_tables", lambda d: d.list_tables(["s"]), "has_table_privilege", driver_module.QUERY_GROUP_HOUSEKEEPING),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("_name", "call", "marker", "label"), _CASES, ids=[case[0] for case in _CASES])
async def test_each_kind_of_statement_carries_its_fixed_label(
    _name: str, call: Callable[[RedshiftDriver], Awaitable[Any]], marker: str, label: str
) -> None:
    """the statement's own cursor sends ``SET LOCAL query_group TO '<its kind's label>'`` before it."""
    warehouse = _Warehouse()
    with patch(_CONNECT, side_effect=warehouse.connect):
        driver = _driver()
        try:
            await asyncio.wait_for(call(driver), timeout=8)
        finally:
            await driver.close()
    assert warehouse.label_before(marker) == f"SET LOCAL query_group TO '{label}'"


def test_the_labels_are_fixed_and_fit_the_narrowest_history_column() -> None:
    """only the fixed labels are sent, each within the 15 characters ``stv_inflight`` keeps; others are refused."""
    for label in (
        driver_module.QUERY_GROUP_READ,
        driver_module.QUERY_GROUP_EXPORT,
        driver_module.QUERY_GROUP_FINGERPRINT,
        driver_module.QUERY_GROUP_HOUSEKEEPING,
    ):
        assert len(label) <= 15
        assert driver_module.set_query_group_sql(label) == f"SET LOCAL query_group TO '{label}'"
    with pytest.raises(ValueError):
        driver_module.set_query_group_sql("x'; DROP TABLE t; --")
