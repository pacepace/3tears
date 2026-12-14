"""the DuckDB cache's slow paths are counted (:func:`threetears.observe.slow_path`): a column stored value by value,
a decimal or instant cast Arrow refused, a bound list Arrow could not type, keys unnested as lists. The fast path of
each leaves its count where it was."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal

import duckdb
import pyarrow as pa  # type: ignore[import-untyped]
import pytest
from prometheus_client import REGISTRY
from sqlalchemy import Column, DateTime, Integer, MetaData, Numeric, String, Table

from threetears.core.cache.duckdb import DuckDBBackend
from threetears.core.cache.duckdb_binds import KEYS, run_joined

_SITES = ("duckdb.column_by_value", "duckdb.decimals_by_value", "duckdb.instants_by_value")


def _slow(site: str) -> int:
    """the times ``site`` took its slow path in this process (``threetears_slow_path_total``)."""
    return int(REGISTRY.get_sample_value("threetears_slow_path_total", {"site": site}) or 0)


def _counts(*sites: str) -> list[int]:
    return [_slow(site) for site in sites]


@pytest.fixture
def backend() -> Iterator[DuckDBBackend]:
    metadata = MetaData()
    Table(
        "t",
        metadata,
        Column("k", String, primary_key=True),
        Column("share", Numeric(12, 4)),
        Column("at", DateTime(timezone=True)),
        Column("n", Integer),
    )
    store = DuckDBBackend()
    store.initialize(metadata)
    try:
        yield store
    finally:
        store.reset()


def test_columns_in_their_stored_form_count_no_slow_path(backend: DuckDBBackend) -> None:
    before = _counts(*_SITES)
    at = pa.array([datetime(2026, 11, 4, tzinfo=UTC)] * 2)
    backend.storage_arrow("t", pa.table({"k": ["a", "b"], "share": ["1.25", "2.5"], "at": at, "n": [1, 2]}), "k")
    assert _counts(*_SITES) == before


def test_a_decimal_arrow_will_not_cast_is_counted_and_stored_value_by_value(backend: DuckDBBackend) -> None:
    by_value, decimals, _ = _counts(*_SITES)
    backend.storage_arrow("t", pa.table({"k": ["a"], "share": ["1.23456"]}), "k")
    assert _counts(*_SITES)[:2] == [by_value + 1, decimals + 1]


def test_an_instant_arrow_will_not_cast_is_counted_and_stored_value_by_value(backend: DuckDBBackend) -> None:
    by_value, _, instants = _counts(*_SITES)
    backend.storage_arrow("t", pa.table({"k": ["a"], "at": ["not an instant"]}), "k")
    after = _counts(*_SITES)
    assert (after[0], after[2]) == (by_value + 1, instants + 1)


def _joined(columns: list[list[object]]) -> int:
    conn = duckdb.connect()
    try:
        return int(run_joined(conn, f"SELECT count(*) FROM ({KEYS})", columns, lambda result: result.fetchone()[0]))
    finally:
        conn.close()


def test_keys_arrow_types_are_joined_uncounted_and_others_unnested_counted() -> None:
    sites = ("duckdb_binds.values_by_value", "duckdb_binds.keys_unnested")
    untyped, unnested = _counts(*sites)
    assert _joined([[1, 2, 3]]) == 3
    assert _counts(*sites) == [untyped, unnested]
    # a decimal key: Arrow types it, not as DuckDB binds it
    assert _joined([[Decimal("1"), Decimal("2")]]) == 2
    assert _counts(*sites) == [untyped, unnested + 1]
    # an integer past 64 bits: Arrow cannot type the list at all
    assert _joined([[2**70, 1]]) == 2
    assert _counts(*sites) == [untyped + 1, unnested + 2]


def _rows_carried(site: str) -> int:
    """the rows ``site``'s slow path carried in this process (``threetears_slow_path_rows_total``)."""
    return int(REGISTRY.get_sample_value("threetears_slow_path_rows_total", {"site": site}) or 0)


def test_rows_that_type_as_one_arrow_table_are_inserted_uncounted_and_mixed_kinds_bound_counted(
    backend: DuckDBBackend,
) -> None:
    """Flips if a bulk write whose values are not one Arrow table (an integer column given 1 and "2") is bound
    through ``unnest(?)`` value by value without counting it (``duckdb.values_bound``), or one that is gets counted."""
    site = "duckdb.values_bound"
    times, rows = _slow(site), _rows_carried(site)
    backend.upsert_many("t", [{"k": "a", "n": 1}, {"k": "b", "n": 2}], "k")
    assert (_slow(site), _rows_carried(site)) == (times, rows)
    backend.upsert_many("t", [{"k": "a", "n": 1}, {"k": "b", "n": "2"}], "k")
    assert (_slow(site), _rows_carried(site)) == (times + 1, rows + 2)
