"""Integration: on PostgreSQL, a keyset read of a versioned table reads about one version a row it answers on every
page, whatever is left of its prefix.

A page's statement reads each key's newest version (``DISTINCT ON (key...) ORDER BY key..., epoch DESC LIMIT n``),
judged against the table's reset floor, past the page's cursor. PostgreSQL's primary key cannot hold ``epoch DESC``,
so the page is an ordered index scan with an incremental sort that stops at its ``LIMIT``, or a bitmap scan that reads
and sorts every row left in the prefix. The planner picks between them by its estimate of the rows that pass, and two
conditions made it misjudge them (#1502): the cursor named three ways at once (the planner multiplies their
selectivities), and the floor as a subquery whose value it cannot see (a guessed third). Once fewer than about 12,000
rows of the prefix were left, every page read all of them: 97,437 rows for these 24,000 versions.

The table's key past the pinned state is three columns, so the cursor is a row comparison (a one-column key's is a
plain one, which plans well either way), and it declares its reset floor, with a reset marker older than every row.

PostgreSQL alone: YugabyteDB's primary key holds ``epoch DESC`` and its page statement is not this one
(``test_newest_reads_cost_live.py`` holds its cost).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest

from threetears.core.collections.asyncpg_init import init_connection
from threetears.core.collections.run_markers import RUN_MARKERS_SCHEMA
from threetears.core.keyset import read_keyset_pages
from threetears.core.testing.plans import PlanRecorder
from threetears.interfaces.keyed.keys import (
    VersionedTable,
    declarations,
    register_versioned_table,
    restore_declarations,
)

pytestmark = [pytest.mark.integration, pytest.mark.postgres_only]

_TABLE = "kp_versions"
_KEY = ("state", "grp", "item", "run_id")

#: one state's keys: 30 groups x 20 items x 30 runs
_GROUPS, _ITEMS, _RUNS = 30, 20, 30
_KEYS = _GROUPS * _ITEMS * _RUNS

#: every third run's key holds a second version, newer: 24,000 versions of 18,000 keys
_VERSIONS = _KEYS + _KEYS // 3

_PAGE = 1_000


@pytest.fixture
async def pool(db_container: str) -> AsyncIterator[asyncpg.Pool]:
    schema = f"keyset_pages_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(db_container)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
    finally:
        await admin.close()
    made = await asyncpg.create_pool(
        db_container, min_size=1, max_size=2, init=init_connection, server_settings={"search_path": schema}
    )
    assert made is not None
    saved = declarations()
    try:
        for statement in RUN_MARKERS_SCHEMA.create_statements(yugabyte=False):
            await made.execute(statement)
        await made.execute(
            f"CREATE TABLE {_TABLE} (state text, grp text, item bigint, run_id bigint, payload text, epoch bigint, "
            "gone boolean NOT NULL DEFAULT false, PRIMARY KEY (state, grp, item, run_id, epoch))"
        )
        # two states, so the read's prefix is never the table; each key's version at epoch 2 the newer
        await made.execute(
            f"INSERT INTO {_TABLE} (state, grp, item, run_id, payload, epoch) "
            "SELECT 's' || s, 'g' || lpad(g::text, 2, '0'), i, r, 'first', 1 "
            f"FROM generate_series(1, 2) AS s, generate_series(1, {_GROUPS}) AS g, generate_series(1, {_ITEMS}) AS i, "
            f"generate_series(1, {_RUNS}) AS r"
        )
        await made.execute(
            f"INSERT INTO {_TABLE} (state, grp, item, run_id, payload, epoch) "
            f"SELECT state, grp, item, run_id, 'second', 2 FROM {_TABLE} WHERE run_id % 3 = 0"
        )
        # a reset older than every row: the floor is a real marker's, hiding nothing
        await made.execute(
            "INSERT INTO threetears_run_markers (table_name, scope, prefix, epoch) VALUES ($1, chr(30), '', 0)", _TABLE
        )
        # every row sampled (300 rows a point of the target): ANALYZE's default 30,000 of these 48,000 rows varies the
        # estimates run to run, and with them the page at which the planner reads the last two pages in one
        async with made.acquire() as conn, conn.transaction():
            await conn.execute("SET LOCAL default_statistics_target = 1000")
            await conn.execute(f"ANALYZE {_TABLE}")
        register_versioned_table(VersionedTable(_TABLE, _KEY, "epoch", "gone", resets="threetears_run_markers"))
        yield made
    finally:
        restore_declarations(saved)
        await made.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await made.close()


async def test_every_page_reads_its_own_keys_versions_and_no_more(pool: asyncpg.Pool) -> None:
    """Flips if a page of a versioned read on PostgreSQL reads the rows left in its prefix past its own (a bitmap scan
    and a sort of all of them: 97,437 rows for these 24,000 versions), or answers an older version of a key."""
    async with pool.acquire() as conn:
        checked = PlanRecorder(conn)
        read = await read_keyset_pages(
            checked,
            f"SELECT state, grp, item, run_id, payload FROM {_TABLE}",
            list(_KEY),
            where={"state": "s1"},
            page_size=_PAGE,
            table=_TABLE,
        )
    assert len(read.rows) == _KEYS
    assert {row["state"] for row in read.rows} == {"s1"}
    assert [row["payload"] for row in read.rows] == [
        "second" if row["run_id"] % 3 == 0 else "first" for row in read.rows
    ]
    pages = [plan for plan in checked.plans if _TABLE in plan.sql and "DISTINCT ON" in plan.sql]
    assert len(pages) > _KEYS // _PAGE // 2, [plan.sql for plan in checked.plans]
    read_rows = sum(plan.rows_scanned for plan in pages)
    # each version about once: a page reads its keys and the one past it (read again by the next page), its sort a
    # few rows past its last key (measured: 1,345 rows for a page's 1,001 keys' 1,335 versions); and with two pages
    # left the planner reads both in one statement, so the last page's versions are read twice. The defect read the
    # rest of the prefix every page: about four times the versions
    once = _VERSIONS + len(pages) * 20 + 50
    assert read_rows <= once + _PAGE * _VERSIONS // _KEYS, (
        read_rows,
        [(plan.rows_scanned, plan.rows_returned) for plan in pages],
    )
