"""the empty probe of a versioned L3 table (``keyed.empty_tables``) answers as the newest relation does, without
choosing every key's newest version (``counts._newest_exists``).

WHY (reports, prod 2026-12-02): the probe read the table through ``newest_relation``, whose ``DISTINCT ON (key) ...
ORDER BY key, epoch DESC`` with nothing pinned sorts every version of the table before its ``LIMIT 1``; on a
1.08M-row versioned table it exceeded the 5 s read deadline (``QUERY_TIMEOUT``) in ten loads. The probe now asks for
a version passing the reset cut, live, with no newer version of its key, and stops at the first.

Each case is a fresh in-process DuckDB behind a reader naming no dialect (so the helpers take it for L3), as
``test_keyed_newest_versions`` seeds one; the answer is compared with the old statement's (``NOT EXISTS`` over
``newest_relation``). The plans on PostgreSQL and YugabyteDB are the integration pass's
(``tests/integration/test_empty_probe_plan_live.py``).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import duckdb
import pytest

from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.ddl.run_markers import run_marker_insert_sql, table_reset_marker_sql
from threetears.core.keyed import ThreadedDuckDB, empty_tables
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.interfaces.keyed.keys import newest_relation, versioned_table

_TABLE = "ep_results"

_RESULTS = TableSchema(
    name=_TABLE,
    primary_key=("state", "id"),
    columns=[Column("state", STRING_TYPE), Column("id", INT_TYPE), Column("v", INT_TYPE)],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

_DDL = (
    "(state VARCHAR, id INTEGER, v INTEGER, epoch BIGINT, gone BOOLEAN NOT NULL DEFAULT false, "
    "PRIMARY KEY (state, id, epoch))"
)

#: each case: the versions held (state, id, v, epoch, gone), the run markers (prefix values, epoch), the reset epoch
_CASES: dict[str, tuple[list[tuple[str, int, int | None, int, bool]], list[tuple[list[Any], int]], int | None]] = {
    "empty": ([], [], None),
    "only_gone": ([("CA", 1, None, 10, True), ("CA", 2, None, 12, True)], [], None),
    "live_then_gone": ([("CA", 1, 1, 10, False), ("CA", 1, None, 20, True)], [], None),
    "under_a_reset": ([("CA", 1, 1, 10, False), ("NV", 2, 2, 20, False)], [], 30),
    "after_a_reset": ([("CA", 1, 1, 10, False), ("CA", 1, 2, 40, False)], [], 30),
    "under_a_run_marker": ([("NV", 1, 1, 5, False), ("NV", 2, 2, 8, False)], [(["NV"], 15)], None),
    "under_a_key_marker": ([("OR", 1, 1, 10, False)], [(["OR", 1], 12)], None),
    "newer_than_the_marker": ([("NV", 1, 1, 5, False), ("NV", 2, 2, 25, False)], [(["NV"], 15)], None),
    "one_live_among_many": (
        [
            ("CA", 1, 1, 10, False),
            ("CA", 1, None, 20, True),
            ("CA", 2, 2, 10, False),
            ("CA", 2, 3, 20, False),
            ("CA", 2, None, 30, True),
            ("NV", 1, 4, 5, False),
            ("TX", 1, 5, 10, False),
            ("TX", 1, 6, 20, False),
            ("TX", 1, 7, 50, False),
        ],
        [(["NV"], 15)],
        None,
    ),
}


class _L3:
    """an L3 reader answering from DuckDB: it names no dialect, so every helper takes it for L3; it keeps every
    statement it was sent."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.statements: list[str] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append(query)
        return await self._inner.fetch(query, *params)


def _seeded(case: str) -> duckdb.DuckDBPyConnection:
    rows, markers, reset = _CASES[case]
    conn = duckdb.connect()
    conn.execute(f"CREATE TABLE {_TABLE} {_DDL}")
    conn.execute(
        "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
    )
    for row in rows:
        conn.execute(f"INSERT INTO {_TABLE} (state, id, v, epoch, gone) VALUES (?, ?, ?, ?, ?)", list(row))
    for prefix, epoch in markers:
        kinds = ["text", "integer"][: len(prefix)]
        conn.execute(run_marker_insert_sql(kinds, 0), [_TABLE, epoch, *prefix])
    if reset is not None:
        conn.execute(table_reset_marker_sql(), [_TABLE, reset])
    return conn


def _old_answer(conn: duckdb.DuckDBPyConnection) -> bool:
    """whether the table is empty as the old probe asked it: ``NOT EXISTS`` over every key's newest relation."""
    declared = versioned_table(_TABLE, l3=True)
    assert declared is not None
    old = f"SELECT NOT EXISTS (SELECT 1 FROM ({newest_relation(declared, _TABLE)}) AS r LIMIT 1)"
    row = conn.execute(old).fetchone()
    assert row is not None
    return bool(row[0])


@pytest.fixture(params=sorted(_CASES))
def case(request: pytest.FixtureRequest) -> Iterator[tuple[str, duckdb.DuckDBPyConnection]]:
    conn = _seeded(request.param)
    yield request.param, conn
    conn.close()


#: each case's answer: whether the table holds no row a read sees
_EMPTY = {
    "empty": True,
    "only_gone": True,
    "live_then_gone": True,
    "under_a_reset": True,
    "after_a_reset": False,
    "under_a_run_marker": True,
    "under_a_key_marker": True,
    "newer_than_the_marker": False,
    "one_live_among_many": False,
}


async def test_the_probe_answers_as_the_newest_relation_does(case: tuple[str, duckdb.DuckDBPyConnection]) -> None:
    """Flips if the probe says a table holds a row no read sees (a gone key, a version under a reset or a run marker,
    an older version), or misses the one live key among many versions: either way unlike the newest relation."""
    name, conn = case
    answered = await empty_tables(_L3(conn), [_TABLE])
    assert (answered == [_TABLE]) is _EMPTY[name]
    assert _old_answer(conn) is _EMPTY[name], "the old statement's answer is not the case's"


async def test_the_probe_of_a_versioned_table_neither_sorts_nor_chooses_every_keys_newest() -> None:
    """Flips on the old statement: ``NOT EXISTS`` over ``newest_relation``, a ``DISTINCT ON (key) ... ORDER BY key,
    epoch DESC`` over the whole table, sorted before its ``LIMIT 1`` (prod 2026-12-02: past 5 s on 1.08M rows). The
    probe reads a version and seeks its key's newer ones; the one ``ORDER BY`` left is the reset marker's own keyed
    read of the run-marker table."""
    conn = _seeded("one_live_among_many")
    reader = _L3(conn)
    await empty_tables(reader, [_TABLE])
    [sql] = reader.statements
    assert "DISTINCT ON" not in sql
    assert sql.count("ORDER BY") == sql.count("ORDER BY reset_mark.epoch DESC LIMIT 1")
    assert f'FROM "{_TABLE}" AS r ' in sql
    assert f'NOT EXISTS (SELECT 1 FROM "{_TABLE}" AS newer_version WHERE ' in sql
    conn.close()
