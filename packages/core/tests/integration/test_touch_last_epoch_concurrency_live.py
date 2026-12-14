"""Integration: the pre-commit touch of scope epochs (``touch_last_epoch_sql``, and a lane's ``touch_lane_marks``) run by
many transactions at once over the same scopes, on a real database.

WHY (2026-11-29, two election-night replays failed on it): on YugabyteDB the plain upsert wrote a row and its
``(last_epoch, scope)`` index entry in parallel, so two READ COMMITTED transactions stamping the same scopes with
different stamps deadlocked (40P01, not retried by the query layer since each had already written). The statement now
locks the existing rows first, sorted by scope, in the same statement. What the unit tier cannot prove: that the
database, not a fake, takes those locks before the writes, so N transactions over the same scopes all commit, none
deadlocks, and each scope ends at the greatest stamp; that the statement keeps its contract (raises, never lowers,
makes a missing scope's row at epoch 0 with no pending mark, leaves a pending mark alone); and what happens when two
transactions make the same NEW scope at once (no row to lock ahead: ``ON CONFLICT`` must take it).

Against the session ``db_container``: Postgres in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import asyncpg
import pytest

from threetears.core.collections.asyncpg_init import init_connection
from threetears.core.collections.scope_epochs import scope_epochs_collection
from threetears.core.ddl.row_epoch import lane_mark, touch_lane_marks, touch_last_epoch_sql
from threetears.core.testing.plans import on_yugabyte
from threetears.core.sql_fragments import quote_identifier

pytestmark = pytest.mark.integration

_EPOCHS = "touch_scope_epochs"
_DATA = "touch_data"
_LANE = "ap"
_VERSION = 7

#: sessions stamping at once, and transactions each. WHY these: the reproduction (YugabyteDB 2026.1.0.0-b118, 3-4
#: sessions, each transaction one write then the touch, every stamp different) saw 14-23% of transactions deadlock on
#: the plain upsert, so 4 x 150 meets it about a hundred times; the lock-first form met it 0 times in 1,600
_SESSIONS = 4
_EACH = 150

#: the scopes every transaction stamps: four, as the production deadlocks named
_SCOPES = ["race:x", "state:MN", "state:OH", "state:WI"]

#: rounds of two transactions making one new scope at once
_NEW_SCOPE_ROUNDS = 40

_Touch = Callable[[Any, str, int, list[str]], Awaitable[None]]


async def _touch_scopes(conn: Any, quoted: str, stamp: int, scopes: list[str]) -> None:
    await conn.execute(touch_last_epoch_sql(quoted), stamp, scopes)


async def _touch_lane(conn: Any, quoted: str, stamp: int, scopes: list[str]) -> None:
    await touch_lane_marks(conn, quoted, lane=_LANE, version=_VERSION, scopes=scopes, stamp=stamp, batch=500)


def _keys(touch: _Touch, scopes: list[str]) -> list[str]:
    """the rows ``touch`` raises for ``scopes``: the scopes' own, or the lane's marks of them."""
    return scopes if touch is _touch_scopes else [lane_mark(_LANE, scope) for scope in scopes]


@dataclass
class _Table:
    pool: asyncpg.Pool
    quoted: str
    yugabyte: bool


@pytest.fixture
async def table(db_container: str) -> AsyncIterator[_Table]:
    schema = f"touch_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(db_container)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
    finally:
        await admin.close()
    pool = await asyncpg.create_pool(
        db_container,
        min_size=1,
        max_size=_SESSIONS + 1,
        init=init_connection,
        server_settings={"search_path": schema},
    )
    assert pool is not None
    try:
        async with pool.acquire() as conn:
            yugabyte = await on_yugabyte(conn)
        for statement in scope_epochs_collection(_EPOCHS).schema.create_statements(yugabyte=yugabyte):
            await pool.execute(statement)
        await pool.execute(f"CREATE TABLE {_DATA} (k BIGSERIAL PRIMARY KEY, v INT NOT NULL)")
        yield _Table(pool=pool, quoted=quote_identifier(_EPOCHS), yugabyte=yugabyte)
    finally:
        await pool.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await pool.close()


async def _session(table: _Table, touch: _Touch, session: int) -> tuple[list[int], int]:
    """one session's transactions: each a write, then the touch at a stamp no other transaction uses, then COMMIT.

    :return: the stamps it committed, and how many transactions deadlocked
    """
    committed: list[int] = []
    deadlocks = 0
    async with table.pool.acquire() as conn:
        for index in range(_EACH):
            stamp = 1_000_000 + index * _SESSIONS + session
            try:
                async with conn.transaction(isolation="read_committed"):
                    await conn.execute(f"INSERT INTO {_DATA} (v) VALUES ($1)", stamp)  # noqa: S608 - a constant
                    await touch(conn, table.quoted, stamp, _SCOPES)
            except asyncpg.exceptions.DeadlockDetectedError:
                # NOSILENT: counted, and the test asserts the count is zero
                deadlocks += 1
            else:
                committed.append(stamp)
    return committed, deadlocks


async def _last_epochs(table: _Table, keys: list[str]) -> dict[str, Any]:
    rows = await table.pool.fetch(
        f"SELECT scope, epoch, pending, last_epoch FROM {table.quoted} WHERE scope = ANY($1::text[])",  # noqa: S608 - a constant
        keys,
    )
    return {str(row["scope"]): row for row in rows}


@pytest.mark.parametrize("touch", [_touch_scopes, _touch_lane], ids=["scopes", "lane_marks"])
async def test_many_transactions_stamping_the_same_scopes_all_commit_none_deadlocks(
    table: _Table, touch: _Touch
) -> None:
    """Flips if the touch's rows are written before they are locked in one order: on YugabyteDB two transactions then
    each win a row or its index entry and wait on the other (DeadlockDetectedError, about 1 in 6 transactions)."""
    keys = _keys(touch, _SCOPES)
    async with table.pool.acquire() as conn, conn.transaction():
        # the scopes' rows exist, as on a night: every touch finds them (a new scope is the test below)
        await touch(conn, table.quoted, 1, _SCOPES)
    results = await asyncio.gather(*(_session(table, touch, session) for session in range(_SESSIONS)))
    committed = [stamp for stamps, _ in results for stamp in stamps]
    deadlocks = sum(count for _, count in results)
    assert deadlocks == 0, f"{deadlocks} of {_SESSIONS * _EACH} transactions deadlocked (yugabyte={table.yugabyte})"
    assert len(committed) == _SESSIONS * _EACH
    rows = await _last_epochs(table, keys)
    assert {key: rows[key]["last_epoch"] for key in keys} == dict.fromkeys(keys, max(committed))


async def test_the_touch_raises_never_lowers_and_makes_a_missing_scope_at_epoch_zero(table: _Table) -> None:
    """Flips if the lock-first touch changed the statement's contract: each named scope's last_epoch raised to the
    stamp and never lowered, a missing scope's row made with epoch 0 and no pending mark, a pending mark left alone."""
    quoted = table.quoted
    await table.pool.execute(
        f"INSERT INTO {quoted} (scope, epoch, pending, last_epoch, date_created, date_updated) "  # noqa: S608 - a constant
        "VALUES ('state:TX', 5, 9, 100, now(), now()), ('state:AZ', 3, NULL, 10, now(), now())"
    )
    async with table.pool.acquire() as conn, conn.transaction():
        await conn.execute(touch_last_epoch_sql(quoted), 50, ["state:AZ", "state:GA", "state:TX"])
    rows = await _last_epochs(table, ["state:AZ", "state:GA", "state:TX"])
    assert {scope: tuple(row.values())[1:] for scope, row in rows.items()} == {
        "state:AZ": (3, None, 50),
        "state:GA": (0, None, 50),
        "state:TX": (5, 9, 100),
    }


async def test_two_transactions_making_the_same_new_scope_at_once_both_commit(table: _Table) -> None:
    """Flips if two transactions touching a scope that has no row yet (nothing to lock ahead) fail rather than one
    inserting it and the other taking ON CONFLICT's update path: both commit, and the row holds the greater stamp."""
    errors: list[str] = []
    for round_ in range(_NEW_SCOPE_ROUNDS):
        scope = f"state:new{round_}"
        barrier = asyncio.Barrier(2)

        async def one(stamp: int, scope: str = scope, barrier: asyncio.Barrier = barrier) -> str | None:
            async with table.pool.acquire() as conn:
                try:
                    async with conn.transaction(isolation="read_committed"):
                        await conn.execute(f"INSERT INTO {_DATA} (v) VALUES ($1)", stamp)  # noqa: S608 - a constant
                        await barrier.wait()
                        await conn.execute(touch_last_epoch_sql(table.quoted), stamp, ["state:MN", scope])
                except asyncpg.exceptions.PostgresError as exc:
                    # NOSILENT: named, and the test asserts there are none
                    return f"{type(exc).__name__}: {exc}"
            return None

        first, second = 2_000_000 + round_ * 2, 2_000_000 + round_ * 2 + 1
        outcomes = await asyncio.gather(one(first), one(second))
        errors.extend(outcome for outcome in outcomes if outcome is not None)
        if not any(outcomes):
            row = (await _last_epochs(table, [scope]))[scope]
            assert (row["epoch"], row["pending"], row["last_epoch"]) == (0, None, second)
    assert errors == [], f"yugabyte={table.yugabyte}: {errors[:3]}"
