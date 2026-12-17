"""Integration: the kept-rows fill reads each row of a table once, by state, at 2M rows, on a real database.

Seeds a feed-shaped table of 2,000,000 rows (20 states, 10 groups, 100 runs a group, 100 rows a run) and fills every
state through :func:`~threetears.core.collections.keep_fill.fill_decisions` with real worker processes: every row read
once, one decision a run, rows a second recorded. Then fills one state on a connection whose statements are each
``EXPLAIN ANALYZE``-d (:class:`~threetears.core.testing.plans.PlanRecorder`) and counts the rows they read: that state's
100,000 rows, never the table's 2M.

Against the session ``db_container``: Postgres in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any, ClassVar

import asyncpg
import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

from threetears.core.collections.asyncpg_init import init_connection  # noqa: E402
from threetears.core.collections.delta_fold import FoldedTable  # noqa: E402
from threetears.core.collections.delta_keep import DeltaKeepRule  # noqa: E402
from threetears.core.collections.keep_fill import fill_decisions  # noqa: E402
from threetears.core.collections.keep_record import RUN_SCHEMA, KeepRecord  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.plans import PlanRecorder  # noqa: E402

pytestmark = pytest.mark.integration

_FEED = "kfl_feed"
_RECORD = KeepRecord(decisions="kfl_keep_decisions", cover="kfl_keep_cover", fill_command="fill {table} {state}")

_STATES = 20
_GROUPS = 10
_RUNS = 100
_ROWS_A_RUN = 100
_TOTAL = _STATES * _GROUPS * _RUNS * _ROWS_A_RUN
_STATE_ROWS = _GROUPS * _RUNS * _ROWS_A_RUN

#: a statement's page: under the L3 rail's cap, as the product's tool reads
_PAGE = 999

#: the most rows the one-state fill's statements may read: its rows, with room for each page's one row more and the
#: states' probe; the table holds 20 times as many
_MOST_READ = int(_STATE_ROWS * 1.05) + 2_000

_HOUR = 3_600_000_000
_T0 = 1_762_300_800_000_000


class _Rule(DeltaKeepRule):
    """keeps each group's newest run and every run on the hour."""

    version: ClassVar[int] = 1
    run_columns: ClassVar[tuple[str, ...]] = ("grp", "run_id", "instant")

    @classmethod
    def runs_of(cls, table: str, rows: Any) -> Any:
        runs = rows.group_by(["state", "grp", "run_id", "instant"], use_threads=False).aggregate([])
        count = runs.num_rows
        return pa.table(
            {
                "state": runs.column("state"),
                "tbl": pa.repeat(pa.scalar(table, pa.string()), count),
                "grp": runs.column("grp"),
                "model": pa.repeat(pa.scalar("m1", pa.string()), count),
                "rule": pa.repeat(pa.scalar(0, pa.int32()), count),
                "instant": runs.column("instant"),
                "run_id": runs.column("run_id"),
            },
            schema=RUN_SCHEMA,
        )

    @classmethod
    def decide(cls, runs: Any) -> Any:
        group = ["state", "tbl", "grp", "model", "rule"]
        newest = runs.group_by(group, use_threads=False).aggregate([("instant", "max")])
        joined = runs.join(newest, keys=group)
        instant = joined.column("instant")
        on_hour = pc.equal(pc.multiply(pc.divide(instant, _HOUR), _HOUR), instant)
        kept = pc.or_(pc.equal(instant, joined.column("instant_max")), on_hour)
        return joined.select(RUN_SCHEMA.names).append_column("kept", kept)


_TABLE = FoldedTable(
    name=_FEED,
    key=("state", "grp", "run_id", "seq"),
    columns=("state", "grp", "run_id", "seq", "instant", "value"),
    scope=("state", "lsf:"),
    keep=_Rule,
    kinds=(
        ("state", "string"),
        ("grp", "string"),
        ("run_id", "bigint"),
        ("seq", "bigint"),
        ("instant", "bigint"),
        ("value", "bigint"),
    ),
)


class _Writer:
    """the caller's writer, kept in memory: the read is under test, not the append."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def __call__(self, rows: Any, name: str) -> None:
        self.calls.append((name, rows))


@pytest.fixture
async def pool(db_container: str) -> AsyncIterator[asyncpg.Pool]:
    schema = f"keep_fill_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(db_container)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
    finally:
        await admin.close()
    made = await asyncpg.create_pool(
        db_container, min_size=1, max_size=2, init=init_connection, server_settings={"search_path": schema}
    )
    assert made is not None
    try:
        await made.execute(
            f"CREATE TABLE {_FEED} (state TEXT, grp TEXT, run_id BIGINT, seq BIGINT, instant BIGINT, value BIGINT, "
            "PRIMARY KEY (state, grp, run_id, seq))"
        )
        await made.execute(
            f"INSERT INTO {_FEED} SELECT 's' || lpad(s::text, 2, '0'), 'g' || lpad(g::text, 2, '0'), "
            f"g * 1000 + r, q, {_T0} + r::bigint * 900000000, q "
            f"FROM generate_series(1, {_STATES}) AS s, generate_series(1, {_GROUPS}) AS g, "
            f"generate_series(1, {_RUNS}) AS r, generate_series(1, {_ROWS_A_RUN}) AS q"
        )
        await made.execute(f"ANALYZE {_FEED}")
        yield made
    finally:
        await made.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await made.close()


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test keep fill live")
    try:
        yield made
    finally:
        await made.close()


async def test_fill_reads_each_row_once_at_2m_rows(
    pool: asyncpg.Pool, workers: ProcessWorkers, record_property: Any
) -> None:
    """Flips if the fill of every state reads a row twice or misses one, writes other than one decision a run, or a
    state's statements read past that state's rows."""
    writer = _Writer()
    async with pool.acquire() as conn:
        report = await fill_decisions(
            conn, writer, _RECORD, _TABLE, states=None, fill_id="live", page_size=_PAGE, workers=workers
        )
    rows_per_second = report.rows_read / report.seconds
    record_property("rows_per_second", round(rows_per_second))
    record_property("seconds", round(report.seconds, 3))
    print(f"keep fill: {report.rows_read} rows in {report.seconds:.1f} s, {rows_per_second:,.0f} rows/s")  # noqa: T201
    assert report.rows_read == _TOTAL
    assert report.runs == report.decisions == _STATES * _GROUPS * _RUNS
    assert len(report.states) == _STATES
    names = [name for name, _ in writer.calls]
    assert names == [_RECORD.decisions] * _STATES + [_RECORD.cover]

    async with pool.acquire() as conn:
        checked = PlanRecorder(conn)
        one = await fill_decisions(
            checked, _Writer(), _RECORD, _TABLE, states=["s07"], fill_id="one", page_size=_PAGE, workers=workers
        )
    assert one.rows_read == _STATE_ROWS
    plans = [plan for plan in checked.plans if _FEED in plan.sql]
    assert plans
    touched = sum(plan.rows_scanned for plan in plans)
    assert touched <= _MOST_READ, (touched, [plan.sql for plan in plans][:3])
