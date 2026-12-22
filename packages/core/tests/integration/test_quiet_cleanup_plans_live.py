"""Integration: quiet-time cleanup reads and deletes by key on a real database, at size (append-only chunk 6).

What the unit tests (``tests/unit/collections/test_quiet_cleanup.py``, on DuckDB) cannot prove: that on YugabyteDB the
page of a scope's versions is one range of the table's ``(scope, epoch, key...)`` index, that the versions of the keys
it names are read by the primary key, and that the delete reaches each version by its whole stored key, with no
sequential scan of the table anywhere; and what a batch costs, a version removed, at each batch size (logged, for the
batch size cleanup defaults to: ``quiet_cleanup._DEFAULT_BATCH``). And, at run 19's size (2026-12-08), that the read
of a page's versions goes by the primary key where the ``(scope, epoch, key...)`` index holds every column it reads.

Against the session ``db_container``: Postgres in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``
(or ``THREETEARS_TEST_ENGINE=yugabyte`` with ``THREETEARS_TEST_POSTGRES_URL`` naming a server). The plans are asserted
on both engines.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from typing import Any, cast

import asyncpg
import pytest

from threetears.core.collections.cleanup_progress import CLEANUP_PROGRESS_SCHEMA
from threetears.core.collections.owed_holds import OWED_FILES_SCHEMA, OWED_FILES_TABLE, OwedHold, oldest_owed_hold
from threetears.core.collections.quiet_cleanup import LoadGate, QuietCleanup
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.collections.scope_epochs import WHOLE, EpochSnapshot, ScopeEpochs
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.testing.plans import explain_statement, on_yugabyte, plan_uses_index

pytestmark = pytest.mark.integration

_log = logging.getLogger(__name__)

_RESULTS = TableSchema(
    name="qc_results",
    primary_key=("office_key", "candidate"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("candidate", STRING_TYPE),
        Column("join_state_code", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("join_state_code"),
    l1_eviction=TEST_L1_TABLE,
)

#: the index cleanup pages a scope by
_INDEX = "qc_results_scope_epoch"
#: states, keys a state, and the versions each key holds: 200,000 rows, so the planner would rather scan if it could
_STATES = 50
_KEYS = 2_000
_VERSIONS = 2
#: the states' scopes
_SCOPES = tuple(f"s{n}" for n in range(_STATES))
#: an epoch's wall part far from 0; versions are stamped from it up
_BASE = 1_000_000 << 15

#: run 19's table (2026-12-08): latest_results_candidates_by_id, a seven-column key, its scope the state
_CANDIDATES = TableSchema(
    name="qc_candidates_by_id",
    primary_key=(
        "office_key",
        "candidate",
        "metric_desc",
        "join_geo_level",
        "join_district",
        "join_geo_id",
        "candidate_id",
    ),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("candidate", STRING_TYPE),
        Column("metric_desc", STRING_TYPE),
        Column("join_geo_level", STRING_TYPE),
        Column("join_district", STRING_TYPE),
        Column("join_geo_id", STRING_TYPE),
        Column("candidate_id", STRING_TYPE),
        Column("join_state_code", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("join_state_code"),
    l1_eviction=TEST_L1_TABLE,
)
#: the rows past the floor (cleanup never visits them): run 19's table held 340,977
_CURRENT_ROWS = 340_000
#: their columns' distinct values, as run 19's table's (offices, candidates, metrics, levels, districts, geographies,
#: candidate ids, states, epochs). The offices' (the hashed first key column) above all: at ~600 rows an office the
#: planner costs the batched read by the primary key at the scope index's, and the scope index, holding every column
#: read, wins the near tie (at ~10 rows an office it chose the primary key: no reproduction)
_SPREAD = (574, 1583, 7, 4, 53, 3113, 1627, 51, 51)
#: the one scope with versions under the floor, as run 19's AL: one office, 2 candidates (their ids), 7 metrics, one
#: level and district, 67 geographies: 938 keys, each with two versions under the floor, the older superseded
_SCOPE_KEYS = 938
#: a page of cleanup's (quiet_cleanup._DEFAULT_BATCH)
_PAGE = 500


class _Epochs:
    """the scope epochs cleanup listens to, nothing loading."""

    def __init__(self, scopes: list[str]) -> None:
        self.snap = EpochSnapshot(version=1, writing=None, epochs={WHOLE: 1, **dict.fromkeys(scopes, 1)}, previous={})

    def on_change(self, listener: Callable[[], None]) -> Callable[[], None]:
        return lambda: None

    async def snapshot(self) -> EpochSnapshot:
        return self.snap


class _Recorder:
    """the connection cleanup runs on, recording each statement and its parameters."""

    def __init__(self, conn: asyncpg.Connection, yugabyte: bool) -> None:
        self._conn = conn
        self._yugabyte = yugabyte
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def answers_from_yugabyte(self) -> bool:
        return self._yugabyte

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        self.sent.append((query, params))
        return [dict(row) for row in await self._conn.fetch(query, *params)]

    async def execute(self, query: str, /, *params: Any) -> str:
        self.sent.append((query, params))
        return str(await self._conn.execute(query, *params))


@pytest.fixture
async def conn(db_container: str) -> AsyncIterator[asyncpg.Connection]:
    schema = f"cleanup_{uuid.uuid4().hex[:8]}"
    held = await asyncpg.connect(db_container, command_timeout=600)
    try:
        yugabyte = await on_yugabyte(held)
        await held.execute(f"CREATE SCHEMA {schema}")
        await held.execute(f"SET search_path = {schema}")
        for declared in (_RESULTS, _CANDIDATES, RUN_MARKERS_SCHEMA, CLEANUP_PROGRESS_SCHEMA, OWED_FILES_SCHEMA):
            for statement in declared.create_statements(yugabyte=yugabyte):
                await held.execute(statement)
        yield held
    finally:
        await held.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await held.close()


async def _seed(conn: asyncpg.Connection) -> None:
    """``_KEYS`` keys in each of ``_STATES`` states, each with ``_VERSIONS`` versions, one write statement a version
    (its rows sharing one epoch, as a page's do)."""
    for version in range(_VERSIONS):
        await conn.execute(
            "INSERT INTO qc_results (office_key, candidate, join_state_code, votes, epoch, gone) "
            "SELECT 'o' || g, 'a', 's' || (g % $1), g, $2::bigint, false FROM generate_series(1, $3) g",
            _STATES,
            _BASE + version,
            _STATES * _KEYS,
        )
    await conn.execute("ANALYZE qc_results")


def _cleanup(
    recorder: _Recorder,
    batch: int,
    floor: int,
    tables: tuple[TableSchema, ...] = (_RESULTS,),
    scopes: tuple[str, ...] = _SCOPES,
) -> QuietCleanup:
    async def window() -> int | None:
        return floor

    gate = LoadGate(cast(ScopeEpochs, _Epochs(list(scopes))))
    return QuietCleanup(recorder, tables, gate, window, batch=batch, run_markers=None)


async def _seed_candidates(conn: asyncpg.Connection) -> None:
    """run 19's state: ``_CURRENT_ROWS`` versions spread as its table's (``_SPREAD``), every one at or past the floor,
    and the one scope (``AL``) whose ``_SCOPE_KEYS`` keys each hold two versions under it."""
    insert = (
        "INSERT INTO qc_candidates_by_id (office_key, candidate, metric_desc, join_geo_level, join_district, "
        "join_geo_id, candidate_id, join_state_code, votes, epoch, gone) "
    )
    offices, candidates, metrics, levels, districts, geos, ids, states, epochs = _SPREAD
    await conn.execute(
        insert + f"SELECT 'office_' || (g % {offices}), 'candidate ' || (g % {candidates}), 'm' || (g % {metrics}), "
        f"'l' || (g % {levels}), 'd' || (g % {districts}), 'geo' || (g % {geos}), 'id' || (g % {ids}), "
        f"'s' || (g % {states}), g, $1::bigint + (g % {epochs}), false FROM generate_series(1, $2) g",
        _BASE + 10,
        _CURRENT_ROWS,
    )
    for version in range(2):
        await conn.execute(
            insert + "SELECT 'AL_amendment_3', 'candidate ' || (g % 2), 'm' || ((g / 2) % 7), 'County', 'Total', "
            "'01' || (g / 14), 'id' || (g % 2), 'AL', g, $1::bigint, false FROM generate_series(0, $2 - 1) g",
            _BASE + version,
            _SCOPE_KEYS,
        )
    await conn.execute("ANALYZE qc_candidates_by_id")


async def test_cleanup_reads_a_pages_versions_by_the_primary_key(conn: asyncpg.Connection) -> None:
    """Flips if the read of every version of a page's keys reaches the table by anything but its primary key.

    Run 19 (2026-12-08): on latest_results_candidates_by_id (340,977 rows), a page of 500 keys of scope AL, YugabyteDB
    read them through the (scope, epoch, key...) index, which holds every column the read asks for, whole: 340,977
    index rows, 27 s idle, past the 5 s statement limit, so every pass failed there. By the primary key: 500 rows,
    17 ms."""
    await _seed_candidates(conn)
    yugabyte = await on_yugabyte(conn)
    recorder = _Recorder(conn, yugabyte)
    swept = await _cleanup(recorder, _PAGE, _BASE + 2, (_CANDIDATES,), ("AL",)).clean()
    assert swept.finished
    assert swept.removed == _SCOPE_KEYS
    reads = [
        (sql, params)
        for sql, params in recorder.sent
        if "qc_candidates_by_id" in sql and "unnest(" in sql and "DELETE" not in sql
    ]
    assert reads, [sql[:120] for sql, _ in recorder.sent]
    # the name the server gives its unnamed primary key, written out: the name cleanup hints is checked, not reused
    primary = "qc_candidates_by_id_pkey"
    for sql, params in reads:
        planned = await explain_statement(conn, sql, *params, yugabyte=yugabyte)
        assert plan_uses_index(planned, primary), f"the page's versions are not read by {primary}: {planned.plan}"
        # the page's keys' versions under the floor, one a key now, never the table
        assert planned.rows_scanned <= 2 * _PAGE, f"{planned.rows_scanned} rows read for {_PAGE} keys: {planned.plan}"
        _log.warning(
            "cleanup's version read on %s: %d rows read, %d answered, %.1f ms",
            "YugabyteDB" if yugabyte else "Postgres",
            planned.rows_scanned,
            planned.rows_returned,
            planned.seconds * 1000,
        )


def _nodes(plan: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)


async def _plan(conn: asyncpg.Connection, sql: str, params: tuple[Any, ...]) -> Mapping[str, Any]:
    """the statement's plan from estimates (a write is planned, never run here)."""
    explained = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {sql}", *params)
    plan: Mapping[str, Any] = json.loads(explained)[0]["Plan"]
    return plan


async def test_cleanup_pages_a_scope_through_the_scope_epoch_index(conn: asyncpg.Connection) -> None:
    """Flips if a page of a scope's versions, the versions of its keys, or the delete of what they supersede reaches
    the table by anything but its keys: the (scope, epoch, key) index for the page, the primary key for the rest."""
    await _seed(conn)
    recorder = _Recorder(conn, await on_yugabyte(conn))
    swept = await _cleanup(recorder, 500, _BASE + _VERSIONS).clean()
    assert swept.removed == _STATES * _KEYS * (_VERSIONS - 1)
    planned = [(sql, params) for sql, params in recorder.sent if "qc_results" in sql]
    pages = [entry for entry in planned if '"join_state_code" = $1' in entry[0]]
    rest = [entry for entry in planned if entry not in pages]
    assert pages and rest
    for sql, params in pages[:3]:
        plan = await _plan(conn, sql, params)
        assert plan_uses_index(plan, _INDEX), f"the page does not read {_INDEX}: {plan}"
    for sql, params in rest[:4]:
        plan = await _plan(conn, sql, params)
        scans = [node for node in _nodes(plan) if node.get("Relation Name") == "qc_results"]
        assert scans and all(node["Node Type"] != "Seq Scan" for node in scans), f"{sql[:60]} scans: {plan}"


@pytest.mark.parametrize("batch", [100, 500, 2000])
async def test_what_a_cleanup_batch_costs(conn: asyncpg.Connection, batch: int) -> None:
    """Logs ms a version removed at ``batch``, and flips if cleanup removes anything but the superseded versions."""
    await _seed(conn)
    recorder = _Recorder(conn, await on_yugabyte(conn))
    started = time.perf_counter()
    swept = await _cleanup(recorder, batch, _BASE + _VERSIONS).clean()
    elapsed = time.perf_counter() - started
    assert swept.finished
    assert swept.removed == _STATES * _KEYS * (_VERSIONS - 1)
    left = await conn.fetchval("SELECT count(*) FROM qc_results WHERE office_key = ANY($1::text[])", ["o1", "o2"])
    assert left == 2
    statements = len(recorder.sent)
    _log.warning(
        "quiet cleanup batch %d on %s: %d removed in %.2f s, %.3f ms a version, %d statements (%.2f ms each)",
        batch,
        "YugabyteDB" if await on_yugabyte(conn) else "Postgres",
        swept.removed,
        elapsed,
        elapsed * 1000 / max(1, swept.removed),
        statements,
        elapsed * 1000 / max(1, statements),
    )


async def test_the_hold_check_seeks_the_holds_key_at_night_size(conn: asyncpg.Connection) -> None:
    """Flips if cleanup's hold check (``owed_holds.oldest_owed_hold``, one a table a pass) reaches the holds table by
    anything but its primary key's ``table_name`` range, or reads past its first row, with 10,000 holds of the table
    and 10,000 of another."""
    await conn.execute(
        f"INSERT INTO {OWED_FILES_TABLE} (table_name, s_min, file, s_max) "
        "SELECT t, $1::bigint + g, t || '/owed-' || lpad(g::text, 32, '0') || '.arrow', $2::bigint "
        "FROM generate_series(1, 10000) g, (VALUES ('qc_results'), ('qc_other')) AS n(t)",
        _BASE,
        _BASE + 10_001,
    )
    await conn.execute(f"ANALYZE {OWED_FILES_TABLE}")
    recorder = _Recorder(conn, await on_yugabyte(conn))
    assert await oldest_owed_hold(recorder, "qc_results") == OwedHold(
        "qc_results", _BASE + 1, "qc_results/owed-" + "1".rjust(32, "0") + ".arrow"
    )
    [(sql, params)] = recorder.sent
    plan = await _plan(conn, sql, params)
    scans = [node for node in _nodes(plan) if node.get("Relation Name") == OWED_FILES_TABLE]
    assert scans and all(node["Node Type"] != "Seq Scan" for node in scans), plan
    # its first rows in key order, the LIMIT over the key's range: no sort of the table's holds
    assert plan["Node Type"] == "Limit" and not [node for node in _nodes(plan) if node["Node Type"] == "Sort"], plan
