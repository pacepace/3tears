"""Integration: a keyset read past a multi-column cursor after a pinned lead reads about the rows it answers, at two held
sizes, on the session ``db_container`` (Postgres in ``integration``, YugabyteDB in ``integration_yugabyte``).

YugabyteDB seeks the cursor's three forms (:meth:`~threetears.core.keyset._KeysetStatement._past`) by their leading
bound alone and filters the rest in storage, so a page past a cursor whose leading column spans more than a page read
that value's rows again from their start (``test_fill_reads_each_row_once_at_2m_rows``: 645,050 rows read for a state
of 100,000). On YugabyteDB the read steps its cursor down the key instead
(:meth:`~threetears.core.keyset._KeysetStatement._stepped`): each statement an equality prefix and one range.

The change here is one state's rows read (a state's fill): its rows, 5,000 or 25,000 (versioned: 3,000 or 12,000 keys
of two versions each), beside other states the read must never touch. Each read's statements are ``EXPLAIN
ANALYZE``-d (:class:`~threetears.core.testing.plans.PlanRecorder`) and the rows they scanned are held to the rows the
state holds plus one a statement (its page's one row more) and a small slack, at both sizes: the cost follows the rows
read, never the table, and never a page's re-read of its leading value. The read's key is the table's key
``(state, grp, run_id, seq)``, the state pinned by a set filter (the walk of a hashed lead's given values) or by an
equality filter (a versioned table's newest page, :meth:`~threetears.core.keyset._KeysetStatement._newest_page`;
a plain table's read through :func:`~threetears.core.collections.complete_copy.read_l3_arrow` and ``read_l3_rows``,
named no hashed lead, whose engine the read asks once it has a cursor: owner ruling 2026-12-20).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import asyncpg
import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.collections.asyncpg_init import init_connection  # noqa: E402
from threetears.core.collections.complete_copy import read_l3_arrow, read_l3_rows  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.keyset import keyset_arrow_pages, keyset_scope_pages  # noqa: E402
from threetears.core.testing.plans import PlanRecorder, StatementPlan, on_yugabyte  # noqa: E402
from threetears.interfaces.keyed.keys import VersionedTable, register_versioned_table  # noqa: E402

pytestmark = pytest.mark.integration

_PLAIN = "stc_plain"
_VERSIONED = "stc_versioned"
_MARKERS = "threetears_run_markers"

#: the rows a page keeps (the rail's)
_PAGE = 999

#: the two held sizes: state -> (groups, runs a group, rows a run). Each group spans more than a page, the shape that
#: re-read a page's leading value; the filler states are rows the read must never touch
_PLAIN_STATES = {
    "sa": (4, 25, 50),
    "sb": (10, 50, 50),
    # the equality-pinned reads' states: each group spans 3 and 7.5 pages (the reports' held rows: one run far over a
    # page under a state)
    "wa": (2, 60, 50),
    "wb": (4, 150, 50),
    "sf1": (10, 20, 50),
    "sf2": (10, 20, 50),
}
_VERSIONED_STATES = {"va": (3, 20, 50), "vb": (8, 30, 50), "vf1": (8, 20, 50)}
_VERSIONS = 2

#: rows a read may scan past its own and one a statement: the probes YugabyteDB's seeks make at a step's edge
_SLACK = 50

#: rows a versioned page may scan past its keys' versions: its newest relation reads a little past its ``LIMIT``
#: (YugabyteDB 2026.1, 2026-12-20: 2,024 rows for a full page of 1,000 keys of two versions, 2 for a short step's
#: one key), the same at either held size; the cursor's three forms read twice the versions instead (48,154 for
#: 24,000)
_NEWEST_A_STATEMENT = 25

_PLAIN_TYPES = {"state": pa.string(), "grp": pa.string(), "run_id": pa.int64(), "seq": pa.int64(), "v": pa.int64()}
_KEY = ("state", "grp", "run_id", "seq")
_PLAIN_COLUMNS = [
    Column("state", STRING_TYPE),
    Column("grp", STRING_TYPE),
    Column("run_id", BIGINT_TYPE),
    Column("seq", BIGINT_TYPE),
    Column("v", BIGINT_TYPE),
]


@dataclass
class _Seeded:
    pool: asyncpg.Pool
    versioned: str
    yugabyte: bool


def _rows_of(states: dict[str, tuple[int, int, int]], state: str) -> int:
    groups, runs, rows = states[state]
    return groups * runs * rows


async def _seed(conn: Any, table: str, states: dict[str, tuple[int, int, int]], epochs: int | None) -> None:
    """each state's rows, ``v`` the row's ``seq``; a versioned table's once an epoch (``epochs``), a plain one's once."""
    for state, (groups, runs, rows) in states.items():
        for epoch in [None] if epochs is None else range(1, epochs + 1):
            columns, extra = ("", "") if epoch is None else (", epoch", f", {epoch}")
            await conn.execute(
                f"INSERT INTO {table} (state, grp, run_id, seq, v{columns}) "  # noqa: S608 - trusted identifiers
                f"SELECT '{state}', 'g' || lpad(g::text, 2, '0'), g * 1000 + r, q, q{extra} "
                f"FROM generate_series(1, {groups}) AS g, generate_series(1, {runs}) AS r, "
                f"generate_series(1, {rows}) AS q"
            )


@pytest.fixture
async def seeded(db_container: str) -> AsyncIterator[_Seeded]:
    """both tables in a schema of their own, analyzed; the versioned one's declaration registered; dropped after."""
    schema = f"stc_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(db_container)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
    finally:
        await admin.close()
    pool = await asyncpg.create_pool(
        db_container, min_size=1, max_size=2, init=init_connection, server_settings={"search_path": schema}
    )
    assert pool is not None
    try:
        async with pool.acquire() as conn:
            yugabyte = await on_yugabyte(conn)
            versioned_pk = (
                "PRIMARY KEY ((state) HASH, grp ASC, run_id ASC, seq ASC, epoch DESC)"
                if yugabyte
                else "PRIMARY KEY (state, grp, run_id, seq, epoch)"
            )
            markers_pk = (
                "PRIMARY KEY ((table_name) HASH, scope ASC, prefix ASC, epoch ASC)"
                if yugabyte
                else "PRIMARY KEY (table_name, scope, prefix, epoch)"
            )
            await conn.execute(
                f"CREATE TABLE {_PLAIN} (state TEXT, grp TEXT, run_id BIGINT, seq BIGINT, v BIGINT, "
                "PRIMARY KEY (state, grp, run_id, seq))"
            )
            await conn.execute(
                f"CREATE TABLE {_VERSIONED} (state TEXT NOT NULL, grp TEXT NOT NULL, run_id BIGINT NOT NULL, "
                f"seq BIGINT NOT NULL, epoch BIGINT NOT NULL, v BIGINT, gone BOOLEAN NOT NULL DEFAULT false, "
                f"{versioned_pk})"
            )
            await conn.execute(
                f"CREATE TABLE {_MARKERS} (table_name TEXT NOT NULL, scope TEXT NOT NULL, prefix TEXT NOT NULL, "
                f"epoch BIGINT NOT NULL, {markers_pk})"
            )
            await _seed(conn, _PLAIN, _PLAIN_STATES, None)
            await _seed(conn, _VERSIONED, _VERSIONED_STATES, _VERSIONS)
            await conn.execute(f"ANALYZE {_PLAIN}")
            await conn.execute(f"ANALYZE {_VERSIONED}")
        versioned = f"{schema}.{_VERSIONED}"
        register_versioned_table(VersionedTable(versioned, _KEY, "epoch", "gone", _MARKERS, 0, ("text", "text")))
        yield _Seeded(pool=pool, versioned=versioned, yugabyte=yugabyte)
    finally:
        async with pool.acquire() as conn:
            await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await pool.close()


def _reads(plans: list[StatementPlan], table: str) -> list[StatementPlan]:
    """the statements that read the table (not the reset floor's read of the markers, nor a version() ask)."""
    return [plan for plan in plans if table in plan.sql and "version()" not in plan.sql]


def _keys(pages: list[Any]) -> list[tuple[Any, ...]]:
    table = pa.concat_tables(pages) if pages else None
    if table is None:
        return []
    columns = [table.column(name).to_pylist() for name in _KEY]
    return list(zip(*columns, strict=True))


def _expected(states: dict[str, tuple[int, int, int]], state: str) -> list[tuple[Any, ...]]:
    groups, runs, rows = states[state]
    return [
        (state, f"g{g:02d}", g * 1000 + r, q)
        for g in range(1, groups + 1)
        for r in range(1, runs + 1)
        for q in range(1, rows + 1)
    ]


def _over(plans: list[StatementPlan], rows: int) -> str:
    scanned = sum(plan.rows_scanned for plan in plans)
    return f"scanned {scanned} for {rows} rows in {len(plans)} statements: " + " | ".join(
        f"{plan.rows_scanned}/{plan.rows_returned} {' '.join(plan.sql.split())[:160]}" for plan in plans[:4]
    )


@pytest.mark.parametrize("state", ["sa", "sb"], ids=["5k", "25k"])
async def test_a_state_s_fill_scans_its_own_rows_once(seeded: _Seeded, state: str, record_property: Any) -> None:
    """Flips if a page past a cursor (state pinned, then grp, run_id, seq) reads its leading value's rows again: rows
    scanned grow past the state's rows and one a statement, at either held size."""
    async with seeded.pool.acquire() as conn:
        checked = PlanRecorder(conn)
        pages = [
            page
            async for page in keyset_scope_pages(
                checked,
                _PLAIN,
                _KEY,
                types=_PLAIN_TYPES,
                scope_column="state",
                scope_values=[state],
                scope_array="text[]",
                page_size=_PAGE,
            )
        ]
    rows = _rows_of(_PLAIN_STATES, state)
    assert _keys(pages) == _expected(_PLAIN_STATES, state)
    plans = _reads(checked.plans, _PLAIN)
    scanned = sum(plan.rows_scanned for plan in plans)
    record_property("rows_scanned", scanned)
    record_property("statements", len(plans))
    assert scanned <= rows + len(plans) + _SLACK, _over(plans, rows)


@pytest.mark.parametrize("state", ["va", "vb"], ids=["3k-keys", "12k-keys"])
async def test_a_versioned_state_s_newest_pages_scan_its_versions_once(
    seeded: _Seeded, state: str, record_property: Any
) -> None:
    """Flips if a versioned table's newest page past a cursor after a lead pinned by equality reads the lead's
    versions again from their start: rows scanned grow past the state's versions and a key's versions a statement."""
    async with seeded.pool.acquire() as conn:
        checked = PlanRecorder(conn)
        pages = [
            page
            async for page in keyset_arrow_pages(
                checked,
                f"SELECT state, grp, run_id, seq, v FROM {seeded.versioned}",  # noqa: S608 - trusted identifiers
                _KEY,
                types=_PLAIN_TYPES,
                where={"state": state},
                page_size=_PAGE,
                table=seeded.versioned,
            )
        ]
    keys = _rows_of(_VERSIONED_STATES, state)
    assert _keys(pages) == _expected(_VERSIONED_STATES, state)
    plans = _reads(checked.plans, _VERSIONED)
    scanned = sum(plan.rows_scanned for plan in plans)
    record_property("rows_scanned", scanned)
    record_property("statements", len(plans))
    assert scanned <= keys * _VERSIONS + len(plans) * _NEWEST_A_STATEMENT + _SLACK, _over(plans, keys * _VERSIONS)


@pytest.mark.parametrize("reader", ["arrow", "rows"])
@pytest.mark.parametrize("state", ["wa", "wb"], ids=["6k", "30k"])
async def test_a_state_pinned_by_equality_scans_its_own_rows_once(
    seeded: _Seeded, state: str, reader: str, record_property: Any
) -> None:
    """Flips if a read whose equality filter pins its lead, named no hashed lead (the reports' held rows through
    ``read_l3_arrow``/``read_l3_rows``), pages past its cursor by the three forms on YugabyteDB, reading its group's
    rows again from their start each page: rows scanned grow past the state's rows and one a statement, at either
    held size."""
    async with seeded.pool.acquire() as conn:
        checked = PlanRecorder(conn)
        if reader == "arrow":
            table = await read_l3_arrow(checked, _PLAIN, _PLAIN_COLUMNS, _KEY, where={"state": state}, page_size=_PAGE)
            keys = _keys([table])
        else:
            rows = await read_l3_rows(
                checked,
                _PLAIN,
                [column.name for column in _PLAIN_COLUMNS],
                _KEY,
                where={"state": state},
                page_size=_PAGE,
            )
            keys = [tuple(row[name] for name in _KEY) for row in rows]
    held = _rows_of(_PLAIN_STATES, state)
    assert keys == _expected(_PLAIN_STATES, state)
    plans = _reads(checked.plans, _PLAIN)
    scanned = sum(plan.rows_scanned for plan in plans)
    record_property("rows_scanned", scanned)
    record_property("statements", len(plans))
    assert scanned <= held + len(plans) + _SLACK, _over(plans, held)
