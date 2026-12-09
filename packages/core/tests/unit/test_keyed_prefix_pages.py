"""the prefix read (:func:`threetears.core.keyed.prefix_pages.read_prefix_pages_arrow`) answers one key prefix's rows of
an L3 table, narrowed by a set of a later key column's values and by pins past the prefix, a page at a time: each
key's newest live version, never a row of another prefix, never an older version, the set bound as ONE parameter.

Correctness runs on an in-process DuckDB, behind a reader that names no dialect (so the helpers take it for L3, the
set bound as one list of its texts) and as itself (the set bound as its texts' Arrow array). The seeded
versioned table, key ``(state, run_id, window_minutes, geo_id)``:

- ``CA``: runs 1, 2, 3, windows 15 and 30, geos 0 and 1, ``v = run * 100 + window + geo`` at epoch 10; run 2, window
  15, geo 0 again at epoch 20 (``v = 999``); run 3, window 30, geo 1 gone at epoch 30;
- ``NV``: run 1, window 15, geo 0 (``v = 7``).
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator, Iterator
from typing import Any

import duckdb
import pyarrow as pa
import pytest

from threetears.core.collections.schema_backed import BIGINT_TYPE, INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.keyed import KeyBatch, ThreadedDuckDB
from threetears.core.keyed.prefix_pages import read_prefix_pages_arrow
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.interfaces.keyed.keys import versioned_table

_TABLE = "pp_feed"

_KEY = ("state", "run_id", "window_minutes", "geo_id")

_SCHEMA = TableSchema(
    name=_TABLE,
    primary_key=_KEY,
    columns=[
        Column("state", STRING_TYPE),
        Column("run_id", BIGINT_TYPE),
        Column("window_minutes", INT_TYPE),
        Column("geo_id", BIGINT_TYPE),
        Column("v", BIGINT_TYPE),
    ],
    row_epoch=row_versions("state"),
    l1_eviction=TEST_L1_TABLE,
)

_TYPES = {
    "state": pa.string(),
    "run_id": pa.int64(),
    "window_minutes": pa.int32(),
    "geo_id": pa.int64(),
    "v": pa.int64(),
}


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    """the versioned table as the module's docstring seeds it."""
    conn = duckdb.connect()
    conn.execute(
        f"CREATE TABLE {_TABLE} (state VARCHAR, run_id BIGINT, window_minutes INTEGER, geo_id BIGINT, v BIGINT, "
        "epoch BIGINT, gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (state, run_id, window_minutes, geo_id, epoch))"
    )
    conn.execute(
        "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT)"
    )
    conn.execute(
        f"INSERT INTO {_TABLE} SELECT 'CA', r, w, g, r * 100 + w + g, 10, false "  # noqa: S608
        "FROM range(1, 4) a(r), (VALUES (15), (30)) b(w), range(2) c(g)"
    )
    conn.execute(f"INSERT INTO {_TABLE} VALUES ('CA', 2, 15, 0, 999, 20, false), ('CA', 3, 30, 1, NULL, 30, true)")  # noqa: S608
    conn.execute(f"INSERT INTO {_TABLE} VALUES ('NV', 1, 15, 0, 7, 10, false)")  # noqa: S608
    yield conn
    conn.close()


class _L3:
    """an L3 reader answering from DuckDB: it names no dialect, so every helper takes it for L3; it keeps every
    statement and its parameters."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._inner = ThreadedDuckDB(conn)
        self.statements: list[str] = []
        self.params: list[tuple[Any, ...]] = []

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append(query)
        self.params.append(params)
        return await self._inner.fetch(query, *params)

    def reads(self) -> list[tuple[str, tuple[Any, ...]]]:
        """the statements reading the table's rows, with their parameters."""
        return [
            (sql, params)
            for sql, params in zip(self.statements, self.params, strict=True)
            if f'FROM "{_TABLE}"' in sql and '"v"' in sql
        ]


def _prefix(state: str) -> KeyBatch:
    return KeyBatch(("state",), [pa.array([state])], ("text",))


def _runs(*runs: int) -> KeyBatch:
    return KeyBatch(("run_id",), [pa.array(runs, pa.int64())], ("bigint",))


async def _all(pages: AsyncGenerator[Any, None]) -> list[pa.Table]:
    return [page async for page in pages]


def _rows(pages: list[pa.Table]) -> list[tuple[Any, ...]]:
    if not pages:
        return []
    joined = pa.concat_tables(pages)
    return list(zip(*(joined.column(name).to_pylist() for name in _TYPES), strict=True))


def _ca(runs: tuple[int, ...], windows: tuple[int, ...] = (15, 30)) -> list[tuple[Any, ...]]:
    """CA's live newest rows of ``runs`` and ``windows``, in key order."""
    rows = []
    for run in runs:
        for window in windows:
            for geo in (0, 1):
                if (run, window, geo) == (3, 30, 1):
                    continue
                value = 999 if (run, window, geo) == (2, 15, 0) else run * 100 + window + geo
                rows.append(("CA", run, window, geo, value))
    return rows


async def test_a_prefix_reads_its_own_rows_newest_live_in_key_order(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if a row of another prefix, an older version or a gone key is answered, or the order is not the key's."""
    reader = _L3(db)
    pages = await _all(
        read_prefix_pages_arrow(reader, _TABLE, key=_KEY, prefix=_prefix("CA"), types=_TYPES, page_size=100)
    )
    assert _rows(pages) == _ca((1, 2, 3))
    assert all(page.schema == pa.schema(list(_TYPES.items())) for page in pages)


async def test_a_set_of_a_later_key_column_narrows_the_prefix(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if a run outside the set is read: runs 1 and 3 of CA, every statement naming the set."""
    reader = _L3(db)
    pages = await _all(
        read_prefix_pages_arrow(
            reader, _TABLE, key=_KEY, prefix=_prefix("CA"), types=_TYPES, page_size=100, among=_runs(3, 1, 3)
        )
    )
    assert _rows(pages) == _ca((1, 3))
    assert reader.reads()
    assert all('"run_id" = ANY(' in sql for sql, _ in reader.reads())


async def test_the_set_is_bound_as_one_parameter_its_values_distinct(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if the set is bound a parameter a value, or a repeated value is bound twice: one parameter, ``1`` and
    ``3`` once each."""
    reader = _L3(db)
    await _all(
        read_prefix_pages_arrow(
            reader, _TABLE, key=_KEY, prefix=_prefix("CA"), types=_TYPES, page_size=100, among=_runs(3, 1, 3)
        )
    )
    for _, params in reader.reads():
        lists = [param for param in params if isinstance(param, list)]
        assert len(lists) == 1, params
        assert sorted(str(value) for value in lists[0]) == ["1", "3"], lists


async def test_the_set_is_judged_inside_the_newest_relation(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if the set's spelling is judged after each key's newest version is chosen: every version of the prefix
    would be read before the set narrows it."""
    reader = _L3(db)
    await _all(
        read_prefix_pages_arrow(
            reader, _TABLE, key=_KEY, prefix=_prefix("CA"), types=_TYPES, page_size=100, among=_runs(1, 3)
        )
    )
    versioned = versioned_table(_TABLE, l3=True)
    assert versioned is not None
    for sql, _ in reader.reads():
        # the newest relation's own filter: the rows its DISTINCT ON chooses each key's newest version among
        inner = re.search(r'DISTINCT ON .*? AS t WHERE (.*?) ORDER BY t\."state"', sql)
        assert inner is not None, sql
        condition = re.search(r'"run_id" = ANY\([^()]*\)', inner.group(1))
        assert condition is not None, f"the set is judged after the newest version is chosen: {sql}"
        assert versioned.judged_within(condition.group(0)), condition.group(0)


async def test_pins_past_the_set_narrow_further(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if a pin past the prefix is not applied: run 2's window 15 alone."""
    reader = _L3(db)
    pages = await _all(
        read_prefix_pages_arrow(
            reader,
            _TABLE,
            key=_KEY,
            prefix=_prefix("CA"),
            types=_TYPES,
            page_size=100,
            among=_runs(2),
            pins={"window_minutes": 15},
        )
    )
    assert _rows(pages) == _ca((2,), (15,))


async def test_pages_are_read_one_at_a_time(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if the read takes more than a page before its first is handed on: a page of 2 rows is handed on after
    one statement of the table's rows, and every page holds at most 2."""
    reader = _L3(db)
    pages = read_prefix_pages_arrow(reader, _TABLE, key=_KEY, prefix=_prefix("CA"), types=_TYPES, page_size=2)
    first = await anext(pages)
    assert first.num_rows == 2
    assert len(reader.reads()) == 1
    rest = await _all(pages)
    assert all(page.num_rows <= 2 for page in rest)
    assert _rows([first, *rest]) == _ca((1, 2, 3))


async def test_an_empty_set_reads_nothing(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if an empty set reads the prefix (or anything): no statement is sent."""
    reader = _L3(db)
    pages = await _all(
        read_prefix_pages_arrow(
            reader, _TABLE, key=_KEY, prefix=_prefix("CA"), types=_TYPES, page_size=100, among=_runs()
        )
    )
    assert pages == []
    assert reader.statements == []


async def test_an_in_process_duckdb_binds_the_set_as_arrow(db: duckdb.DuckDBPyConnection) -> None:
    """Flips if the read does not answer through an in-process DuckDB, which is handed the set's Arrow texts."""
    pages = await _all(
        read_prefix_pages_arrow(
            ThreadedDuckDB(db), _TABLE, key=_KEY, prefix=_prefix("NV"), types=_TYPES, page_size=100, among=_runs(1)
        )
    )
    assert _rows(pages) == [("NV", 1, 15, 0, 7)]


@pytest.mark.parametrize(
    ("prefix", "among", "pins"),
    [
        # not the key's lead
        (KeyBatch(("run_id",), [[1]], ("bigint",)), None, None),
        # two prefixes
        (KeyBatch(("state",), [["CA", "NV"]], ("text",)), None, None),
        # a set on a prefix column
        (KeyBatch(("state",), [["CA"]], ("text",)), KeyBatch(("state",), [["CA"]], ("text",)), None),
        # a set on no key column
        (KeyBatch(("state",), [["CA"]], ("text",)), KeyBatch(("v",), [[1]], ("bigint",)), None),
        # a pin on the set's column
        (KeyBatch(("state",), [["CA"]], ("text",)), _runs(1), {"run_id": 1}),
        # a set of two columns
        (KeyBatch(("state",), [["CA"]], ("text",)), KeyBatch(("run_id", "geo_id"), [[1], [0]]), None),
    ],
)
def test_a_read_past_its_key_is_refused(prefix: KeyBatch, among: KeyBatch | None, pins: dict[str, Any] | None) -> None:
    """Flips if a read the key does not bound (a prefix not leading, a filter on no later key column) is sent."""
    with pytest.raises(ValueError, match=_TABLE):
        read_prefix_pages_arrow(
            object(), _TABLE, key=_KEY, prefix=prefix, types=_TYPES, page_size=10, among=among, pins=pins
        )
