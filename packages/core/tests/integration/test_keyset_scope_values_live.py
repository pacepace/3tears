"""Integration: the states a versioned table holds a live row of (``keyset_scope_values``) are read by one probe a
state that stops at the state's first live key, its run markers sought a kept key at a time, never joined.

The writer's rebuild of its fulls from L3 (``delta_fold._read_table``) asks this for every table its state leads.
Each state's probe was its newest relation pinned to the state, its run markers a ``LEFT JOIN``; on YugabyteDB, with
bound parameters, that planned as a "YB Batched Nested Loop Anti Join", which takes 1,024 keys before it answers one
and filters each against every run marker of the state. Measured 2026-12-05 on a real-size local L3
(``lsf_county_projections``, 50 states, 164 markers a state): 167,936 pairs filtered a probe, ~200 ms a probe,
6.5 s (custom plan) to 9.3 s (generic plan) for the 50-state statement, past the hub's 5,000 ms read limit. With the
markers sought (``keyset._state_probe``, ``marker_seek``'s ``LEFT JOIN LATERAL ... LIMIT 1``, the state pinned inside
the ``DISTINCT ON``) the probe read the same 50 states in 69-124 ms, 150 storage requests. The unit tests (``tests/unit/test_keyed_newest_versions.py``, on
DuckDB) pin the statement's shape and its answers; these prove the answers, the plan and the time on a real database.

Against the session ``db_container``: Postgres in the ``integration`` suite, YugabyteDB in ``integration_yugabyte``.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any

import asyncpg
import pytest

from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.ddl.run_markers import run_marker_insert_sql
from threetears.core.keyset import keyset_scope_values
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.testing.plans import on_yugabyte

pytestmark = pytest.mark.integration

pa = pytest.importorskip("pyarrow")

_NAME = "scope_values_live"

_TABLE = TableSchema(
    name=_NAME,
    primary_key=("state", "run_id", "id"),
    columns=[
        Column("state", STRING_TYPE),
        Column("run_id", BIGINT_TYPE),
        Column("id", BIGINT_TYPE),
        Column("votes", BIGINT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

#: states with live rows, live keys a state (past YugabyteDB's batch of 1,024 keys), run markers a state: the real
#: table's 50 states and 164 markers a state, each marker a run holding no rows
_STATES = 50
_KEYS = 1_100
_MARKERS = 160
#: the run every live row is in; the markers name runs past it
_LIVE_RUN = 1
_FIRST_EMPTY_RUN = 1_000
#: an epoch's wall part far from 0; rows at _BASE + 1, markers newer
_BASE = 1_000_000 << 15
_ROW_EPOCH = _BASE + 1
_MARKER_EPOCH = _BASE + 10

#: a state holding only a gone marker, one holding only rows under a newer run marker of their run, one whose keys'
#: older versions are live but their newest is gone: none of them holds a row a read sees
_ONLY_GONE = "x_gone"
_ONLY_MARKED = "x_marked"
_ONLY_OLDER = "x_older"

#: the states the probe must answer
_LIVE_STATES = sorted(f"s{index:02d}" for index in range(_STATES))

#: the most the 50-state call may take. Measured 2026-12-05 on the real-size local L3 (YugabyteDB 2026.1): the sought
#: form 70-124 ms for the probe statement, the joined form 6,520 ms (custom plan) and 9,325 ms (generic plan). 1,000 ms
#: is 8x the slowest sought run and 5x under the hub's 5,000 ms read limit; the joined form is 6.5x over it
_BUDGET_S = 1.0


class _Reader:
    """the connection the reads run on, keeping each statement and its parameters (bound, as the hub binds them)."""

    def __init__(self, conn: asyncpg.Connection, yugabyte: bool) -> None:
        self._conn = conn
        self._yugabyte = yugabyte
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def answers_from_yugabyte(self) -> bool:
        return self._yugabyte

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        self.sent.append((query, params))
        return [dict(row) for row in await self._conn.fetch(query, *params)]


@pytest.fixture
async def conn(db_container: str) -> AsyncIterator[asyncpg.Connection]:
    schema = f"scopevalues_{uuid.uuid4().hex[:8]}"
    held = await asyncpg.connect(db_container, command_timeout=600)
    try:
        yugabyte = await on_yugabyte(held)
        await held.execute(f"CREATE SCHEMA {schema}")
        await held.execute(f"SET search_path = {schema}")
        for declared in (_TABLE, RUN_MARKERS_SCHEMA):
            for statement in declared.create_statements(yugabyte=yugabyte):
                await held.execute(statement)
        await held.execute(
            f"INSERT INTO {_NAME} (state, run_id, id, votes, epoch, gone) "
            "SELECT 's' || lpad((g / $1)::text, 2, '0'), $2::bigint, g % $1, g, $3::bigint, false "
            "FROM generate_series(0, $4 - 1) g",
            _KEYS,
            _LIVE_RUN,
            _ROW_EPOCH,
            _STATES * _KEYS,
        )
        await held.execute(
            f"INSERT INTO {_NAME} (state, run_id, id, votes, epoch, gone) VALUES "
            "($1, $4::bigint, 0, NULL, $5::bigint, true), "
            "($2, $4::bigint, 0, 1, $5::bigint, false), "
            "($3, $4::bigint, 0, 1, $5::bigint, false), ($3, $4::bigint, 0, NULL, $5::bigint + 1, true)",
            _ONLY_GONE,
            _ONLY_MARKED,
            _ONLY_OLDER,
            _LIVE_RUN,
            _ROW_EPOCH,
        )
        marker = run_marker_insert_sql(["text", "bigint"], 0)
        await held.executemany(
            marker,
            [
                (_NAME, _MARKER_EPOCH, state, _FIRST_EMPTY_RUN + run)
                for state in _LIVE_STATES
                for run in range(_MARKERS)
            ],
        )
        await held.execute(marker, _NAME, _MARKER_EPOCH, _ONLY_MARKED, _LIVE_RUN)
        await held.execute(f"ANALYZE {_NAME}")
        await held.execute("ANALYZE threetears_run_markers")
        yield held
    finally:
        await held.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await held.close()


async def _scope_values(reader: _Reader) -> list[Any]:
    return await keyset_scope_values(reader, _NAME, scope_column="state", scope_type=pa.string(), page_size=1_000)


def _probe(reader: _Reader) -> tuple[str, tuple[Any, ...]]:
    """the one probe statement the call sent (the UNION ALL of a probe a state), with its parameters."""
    probes = [(sql, params) for sql, params in reader.sent if " UNION ALL " in sql]
    assert len(probes) == 1, [sql[:200] for sql, _ in reader.sent]
    return probes[0]


def _nodes(plan: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)


async def test_scope_values_answer_the_states_with_a_live_row(conn: asyncpg.Connection) -> None:
    """Flips if a state holding only a gone marker, only rows under a newer run marker of their run, or only older
    versions under a gone newest one reads as a state, or a state with live keys under 160 markers of empty runs is
    left out."""
    reader = _Reader(conn, await on_yugabyte(conn))
    states = await _scope_values(reader)
    assert sorted(states) == _LIVE_STATES
    _, params = _probe(reader)
    assert {_ONLY_GONE, _ONLY_MARKED, _ONLY_OLDER} <= set(params), "the walk found every state, the probe judged them"


async def test_each_state_s_probe_seeks_its_markers_and_never_anti_joins_them(conn: asyncpg.Connection) -> None:
    """Flips if the probe statement, planned with its parameters bound, judges the run markers by an anti join (the
    joined form's plan on Postgres and YugabyteDB alike: on YugabyteDB the batched nested loop that took 1,024 keys a
    state against every marker before it answered one) or reads them by a hash, in place of a seek under a ``Limit``
    a kept key."""
    reader = _Reader(conn, await on_yugabyte(conn))
    await _scope_values(reader)
    sql, params = _probe(reader)
    explained = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {sql}", *params)
    plan: Mapping[str, Any] = json.loads(explained)[0]["Plan"]
    nodes = list(_nodes(plan))
    anti = [node.get("Node Type") for node in nodes if node.get("Join Type") == "Anti"]
    hashed = [node.get("Node Type") for node in nodes if "Hash" in str(node.get("Node Type"))]
    assert not anti, f"the run markers were anti-joined: {anti}"
    assert not hashed, f"the probe hashed a relation: {hashed}"


@pytest.mark.loop_timing
async def test_scope_values_speed_at_real_size(conn: asyncpg.Connection) -> None:
    """the 50-state call answers within _BUDGET_S (1,000 ms), best of three: 50 states of 1,100 live keys, 160 run
    markers a state of runs holding no rows. Measured 2026-12-05 on the real-size local L3 (YugabyteDB): the joined
    form's statement 6,520-9,325 ms, the sought form's 70-124 ms; the hub refuses a read past 5,000 ms, so the writer's
    rebuild of its fulls on a full L3 failed every time."""
    reader = _Reader(conn, await on_yugabyte(conn))
    best = float("inf")
    for _ in range(3):
        began = time.perf_counter()
        states = await _scope_values(reader)
        best = min(best, time.perf_counter() - began)
        assert sorted(states) == _LIVE_STATES
    assert best <= _BUDGET_S, (
        f"keyset_scope_values took {best * 1000:.0f} ms, over its {_BUDGET_S * 1000:.0f} ms budget"
    )
