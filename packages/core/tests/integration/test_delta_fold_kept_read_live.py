"""Integration: the writer's rebuild of a feed table's full reads only its kept runs' rows, by key, at real size.

Why (run 18, 2026-12-08): a cold start read 48.6M rows from L3 to keep about 16.0M (run 19: 48,247,186 rows in
1,344.9 s); the six feed tables keep about a third of what they hold, the needle feeds far less. Read through the keep
decisions record (:mod:`threetears.core.collections.keep_record`), a rebuild reads each state's decisions by the key
prefix ``(state, tbl)``, then only the kept runs' rows by ``(state, run_id)``.

A feed-shaped table of 2,000,000 rows (50 states, 25 runs a state, 1,600 rows a run); the record keeps each state's
two newest runs, 8% of the rows. The rebuild must read at most the kept rows plus 5% (a page's look-ahead row), and
its decisions read are counted (1,250). Speed bar: the seconds the read takes are logged by the rebuild ("every table
of the rebuild read from L3"); the bar is recorded here once the lead's first local run measures it (written by T2,
not run by it: a proof run held the machine).

Against the session ``db_container`` (Postgres); set ``THREETEARS_TEST_POSTGRES_URL`` to a YugabyteDB URL to run there.
"""

from __future__ import annotations

import asyncio
import io
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import pytest

pa = pytest.importorskip("pyarrow")
pa_csv = pytest.importorskip("pyarrow.csv")
pc = pytest.importorskip("pyarrow.compute")

from threetears.core.collections.asyncpg_init import init_connection  # noqa: E402
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.delta_keep import DeltaKeepRule  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.keep_record import (  # noqa: E402
    KeepRecord,
    keep_cover_schema,
    keep_decisions_schema,
)
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema  # noqa: E402
from threetears.core.collections.volume_fulls import current_full_manifest  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.core.testing.plans import on_yugabyte  # noqa: E402

pytestmark = pytest.mark.integration

_FEED = "kfl_feed"
_DECISIONS = keep_decisions_schema("kfl_keep_decisions", epochs="kfl_scope_epochs", scope_prefix="lsf:")
_COVER = keep_cover_schema("kfl_keep_cover", epochs="kfl_scope_epochs")
_RECORD = KeepRecord(decisions=_DECISIONS.name, cover=_COVER.name, fill_command="fill {table} {state}")

_STATES = 50
_RUNS = 25
_RUN_ROWS = 1_600
#: 50 x 25 x 1,600
_ROWS = _STATES * _RUNS * _RUN_ROWS
#: each state's two newest runs: 8% of the rows
_KEPT_RUNS = 2
_KEPT_ROWS = _STATES * _KEPT_RUNS * _RUN_ROWS
#: the most rows the read may answer: the kept rows, and 5% for the pages' look-ahead rows
_MOST_READ = int(_KEPT_ROWS * 1.05)
_T0 = 1_762_300_800_000_000


class _NewestTwo(DeltaKeepRule):
    """a feed's rule: each state's two newest runs, whole."""

    version = 1

    @classmethod
    def keep(cls, rows: Any) -> Any:
        if rows.num_rows == 0:
            return rows
        runs = pc.unique(rows.column("run_id")).sort()
        return rows.filter(pc.is_in(rows.column("run_id"), value_set=runs.slice(max(len(runs) - _KEPT_RUNS, 0))))


class _Rail:
    """the L3 rail as a pod meets it: each statement on a connection of its own, its rows parsed into Arrow on a
    thread; counts the rows each table's statements answered."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool
        #: rows answered, by the table a statement reads
        self.answered: dict[str, int] = {}

    async def fetch(self, query: str, *params: Any) -> list[Any]:
        return list(await self._pool.fetch(query, *params))

    async def fetch_arrow(self, query: str, /, *params: Any, types: Mapping[str, Any]) -> Any:
        chunks: list[bytes] = []

        async def take(chunk: bytes) -> None:
            chunks.append(bytes(chunk))

        async with self._pool.acquire() as conn:
            await conn.copy_from_query(query, *params, output=take, format="csv")
        rows = await asyncio.to_thread(_parsed, b"".join(chunks), types)
        for name in (_FEED, _DECISIONS.name):
            if f'FROM "{name}"' in query and len(types) > 1:
                self.answered[name] = self.answered.get(name, 0) + rows.num_rows
        return rows


def _parsed(data: bytes, types: Mapping[str, Any]) -> Any:
    if not data:
        return pa.table({name: pa.array([], kind) for name, kind in types.items()})
    return pa_csv.read_csv(
        io.BytesIO(data),
        read_options=pa_csv.ReadOptions(column_names=list(types)),
        convert_options=pa_csv.ConvertOptions(
            column_types=dict(types),
            strings_can_be_null=True,
            quoted_strings_can_be_null=False,
            # the database's text form of a boolean
            true_values=["t"],
            false_values=["f"],
        ),
    )


class _Generations:
    async def current(self, table_name: str) -> str:
        return "inc:1"

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a rebuild advances nothing")


class _Log:
    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


@dataclass
class _Db:
    rail: _Rail


@pytest.fixture
async def db(db_container: str) -> AsyncIterator[_Db]:
    """the feed table, its record and the run markers, in their own schema."""
    schema = f"kept_read_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(db_container, command_timeout=1800)
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(f"SET search_path TO {schema}")
        yugabyte = await on_yugabyte(conn)
        for table in (_DECISIONS, _COVER, RUN_MARKERS_SCHEMA):
            for statement in table.create_statements(yugabyte=yugabyte):
                await conn.execute(statement)
        await conn.execute(
            f"CREATE TABLE {_FEED} (state TEXT, run_id BIGINT, geo_id BIGINT, votes BIGINT, "
            "PRIMARY KEY (state, run_id, geo_id))"
        )
        await conn.execute(
            f"INSERT INTO {_FEED} SELECT 's' || lpad(s::text, 2, '0'), r, g, r * 1000 + g "  # noqa: S608
            f"FROM generate_series(1, {_STATES}) s, generate_series(1, {_RUNS}) r, generate_series(1, {_RUN_ROWS}) g"
        )
        await conn.execute(
            f'INSERT INTO "{_DECISIONS.name}" (state, tbl, grp, model, rule, instant, run_id, kept, rule_version, '
            "decided_by, epoch, gone) "
            f"SELECT 's' || lpad(s::text, 2, '0'), '{_FEED}', 'pres', 'm1', 1, {_T0} + r::bigint * 60000000, r, "
            f"r > {_RUNS - _KEPT_RUNS}, 1, 'load:1', 1, false "
            f"FROM generate_series(1, {_STATES}) s, generate_series(1, {_RUNS}) r"
        )
        await conn.execute(
            f'INSERT INTO "{_COVER.name}" (tbl, state, rule_version, fill_id, decisions, epoch, gone) '  # noqa: S608
            f"VALUES ('{_FEED}', '*', 1, 'fill1', {_STATES * _RUNS}, 1, false)"
        )
        for name in (_FEED, _DECISIONS.name, _COVER.name):
            await conn.execute(f'ANALYZE "{name}"')
        pool = await asyncpg.create_pool(
            db_container,
            min_size=1,
            max_size=8,
            command_timeout=1800,
            init=init_connection,
            server_settings={"search_path": schema},
        )
        try:
            yield _Db(rail=_Rail(pool))
        finally:
            await pool.close()
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()


async def test_a_rebuild_reads_only_the_kept_rows_at_real_size(db: _Db, tmp_path: Path) -> None:
    """Flips if the rebuild of a 2M-row feed table whose record keeps 8% of its rows reads more than those rows and
    5% (a whole read answers all 2,000,000), or publishes other rows than the two newest runs of each state."""
    schema = TableSchema(
        name=_FEED,
        primary_key=("state", "run_id", "geo_id"),
        columns=[
            Column("state", STRING_TYPE),
            Column("run_id", BIGINT_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_keep=_NewestTwo,
    )
    workers = ProcessWorkers(workers=1, name="test kept read live")
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=("state", "state:"))],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
        kept_record=_RECORD,
    )
    began = time.monotonic()
    try:
        assert await folds.start(db.rail, _Generations(), changes=_Log(), version=9) == (_FEED,)
    finally:
        await folds.close()
        await workers.close()
    seconds = time.monotonic() - began
    read = db.rail.answered.get(_FEED, 0)
    assert _KEPT_ROWS <= read <= _MOST_READ, (read, _KEPT_ROWS, _MOST_READ, seconds)
    assert db.rail.answered.get(_DECISIONS.name, 0) >= _STATES * _RUNS, db.rail.answered
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    assert sum(part.rows for part in manifest.tables[_FEED].parts) == _KEPT_ROWS
