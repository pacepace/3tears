"""a transaction the database asks its client to run again crosses the L3 broker as the asyncpg error a direct pool
raises.

YugabyteDB refuses a contended write with SQLSTATE 40001, and a deadlock with 40P01, aborting the transaction and
asking its client to run it again; ``retry_serialization_conflicts`` does so on asyncpg's two types. The broker names
the SQLSTATE on its failed reply; the proxy rebuilds the error from it. A refusal naming none stays unavailability.
"""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

from threetears.core.exceptions import DataLayerUnavailableError
from threetears.core.utils import retry_serialization_conflicts

from .scripted_broker import scripted_proxy


def _refused(**fields: Any) -> dict[str, Any]:
    """a failed reply as the broker sends it, ``fields`` over a refused statement's."""
    return {
        "success": False,
        "error_code": "QUERY_FAILED",
        "error_message": "could not serialize access due to concurrent update",
        **fields,
    }


@pytest.mark.parametrize(
    ("sqlstate", "error"), [("40001", asyncpg.SerializationError), ("40P01", asyncpg.DeadlockDetectedError)]
)
async def test_a_refusal_asking_to_run_again_is_the_error_a_direct_pool_raises(
    sqlstate: str, error: type[asyncpg.PostgresError]
) -> None:
    """Flips if the refusal arrives as an outage, which nothing runs again, or without its SQLSTATE or message."""
    proxy = scripted_proxy(_refused(sqlstate=sqlstate))
    with pytest.raises(error, match="could not serialize access") as raised:
        await proxy.execute("UPDATE t SET v = 1")
    assert raised.value.sqlstate == sqlstate


async def test_a_refused_statement_is_run_again_through_the_broker() -> None:
    """Flips if ``retry_serialization_conflicts`` raises the broker's first refusal."""
    proxy = scripted_proxy(_refused(sqlstate="40001"), {"success": True, "rows": [], "row_count": 1})

    async def unit() -> str:
        return str(await proxy.execute("UPDATE t SET v = 1"))

    assert await retry_serialization_conflicts(unit, attempts=2, first_wait=0) == "UPDATE 1"


@pytest.mark.parametrize("fields", [{}, {"sqlstate": None}, {"sqlstate": "57014"}], ids=["none", "null", "a_timeout"])
async def test_any_other_refusal_stays_unavailable(fields: dict[str, Any]) -> None:
    """Flips if a refusal that names no SQLSTATE asking for a re-run is raised as one that does, though its message
    reads like one: the type comes from the SQLSTATE, never from the message's words."""
    with pytest.raises(DataLayerUnavailableError):
        await scripted_proxy(_refused(**fields)).execute("UPDATE t SET v = 1")
