"""the SQLite store keeps the filtered contracts (``tests/filtered_contract.py``), and pages a filtered read."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from packages.core.tests.filtered_contract import (
    FILTERED_SCHEMAS,
    NOTES,
    FilteredDeleteContract,
    FilteredDeletePages,
    FilteredReadContract,
)
from threetears.core.backends import SqliteL3Backend, l3_store
from threetears.core.backends.protocol import NearestReadingStore
from threetears.core.backends.row_filter import RowFilter


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[SqliteL3Backend]:
    """an open store over a fresh file, holding the contract's tables."""
    async with l3_store(f"sqlite:///{tmp_path / 'state.sqlite'}") as opened:
        assert isinstance(opened, SqliteL3Backend)
        for schema in FILTERED_SCHEMAS:
            opened.register_schema(schema.name, schema)
        yield opened


class TestTheSqliteStoreReadsByAFilter(FilteredReadContract):
    """the filtered read, on SQLite."""


class TestTheSqliteStoreDeletesByAFilter(FilteredDeleteContract):
    """the filtered delete, on SQLite."""


class TestTheSqliteStoreHoldsAPageOfWhatItDeletes(FilteredDeletePages):
    """the filtered delete's pages, on SQLite: a thousand keys a read."""

    page = 1000


class TestAReadOfMoreRowsThanAPage:
    async def test_every_row_is_read_and_a_limit_stops_it(self, store: SqliteL3Backend) -> None:
        # the store reads a thousand rows a statement, so these reads are three pages and more
        blank = dict.fromkeys(column.name for column in NOTES.columns)
        rows = [{**blank, "id": f"k{n:04d}", "region": "north" if n % 2 else "south", "score": n} for n in range(2500)]
        await store.upsert_many(NOTES.name, rows, max_rows=500, max_bytes=1_000_000)
        odd = RowFilter(equals={"region": "north"}, not_null=["score"])
        read = await store.fetch_where(NOTES.name, odd, columns=["score"])
        assert [row["score"] for row in read] == list(range(1, 2500, 2))
        limited = await store.fetch_where(NOTES.name, RowFilter(), columns=["id"], limit=2100)
        assert [row["id"] for row in limited] == [f"k{n:04d}" for n in range(2100)]


class TestADeleteOfMoreRowsThanAPage:
    async def test_every_named_row_is_deleted_and_no_other(self, store: SqliteL3Backend) -> None:
        # the store deletes a thousand rows a page, so this delete is two pages and part of a third
        blank = dict.fromkeys(column.name for column in NOTES.columns)
        rows = [{**blank, "id": f"k{n:04d}", "region": "north" if n % 5 else "south", "score": n} for n in range(2600)]
        await store.upsert_many(NOTES.name, rows, max_rows=500, max_bytes=1_000_000)
        assert await store.delete_where(NOTES.name, RowFilter(equals={"region": "north"})) == 2080
        left = await store.fetch_where(NOTES.name, RowFilter(), columns=["score"])
        assert [row["score"] for row in left] == list(range(0, 2600, 5))


def test_the_sqlite_store_claims_no_nearest_vector_read(store: SqliteL3Backend) -> None:
    # SQLite has no vector search, so the store does not offer one a caller could mistake for an answer
    assert not isinstance(store, NearestReadingStore)
