"""Integration: the prefix-bounded reads (:mod:`threetears.core.keyed.prefix_bounds`) never read past their prefixes,
on the session ``db_container`` (PostgreSQL in ``integration``, YugabyteDB in ``integration_yugabyte``).

A versioned table of 30 states x 40 groups x 50 runs, two versions a key (120,000 rows), its key
``(state, grp, instant, run_id)`` as a keep-decisions record holds it. Each read is driven through the runner, its
statement captured and explained under the bounds the read sets (``newest_settings``):

- heads: each prefix's head is its last run's newest version, and the statement reads two index entries a prefix
  (the last key backward, then its newest version), never the prefix's other runs, never another prefix's;
- ranges: each prefix's own range answers its runs' newest versions, and the statement reads the versions of the keys
  inside the ranges alone;
- both read the table by its primary key on both engines: no sequential scan of it.

It asserts no speed budget. The numbers are logged.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pyarrow as pa
import pytest

from threetears.core.keyed import KeyBatch
from threetears.core.keyed.prefix_bounds import read_prefix_heads_arrow, read_prefix_ranges_arrow
from threetears.interfaces.keyed.keys import VersionedTable, newest_settings, register_versioned_table

pytestmark = pytest.mark.integration

_log = logging.getLogger(__name__)

_TABLE = "vt_prefix_bounds"
_MARKERS = "threetears_run_markers"
_STATES = 30
_GROUPS = 40
_RUNS = 50
_VERSIONS = 2

_TYPES = {"state": pa.string(), "grp": pa.string(), "instant": pa.int64(), "run_id": pa.int64(), "v": pa.int64()}


async def _on_yugabyte(conn: Any) -> bool:
    return "-YB-" in str(await conn.fetchval("SELECT version()"))


@pytest.fixture
async def seeded(db_container: str) -> AsyncIterator[tuple[Any, str, bool]]:
    """the table, seeded and analyzed in a schema of its own, its declaration registered; dropped after."""
    schema = f"pb_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(db_container)
    yugabyte = await _on_yugabyte(conn)
    name = f"{schema}.{_TABLE}"
    pk = (
        "PRIMARY KEY ((state) HASH, grp ASC, instant ASC, run_id ASC, epoch DESC)"
        if yugabyte
        else "PRIMARY KEY (state, grp, instant, run_id, epoch)"
    )
    markers_pk = (
        "PRIMARY KEY ((table_name) HASH, scope ASC, prefix ASC, epoch ASC)"
        if yugabyte
        else "PRIMARY KEY (table_name, scope, prefix, epoch)"
    )
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(
            f"CREATE TABLE {name} (state TEXT NOT NULL, grp TEXT NOT NULL, instant BIGINT NOT NULL, "
            f"run_id BIGINT NOT NULL, epoch BIGINT NOT NULL, v BIGINT, gone BOOLEAN NOT NULL DEFAULT false, {pk})"
        )
        await conn.execute(
            f"CREATE TABLE {schema}.{_MARKERS} (table_name TEXT NOT NULL, scope TEXT NOT NULL, prefix TEXT NOT NULL, "
            f"epoch BIGINT NOT NULL, {markers_pk})"
        )
        for epoch in range(1, _VERSIONS + 1):
            # one statement a version: every (state, group, run), v naming the version
            await conn.execute(
                f"INSERT INTO {name} (state, grp, instant, run_id, epoch, v) "
                f"SELECT 's' || lpad(s::text, 2, '0'), 'g' || lpad(g::text, 2, '0'), r * 10, r, {epoch}, "
                f"r * 100 + {epoch} FROM generate_series(0, {_STATES - 1}) AS s, "
                f"generate_series(0, {_GROUPS - 1}) AS g, generate_series(0, {_RUNS - 1}) AS r"
            )
        await conn.execute(f"ANALYZE {name}")
        register_versioned_table(
            VersionedTable(name, ("state", "grp", "instant", "run_id"), "epoch", "gone", _MARKERS, 0, ("text", "text"))
        )
        yield conn, name, yugabyte
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()


class _Recorder:
    """an L3 reader over one asyncpg connection that keeps every statement it sends: it is no asyncpg connection, so
    the runners send their statements as they are and the test explains each under the read's bounds itself."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *params: Any) -> list[Any]:
        self.sent.append((query, params))
        return list(await self._conn.fetch(query, *params))


async def _plan(conn: Any, sql: str, params: Any, yugabyte: bool, *, batch: bool, text: bool) -> Any:
    """the statement's plan (EXPLAIN ANALYZE), run under the bounds the read sets for its own transaction."""
    options = "ANALYZE, DIST" if yugabyte else "ANALYZE, BUFFERS"
    async with conn.transaction():
        for setting, value in newest_settings(yugabyte=yugabyte, batch=batch):
            await conn.execute(f"SET LOCAL {setting} = '{value}'")
        if text:
            return "\n".join(row[0] for row in await conn.fetch(f"EXPLAIN ({options}) {sql}", *params))
        raw = await conn.fetchval(f"EXPLAIN ({options}, FORMAT JSON) {sql}", *params)
    return json.loads(raw) if isinstance(raw, str) else raw


def _rows_read(plan: Any, yugabyte: bool) -> int:
    """rows the statement read from the table (its scans' rows, each loop's, and those its filters removed); on
    YugabyteDB the statement's own storage total."""
    top = plan[0]
    if yugabyte:
        return int(top.get("Storage Rows Scanned", 0))
    total = 0

    def walk(node: dict[str, Any]) -> None:
        nonlocal total
        if "Scan" in node.get("Node Type", "") and node.get("Relation Name", "") == _TABLE:
            loops = int(node.get("Actual Loops", 1) or 1)
            total += (int(node.get("Actual Rows", 0)) + int(node.get("Rows Removed by Filter", 0))) * loops
        for child in node.get("Plans", []):
            walk(child)

    walk(top["Plan"])
    return total


def _prefixes(count: int) -> list[tuple[str, str]]:
    """``count`` prefixes spread over the states and groups."""
    return [(f"s{place % _STATES:02d}", f"g{(place * 7) % _GROUPS:02d}") for place in range(count)]


def _batch(prefixes: list[tuple[str, str]]) -> KeyBatch:
    return KeyBatch(
        ("state", "grp"),
        [pa.array([key[0] for key in prefixes]), pa.array([key[1] for key in prefixes])],
        ("text", "text"),
    )


async def test_heads_read_two_entries_a_prefix_and_no_other_prefix(seeded: tuple[Any, str, bool]) -> None:
    """Flips if a prefix's head is not its last run's newest version, or the statement reads more than a few
    entries a prefix (another run of the prefix, another prefix's rows), or scans the table whole."""
    conn, name, yugabyte = seeded
    prefixes = _prefixes(20)
    reader = _Recorder(conn)
    heads = await read_prefix_heads_arrow(
        reader, name, prefixes=_batch(prefixes), order_by=("instant", "run_id"), types=_TYPES
    )
    last = _RUNS - 1
    assert sorted(zip(heads.column("state").to_pylist(), heads.column("grp").to_pylist(), strict=True)) == sorted(
        prefixes
    )
    assert set(heads.column("run_id").to_pylist()) == {last}
    assert set(heads.column("v").to_pylist()) == {last * 100 + _VERSIONS}
    (sql, params) = reader.sent[-1]
    read = _rows_read(await _plan(conn, sql, params, yugabyte, batch=False, text=False), yugabyte)
    text = await _plan(conn, sql, params, yugabyte, batch=False, text=True)
    _log.warning("heads of %d prefixes: %d rows read\n%s", len(prefixes), read, text)
    # two seeks a prefix of one entry each, give or take the markers' probe: never the prefix's 100 versions
    assert read <= len(prefixes) * 3 + 10, (read, text)
    assert f"Seq Scan on {_TABLE}" not in text, text


async def test_ranges_read_the_versions_inside_their_ranges_alone(seeded: tuple[Any, str, bool]) -> None:
    """Flips if a prefix's range answers a row outside it or an older version, or the statement reads more than the
    versions of the keys inside the ranges (the prefix's other runs, another prefix's rows), or scans the table
    whole."""
    conn, name, yugabyte = seeded
    prefixes = _prefixes(20)
    # each prefix its own five runs: runs place..place+4, so every prefix's range differs
    lo = [place * 10 for place in range(len(prefixes))]
    hi = [(place + 4) * 10 for place in range(len(prefixes))]
    reader = _Recorder(conn)
    rows = await read_prefix_ranges_arrow(
        reader,
        name,
        prefixes=_batch(prefixes),
        column="instant",
        lo=pa.array(lo, pa.int64()),
        hi=pa.array(hi, pa.int64()),
        types=_TYPES,
    )
    expected = sorted(
        (state, grp, run * 10, run, run * 100 + _VERSIONS)
        for place, (state, grp) in enumerate(prefixes)
        for run in range(place, place + 5)
    )
    answered = sorted(
        zip(*(rows.column(column).to_pylist() for column in ("state", "grp", "instant", "run_id", "v")), strict=True)
    )
    assert answered == expected
    (sql, params) = reader.sent[-1]
    read = _rows_read(await _plan(conn, sql, params, yugabyte, batch=True, text=False), yugabyte)
    text = await _plan(conn, sql, params, yugabyte, batch=True, text=True)
    inside = len(expected) * _VERSIONS
    _log.warning("ranges of %d prefixes: %d rows read for %d versions inside\n%s", len(prefixes), read, inside, text)
    assert read <= inside * 1.1 + 20, (read, inside, text)
    assert f"Seq Scan on {_TABLE}" not in text, text
