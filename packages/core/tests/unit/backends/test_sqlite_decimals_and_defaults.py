"""the SQLite store compares a decimal as the number it is, and keeps a default as it keeps a written value.

A ``NUMERIC`` is kept as its exact decimal text; its column's collation makes every comparison and order of it the
number's, as Postgres's: a newest-first read, a filter, ``min`` and ``max``, its key. A ``server_default`` is read as
Postgres reads it for the column's type and kept in the store's own form of that type, so a row the default fills
reads back, and compares, as one written with the value.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import asyncpg
import pytest

from threetears.core.backends import SqliteL3Backend
from threetears.core.backends.row_filter import RowFilter
from threetears.core.backends.sqlite_file import SqliteStoreFormatError, register_decimal_collation
from threetears.core.collections.schema_backed import (
    BOOL_TYPE,
    DATE_TYPE,
    DATETIMETZ_TYPE,
    NUMERIC_TYPE,
    STRING_LIST_TYPE,
    STRING_TYPE,
    UUID_TYPE,
    Column,
    Index,
    TableSchema,
)
from threetears.core.testing.l1_tables import TEST_L1_TABLE


def _priced(*extra: Column, precision: int = 12, scale: int = 2, key: str = STRING_TYPE) -> TableSchema:
    return TableSchema(
        name="priced",
        primary_key="id",
        columns=[
            Column("id", key) if key != NUMERIC_TYPE else Column("id", NUMERIC_TYPE, precision=precision, scale=scale),
            Column("amount", NUMERIC_TYPE, nullable=True, precision=precision, scale=scale),
            *extra,
        ],
        l1_eviction=TEST_L1_TABLE,
    )


def _things(*extra: Column) -> TableSchema:
    return TableSchema(
        name="things",
        primary_key="id",
        columns=[Column("id", STRING_TYPE), *extra],
        l1_eviction=TEST_L1_TABLE,
    )


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[SqliteL3Backend]:
    async with SqliteL3Backend(tmp_path / "state.sqlite") as opened:
        yield opened


class TestADecimalComparesAsItsNumber:
    async def test_max_and_min_are_by_value(self, store: SqliteL3Backend) -> None:
        """Flips if min/max compare the decimal text: max('9.00', '100.00') is '9.00' as text."""
        store.register_schema("priced", _priced())
        for key, amount in (("a", "9.00"), ("b", "100.00"), ("c", "-2.50"), ("d", "10.00")):
            await store.upsert("priced", {"id": key, "amount": Decimal(amount)})
        row = await store.fetchrow('SELECT max("amount") AS top, min("amount") AS bottom FROM "priced"')
        assert row is not None
        assert (Decimal(row["top"]), Decimal(row["bottom"])) == (Decimal("100.00"), Decimal("-2.50"))

    async def test_two_decimals_a_float_cannot_tell_apart_are_ordered_and_found_apart(
        self, store: SqliteL3Backend
    ) -> None:
        """Flips if the order or the comparison goes through a float, which holds about 16 digits."""
        store.register_schema("priced", _priced(precision=40, scale=20))
        low, high = Decimal("1.00000000000000000001"), Decimal("1.00000000000000000002")
        await store.upsert("priced", {"id": "low", "amount": low})
        await store.upsert("priced", {"id": "high", "amount": high})
        newest = await store.fetch_where("priced", RowFilter(), columns=["id"], newest_by="amount", limit=2)
        assert [row["id"] for row in newest] == ["high", "low"]
        found = await store.fetch_where("priced", RowFilter(equals={"amount": low}), columns=["id"])
        assert [row["id"] for row in found] == ["low"]

    async def test_nan_is_above_every_number_and_equals_itself(self, store: SqliteL3Backend) -> None:
        store.register_schema("priced", _priced())
        for key, amount in (("a", "5.00"), ("b", "NaN"), ("c", "500.00")):
            await store.upsert("priced", {"id": key, "amount": Decimal(amount)})
        newest = await store.fetch_where("priced", RowFilter(), columns=["id"], newest_by="amount", limit=3)
        assert [row["id"] for row in newest] == ["b", "c", "a"]
        nan = await store.fetch_where("priced", RowFilter(equals={"amount": Decimal("NaN")}), columns=["id"])
        assert [row["id"] for row in nan] == ["b"]

    async def test_a_decimal_key_is_read_in_the_number_s_order_and_one_value_is_one_key(
        self, store: SqliteL3Backend
    ) -> None:
        """Flips if a decimal key is ordered as text, or 1.5 and 1.50 are two keys (Postgres holds them as one)."""
        store.register_schema("priced", _priced(key=NUMERIC_TYPE))
        for key in ("9.00", "100.00", "10.00", "-1.00"):
            await store.upsert("priced", {"id": Decimal(key), "amount": None})
        scanned = await store.scan("priced")
        assert [row["id"] for row in scanned] == [Decimal(k) for k in ("-1.00", "9.00", "10.00", "100.00")]
        first = await store.fetch_where("priced", RowFilter(), columns=["id"], limit=2)
        assert [row["id"] for row in first] == [Decimal("-1.00"), Decimal("9.00")]
        await store.upsert("priced", {"id": Decimal("9"), "amount": Decimal("1.00")})
        assert len(await store.scan("priced")) == 4
        one = await store.fetch_one("priced", {"id": Decimal("9.0")})
        assert one is not None and one["amount"] == Decimal("1.00")

    async def test_a_unique_index_over_a_decimal_holds_one_value_once(self, store: SqliteL3Backend) -> None:
        schema = TableSchema(
            name="priced",
            primary_key="id",
            columns=[
                Column("id", STRING_TYPE),
                Column("amount", NUMERIC_TYPE, nullable=True, precision=12, scale=2),
            ],
            indexes=(Index("priced_amount_key", "amount", unique=True, nulls_not_distinct=True),),
            l1_eviction=TEST_L1_TABLE,
        )
        store.register_schema("priced", schema)
        await store.upsert("priced", {"id": "a", "amount": Decimal("1.50")})
        with pytest.raises(asyncpg.UniqueViolationError):
            await store.upsert("priced", {"id": "b", "amount": Decimal("1.5")})

    async def test_a_stored_decimal_column_without_the_collation_is_refused_as_a_change_to_migrate(
        self, tmp_path: Path
    ) -> None:
        """Flips if a table that compares its decimal as text is taken as it is, so its reads order wrongly."""
        path = tmp_path / "state.sqlite"
        async with SqliteL3Backend(path) as first:
            first.register_schema("priced", _things())
        conn = sqlite3.connect(path)
        conn.execute('ALTER TABLE "priced" ADD COLUMN "amount" tt3_decimal TEXT')
        conn.commit()
        conn.close()
        declared = TableSchema(
            name="priced",
            primary_key="id",
            columns=[Column("id", STRING_TYPE), Column("amount", NUMERIC_TYPE, nullable=True, precision=12, scale=2)],
            l1_eviction=TEST_L1_TABLE,
        )
        async with SqliteL3Backend(path) as second:
            with pytest.raises(SqliteStoreFormatError, match=r"tt3_decimal collation.*\['amount'\]"):
                second.register_schema("priced", declared)

    async def test_a_decimal_column_added_to_a_stored_table_takes_the_collation(self, tmp_path: Path) -> None:
        path = tmp_path / "state.sqlite"
        async with SqliteL3Backend(path) as first:
            first.register_schema("priced", _things())
        declared = TableSchema(
            name="priced",
            primary_key="id",
            columns=[Column("id", STRING_TYPE), Column("amount", NUMERIC_TYPE, nullable=True, precision=12, scale=2)],
            l1_eviction=TEST_L1_TABLE,
        )
        async with SqliteL3Backend(path) as second:
            second.register_schema("priced", declared)
            for key, amount in (("a", "9.00"), ("b", "100.00")):
                await second.upsert("priced", {"id": key, "amount": Decimal(amount)})
            newest = await second.fetch_where("priced", RowFilter(), columns=["id"], newest_by="amount", limit=2)
            assert [row["id"] for row in newest] == ["b", "a"]
        async with SqliteL3Backend(path) as third:
            third.register_schema("priced", declared)


class TestAnotherConnectionComparesADecimalOnceItRegistersTheCollation:
    """the file needs ``tt3_decimal`` to compare a NUMERIC column; :func:`register_decimal_collation` gives it to a
    connection the store did not open, as a script that inspects or migrates the file opens one."""

    async def test_a_bare_connection_is_refused_and_a_registered_one_compares_by_value(self, tmp_path: Path) -> None:
        """Flips if the helper registers nothing, or registers an order other than the store's."""
        path = tmp_path / "state.sqlite"
        async with SqliteL3Backend(path) as written:
            written.register_schema("priced", _priced())
            for key, amount in (("a", "9.00"), ("b", "100.00"), ("c", "1.50")):
                await written.upsert("priced", {"id": key, "amount": Decimal(amount)})
        bare = sqlite3.connect(path)
        try:
            with pytest.raises(sqlite3.OperationalError, match="no such collation sequence: tt3_decimal"):
                bare.execute('SELECT "id" FROM "priced" ORDER BY "amount"').fetchall()
        finally:
            bare.close()
        conn = sqlite3.connect(path)
        try:
            register_decimal_collation(conn)
            ordered = conn.execute('SELECT "id" FROM "priced" ORDER BY "amount"').fetchall()
            found = conn.execute('SELECT "id" FROM "priced" WHERE "amount" = ?', ("1.5",)).fetchall()
        finally:
            conn.close()
        assert [row[0] for row in ordered] == ["c", "a", "b"]
        assert found == [("c",)]

    async def test_the_documented_migration_of_a_table_made_before_the_collation_is_taken(self, tmp_path: Path) -> None:
        """the refusal's instruction is one an operator can carry out: core-sqlite.md's "Migrating a file", step by
        step, over a table whose NUMERIC key the store made without the collation.

        Flips if the refusal stops naming the helper, or the helper registers nothing (the copy into the rebuilt
        table's key is then refused).
        """
        path = tmp_path / "state.sqlite"
        async with SqliteL3Backend(path):
            pass
        old = sqlite3.connect(path, isolation_level=None)
        old.execute(
            'CREATE TABLE "priced" ("id" tt3_decimal TEXT NOT NULL, "amount" tt3_decimal TEXT, PRIMARY KEY ("id"))'
        )
        old.executemany('INSERT INTO "priced" VALUES (?, ?)', [("9.00", "1.00"), ("100.00", None), ("-1.00", "2")])
        old.close()
        declared = _priced(key=NUMERIC_TYPE)
        async with SqliteL3Backend(path) as refusing:
            with pytest.raises(SqliteStoreFormatError, match=r"register_decimal_collation\(conn\)"):
                refusing.register_schema("priced", declared)

        conn = sqlite3.connect(path, isolation_level=None)
        register_decimal_collation(conn)
        (made,) = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'priced'").fetchone()
        conn.execute("BEGIN")
        conn.execute('ALTER TABLE "priced" RENAME TO "priced_old"')
        conn.execute(made.replace("tt3_decimal TEXT", "tt3_decimal TEXT COLLATE tt3_decimal"))
        conn.execute('INSERT INTO "priced" SELECT * FROM "priced_old"')
        conn.execute('DROP TABLE "priced_old"')
        conn.execute("COMMIT")
        conn.close()

        async with SqliteL3Backend(path) as migrated:
            migrated.register_schema("priced", declared)
            scanned = await migrated.scan("priced")
            assert [row["id"] for row in scanned] == [Decimal("-1.00"), Decimal("9.00"), Decimal("100.00")]
            one = await migrated.fetch_one("priced", {"id": Decimal("9")})
            assert one is not None and one["amount"] == Decimal("1.00")


async def _added(tmp_path: Path, column: Column) -> dict[str, object]:
    """the stored row ``a`` once ``column`` is added to its table, its default filling it."""
    path = tmp_path / "state.sqlite"
    async with SqliteL3Backend(path) as first:
        first.register_schema("things", _things())
        await first.upsert("things", {"id": "a"})
    async with SqliteL3Backend(path) as second:
        second.register_schema("things", _things(column))
        row = await second.fetch_one("things", {"id": "a"})
    assert row is not None
    return row


class TestADefaultIsKeptAsTheStoreKeepsItsType:
    async def test_an_empty_string_list_default_reads_the_empty_list(self, tmp_path: Path) -> None:
        row = await _added(tmp_path, Column("tags", STRING_LIST_TYPE, server_default="'{}'::text[]"))
        assert row["tags"] == []

    async def test_a_date_default_reads_the_date(self, tmp_path: Path) -> None:
        row = await _added(tmp_path, Column("due", DATE_TYPE, server_default="'2026-11-03'::date"))
        assert row["due"] == date(2026, 11, 3)

    @pytest.mark.parametrize(("written", "held"), [("'t'", True), ("'off'", False), ("'1'::boolean", True)])
    async def test_a_boolean_default_postgres_reads_reads_the_boolean(
        self, tmp_path: Path, written: str, held: bool
    ) -> None:
        """Flips if a quoted boolean is kept as its text, which the store's boolean reader cannot read."""
        row = await _added(tmp_path, Column("flag", BOOL_TYPE, server_default=written))
        assert row["flag"] is held

    async def test_a_uuid_default_is_found_by_the_uuid(self, tmp_path: Path) -> None:
        """Flips if the default is kept as written (upper case, no hyphens): a filter binds the canonical text."""
        written = "'0123456789ABCDEF0123456789ABCDEF'::uuid"
        path = tmp_path / "state.sqlite"
        async with SqliteL3Backend(path) as first:
            first.register_schema("things", _things())
            await first.upsert("things", {"id": "a"})
        async with SqliteL3Backend(path) as second:
            second.register_schema("things", _things(Column("owner", UUID_TYPE, server_default=written)))
            owner = uuid.UUID("0123456789abcdef0123456789abcdef")
            found = await second.fetch_where("things", RowFilter(equals={"owner": owner}), columns=["id"])
            assert [row["id"] for row in found] == ["a"]

    async def test_an_instant_default_is_kept_as_the_instant(self, tmp_path: Path) -> None:
        """Flips if the default is kept as Postgres's text of it, which neither reads nor compares as the instant."""
        path = tmp_path / "state.sqlite"
        async with SqliteL3Backend(path) as first:
            first.register_schema("things", _things())
            await first.upsert("things", {"id": "a"})
        seen = Column("seen", DATETIMETZ_TYPE, server_default="'2026-01-02 03:04:05+00'")
        async with SqliteL3Backend(path) as second:
            second.register_schema("things", _things(seen))
            row = await second.fetch_one("things", {"id": "a"})
            assert row is not None and row["seen"] == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
            instant = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
            later = RowFilter(older_than={"seen": instant + timedelta(microseconds=1)})
            assert [row["id"] for row in await second.fetch_where("things", later, columns=["id"])] == ["a"]
            same = RowFilter(older_than={"seen": instant})
            assert await second.fetch_where("things", same, columns=["id"]) == []

    async def test_a_null_default_is_taken(self, store: SqliteL3Backend) -> None:
        store.register_schema("things", _things(Column("note", STRING_TYPE, nullable=True, server_default="NULL")))
        await store.upsert("things", {"id": "a", "note": None})
        assert await store.fetch_one("things", {"id": "a"}) == {"id": "a", "note": None}

    async def test_a_default_that_is_no_value_of_its_type_is_refused_naming_it(self, store: SqliteL3Backend) -> None:
        with pytest.raises(SqliteStoreFormatError, match="'maybe'"):
            store.register_schema("things", _things(Column("flag", BOOL_TYPE, server_default="'maybe'")))
