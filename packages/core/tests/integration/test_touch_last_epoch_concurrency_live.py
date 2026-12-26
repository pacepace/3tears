"""Integration: the pre-commit touch of scope epochs (``touch_last_epoch_sql``, and a lane's ``touch_lane_marks``) run by
many transactions at once over the same scopes, on a real database.

WHY (2026-11-29, two election-night replays failed on it): on YugabyteDB the plain upsert wrote a row and its
``(last_epoch, scope)`` index entry in parallel, so two READ COMMITTED transactions stamping the same scopes with
different stamps deadlocked (40P01, not retried by the query layer since each had already written). The statement now
locks the existing rows first, sorted by scope, in the same statement. What the unit tier cannot prove: that the
database, not a fake, takes those locks before the writes, so N transactions over the same scopes all commit, none
deadlocks, and each scope ends at the greatest stamp; that the statement keeps its contract (raises, never lowers,
makes a missing scope's row at epoch 0 with no pending mark, leaves a pending mark alone); what happens when two
transactions make the same NEW scope at once (no row to lock ahead: ``ON CONFLICT`` must take it); and that loads racing
over the same scopes all land where YugabyteDB refuses some of their transactions with a conflict.

Against the session ``db_container``: Postgres in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``.
"""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.parquet as pq  # type: ignore[import-untyped]
import pytest
from prometheus_client import REGISTRY

from threetears.core.backends.protocol import LoadFile
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections.asyncpg_init import init_connection
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.collections.scope_epochs import scope_epochs_collection
from threetears.core.ddl.row_epoch import (
    EPOCH_COLUMN,
    lane_mark,
    next_epoch,
    row_versions,
    touch_lane_marks,
    touch_last_epoch_sql,
)
from threetears.core.eviction import Declared, Policy
from threetears.core.sql_fragments import quote_identifier
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.core.testing.plans import on_yugabyte
from threetears.core.utils import retry_serialization_conflicts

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

#: the runs of a transaction refused with a conflict, and the seconds before the second (doubled each time): a load's
#: own (``backends.sql._LOAD_CONFLICT_ATTEMPTS``). WHY one may be refused: the touch waits for the scopes' rows, and
#: each commit of another session wakes it to a conflict, which YugabyteDB answers by running the statement again, 60
#: times at most (``yb_max_query_layer_retries``); a session that loses the race each time gets 40001. Seen in 0 to 5 of
#: 600 transactions, most on the fastest runner, whatever its load
_ATTEMPTS = 5
#: the most of the transactions YugabyteDB may refuse: six times the most seen (5 of 600), and a third of the fewest the
#: plain upsert saw deadlock. More says the touch lost its order or the database its re-runs
_REFUSED_AT_MOST = 0.05
_FIRST_WAIT = 0.1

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
    schema: str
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
        yield _Table(pool=pool, schema=schema, quoted=quote_identifier(_EPOCHS), yugabyte=yugabyte)
    finally:
        await pool.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await pool.close()


@dataclass
class _Outcome:
    """what one session's transactions met: the stamps it committed, the deadlocks, and the conflicts it ran again."""

    committed: list[int]
    deadlocks: int = 0
    conflicts: int = 0


async def _session(table: _Table, touch: _Touch, session: int) -> _Outcome:
    """one session's transactions: each a write, then the touch at a stamp no other transaction uses, then COMMIT, run
    whole again on a conflict as a production writer runs it (``retry_serialization_conflicts``).

    A deadlock is counted before the retry sees it, so one run again still fails the test.
    """
    outcome = _Outcome(committed=[])
    async with table.pool.acquire() as conn:
        for index in range(_EACH):
            stamp = 1_000_000 + index * _SESSIONS + session

            async def unit(stamp: int = stamp) -> None:
                try:
                    async with conn.transaction(isolation="read_committed"):
                        await conn.execute(f"INSERT INTO {_DATA} (v) VALUES ($1)", stamp)  # noqa: S608 - a constant
                        await touch(conn, table.quoted, stamp, _SCOPES)
                except asyncpg.DeadlockDetectedError:
                    outcome.deadlocks += 1
                    raise
                except asyncpg.SerializationError:
                    outcome.conflicts += 1
                    raise

            await retry_serialization_conflicts(unit, attempts=_ATTEMPTS, first_wait=_FIRST_WAIT)
            outcome.committed.append(stamp)
    return outcome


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
    each win a row or its index entry and wait on the other (DeadlockDetectedError, about 1 in 6 transactions); or if a
    transaction refused with a conflict and run again whole does not commit, if PostgreSQL refuses one at all, or if
    YugabyteDB refuses more than :data:`_REFUSED_AT_MOST` of them."""
    keys = _keys(touch, _SCOPES)
    async with table.pool.acquire() as conn, conn.transaction():
        # the scopes' rows exist, as on a night: every touch finds them (a new scope is the test below)
        await touch(conn, table.quoted, 1, _SCOPES)
    results = await asyncio.gather(*(_session(table, touch, session) for session in range(_SESSIONS)))
    committed = [stamp for result in results for stamp in result.committed]
    deadlocks = sum(result.deadlocks for result in results)
    assert deadlocks == 0, f"{deadlocks} of {_SESSIONS * _EACH} transactions deadlocked (yugabyte={table.yugabyte})"
    conflicts = sum(result.conflicts for result in results)
    refused_at_most = int(_REFUSED_AT_MOST * _SESSIONS * _EACH) if table.yugabyte else 0
    assert conflicts <= refused_at_most, f"{conflicts} of {_SESSIONS * _EACH} refused: {results}"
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


#: a versioned table whose loads touch ``_SCOPES``' states
_RESULTS = TableSchema(
    name="touch_results",
    primary_key=("state_code", "geo"),
    columns=[Column("state_code", STRING_TYPE), Column("geo", STRING_TYPE), Column("votes", BIGINT_TYPE)],
    tenancy=TENANT_BY_SCHEMA,
    row_epoch=row_versions("state_code", epochs=_EPOCHS, scope_prefix="state:"),
    l1_eviction=Declared(Policy.EVICTABLE, "a test's versioned table"),
)

_STATES = ["MN", "OH", "WI"]

#: loads each session runs a round, one transaction a load
_LOADS = 25

#: the statement re-runs YugabyteDB itself may make in the loads' sessions, in place of its 60: 3 to 7 of a round's 100
#: loads are then refused, none more than twice (3 rounds, 2026-12-24)
_FEW_RERUNS = "3"

#: the rounds run, at most, until a load was refused: at the fewest seen a round without one is 1 in 20
_ROUNDS = 8


def _loads_run_again() -> float:
    """the refusals of a load's transaction run again so far in this process (``retry_serialization_conflicts``)."""
    counted = REGISTRY.get_sample_value("threetears_serialization_reruns_total", {"what": "a load's transaction"})
    return counted or 0.0


@pytest.mark.yugabyte_only
async def test_loads_racing_over_the_same_scopes_all_land_where_yugabytedb_refuses_some_with_a_conflict(
    table: _Table, db_container: str, tmp_path: Path
) -> None:
    """Flips if a load on a direct pool raises the conflict its touch of a contended scope meets rather than run its
    transaction again (the old code: the first refusal stopped the load), or a run again writes a row twice."""
    for statement in _RESULTS.create_statements(yugabyte=True):
        await table.pool.execute(statement)

    def file(session: int, load: int) -> LoadFile:
        rows = [{"state_code": state, "geo": f"g{session}-{load}", "votes": load} for state in _STATES]
        sink = io.BytesIO()
        pq.write_table(pa.Table.from_pylist(rows), sink)
        path = tmp_path / f"{session}-{load}.parquet"
        path.write_bytes(sink.getvalue())
        return LoadFile(url=path.as_uri(), rows=len(rows))

    refused_before = _loads_run_again()
    async with asyncpg.create_pool(
        db_container,
        min_size=_SESSIONS,
        max_size=_SESSIONS,
        init=init_connection,
        server_settings={"search_path": table.schema, "yb_max_query_layer_retries": _FEW_RERUNS},
    ) as pool:
        store = SqlL3Backend(pool)
        store.register_schema(_RESULTS.name, _RESULTS)

        async def loads(mine: list[LoadFile]) -> int:
            loaded = 0
            for one in mine:
                result = await store.load_files(
                    _RESULTS.name,
                    [one],
                    columns=["state_code", "geo", "votes"],
                    constants={EPOCH_COLUMN: next_epoch()},
                    rows_per_transaction=100,
                    timeout_ms=30_000,
                )
                loaded += result.row_count
            return loaded

        loaded: list[int] = []
        for round_ in range(_ROUNDS):
            each = range(round_ * _LOADS, (round_ + 1) * _LOADS)
            files = [[file(session, load) for load in each] for session in range(_SESSIONS)]
            loaded += await asyncio.gather(*(loads(mine) for mine in files))
            if _loads_run_again() > refused_before:
                break
    assert _loads_run_again() > refused_before, "no load was refused, so nothing here ran one again"
    expected = len(loaded) * _LOADS * len(_STATES)
    assert sum(loaded) == expected
    assert await table.pool.fetchval(f"SELECT count(*) FROM {_RESULTS.name}") == expected  # noqa: S608 - a constant
