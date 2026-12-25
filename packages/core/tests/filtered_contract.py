"""the filtered contracts a store claims (``threetears.core.backends.protocol``), run against each store unchanged.

:class:`FilteredReadContract` is :class:`~threetears.core.backends.protocol.FilteredReadingStore`: the rows a
:class:`~threetears.core.backends.row_filter.RowFilter` names. :class:`FilteredDeleteContract` is
:class:`~threetears.core.backends.protocol.FilterDeletingStore`: those rows deleted. Both have the same answers on
the Postgres store
(``tests/integration/test_sql_filtered_contract.py``), the SQLite store
(``tests/unit/backends/test_sqlite_filtered_contract.py``) and the BigQuery store
(``tests/live/test_bigquery_filtered_contract_live.py``). A store's own test subclasses it and gives it a ``store``
fixture: an open store holding :data:`FILTERED_SCHEMAS`, each table empty. An answer the stores differ on is a
failure of one of them, never a branch here.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from threetears.core.backends.protocol import FilterDeletingStore, FilteredReadingStore, NearestReadingStore
from threetears.core.backends.row_filter import Membership, RowFilter
from threetears.core.collections.schema_backed import (
    DATE_TYPE,
    DATETIMETZ_TYPE,
    INT_TYPE,
    NUMERIC_TYPE,
    STRING_TYPE,
    VECTOR_TYPE,
    Column,
    ForeignKeyDef,
    Index,
    TableSchema,
)
from threetears.core.testing.l1_tables import TEST_L1_TABLE

NOTES = TableSchema(
    name="flt_notes",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("region", STRING_TYPE),
        Column("kind", STRING_TYPE, nullable=True),
        Column("owner_id", STRING_TYPE, nullable=True),
        Column("score", INT_TYPE, nullable=True),
        Column("seen_at", DATETIMETZ_TYPE, nullable=True),
        Column("title", STRING_TYPE, nullable=True),
        Column("date_due", DATE_TYPE, nullable=True),
        Column("amount", NUMERIC_TYPE, nullable=True, precision=12, scale=2),
    ],
    indexes=(
        Index("flt_notes_region", "region", "id"),
        # led by kind, then a column no row is without, then the key: a read pinning kind could page on it
        Index("flt_notes_kind_region", "kind", "region", "id"),
        # led by title, then a column a row may hold no value in: no read may page on it
        Index("flt_notes_title_owner", "title", "owner_id", "id"),
    ),
    l1_eviction=TEST_L1_TABLE,
)
OWNERS = TableSchema(
    name="flt_owners",
    primary_key="owner_id",
    columns=[Column("owner_id", STRING_TYPE), Column("rank", STRING_TYPE, nullable=True)],
    l1_eviction=TEST_L1_TABLE,
)
#: a table keyed by two columns: a read that pins the second and names the first by membership walks the key
TALLIES = TableSchema(
    name="flt_tallies",
    primary_key=("id", "kind"),
    columns=[Column("id", STRING_TYPE), Column("kind", STRING_TYPE), Column("count", INT_TYPE, nullable=True)],
    l1_eviction=TEST_L1_TABLE,
)

POINTS = TableSchema(
    name="flt_points",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("region", STRING_TYPE),
        Column("owner_id", STRING_TYPE, nullable=True),
        Column("place", VECTOR_TYPE, nullable=True, vector_dim=3),
        Column("spare", VECTOR_TYPE, nullable=True, vector_dim=3),
    ],
    indexes=(
        Index("flt_points_region", "region", "id"),
        Index("flt_points_place", "place", using="hnsw", ops={"place": "vector_cosine_ops"}),
    ),
    l1_eviction=TEST_L1_TABLE,
)

#: a table whose rows name a parent in it: a delete by a membership in the table it deletes from
NODES = TableSchema(
    name="flt_nodes",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("kind", STRING_TYPE, nullable=True),
        Column("parent_id", STRING_TYPE, nullable=True),
    ],
    l1_eviction=TEST_L1_TABLE,
)

#: a table whose rows another table's rows reference, and that one, whose rows go when the row they reference does
#: (on a store that keeps foreign keys: Postgres): a delete by a membership in a table the delete changes
HOLDERS = TableSchema(
    name="flt_holders",
    primary_key="id",
    columns=[Column("id", STRING_TYPE), Column("owner_id", STRING_TYPE, nullable=True)],
    l1_eviction=TEST_L1_TABLE,
)
HELD = TableSchema(
    name="flt_held",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("holder_id", STRING_TYPE),
        Column("owner_id", STRING_TYPE, nullable=True),
    ],
    foreign_keys=(ForeignKeyDef(("holder_id",), HOLDERS.name, ("id",), on_delete="CASCADE"),),
    l1_eviction=TEST_L1_TABLE,
)

#: every table the read and delete contracts write, registered by the ``store`` fixture over empty tables, each after
#: the tables it references
FILTERED_SCHEMAS: tuple[TableSchema, ...] = (NOTES, OWNERS, TALLIES, NODES, HOLDERS, HELD)
#: every table the nearest-vector contract writes: a store that claims it registers these too
NEAREST_SCHEMAS: tuple[TableSchema, ...] = (POINTS, OWNERS)

_T0 = datetime(2026, 11, 25, 9, 30, tzinfo=UTC)
_D0 = date(2026, 11, 3)


def _note(key: str, **held: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": key,
        "region": "north",
        "kind": None,
        "owner_id": None,
        "score": None,
        "seen_at": None,
        "title": None,
        "date_due": None,
        "amount": None,
    }
    row.update(held)
    return row


#: more rows than a statement of any store answers, so a read or delete of them is several pages
_PAGES_OF_ROWS = 2500


#: the rows every case reads, in key order
_NOTES: tuple[dict[str, Any], ...] = (
    _note("a", kind="memo", owner_id="o1", score=1, seen_at=_T0, title="Alpha plan", date_due=_D0),
    _note(
        "b",
        kind="memo",
        owner_id="o2",
        score=2,
        seen_at=_T0 + timedelta(days=1),
        title="alpha notes",
        date_due=_D0 + timedelta(days=1),
    ),
    _note("c", kind="draft", owner_id="o1", score=3, seen_at=_T0 + timedelta(days=2), title="50% done", date_due=_D0),
    _note("d", region="south", kind="draft", owner_id="o3", score=None, seen_at=None, title="a*b [x]?"),
    _note(
        "e",
        region="south",
        kind=None,
        owner_id=None,
        score=5,
        seen_at=_T0 + timedelta(days=4),
        title=None,
        date_due=_D0 + timedelta(days=7),
    ),
)
#: the two-column-keyed rows, in key order
_TALLIES: tuple[dict[str, Any], ...] = (
    {"id": "a", "kind": "seen", "count": 1},
    {"id": "a", "kind": "sent", "count": 2},
    {"id": "b", "kind": "seen", "count": 3},
    {"id": "c", "kind": "seen", "count": 4},
    {"id": "c", "kind": "sent", "count": 5},
)
_OWNERS: tuple[dict[str, Any], ...] = (
    {"owner_id": "o1", "rank": "high"},
    {"owner_id": "o2", "rank": "low"},
    {"owner_id": "o3", "rank": "high"},
)


class _HeldNotes:
    """the contract's rows in a store, and the keys a filter reads of them."""

    @pytest.fixture
    async def notes(self, store: Any) -> Any:
        """the store, holding the contract's rows."""
        await store.upsert_many(NOTES.name, list(_NOTES), max_rows=100, max_bytes=1_000_000)
        await store.upsert_many(OWNERS.name, list(_OWNERS), max_rows=100, max_bytes=1_000_000)
        await store.upsert_many(TALLIES.name, list(_TALLIES), max_rows=100, max_bytes=1_000_000)
        return store

    async def _tallies(self, store: Any, where: RowFilter, **options: Any) -> list[tuple[str, str]]:
        rows = await store.fetch_where(TALLIES.name, where, columns=["id", "kind"], **options)
        return [(row["id"], row["kind"]) for row in rows]

    async def _ids(self, store: Any, where: RowFilter, **options: Any) -> list[str]:
        return [row["id"] for row in await store.fetch_where(NOTES.name, where, columns=["id"], **options)]


class FilteredReadContract(_HeldNotes):
    """what ``fetch_where`` answers; a subclass supplies the ``store`` fixture."""

    def test_the_store_claims_the_protocol(self, store: Any) -> None:
        assert isinstance(store, FilteredReadingStore)

    async def test_a_filter_with_no_condition_reads_every_row_whole_in_key_order(self, notes: Any) -> None:
        assert await notes.fetch_where(NOTES.name, RowFilter()) == list(_NOTES)

    async def test_a_table_holding_nothing_reads_as_no_rows(self, store: Any) -> None:
        assert await store.fetch_where(NOTES.name, RowFilter(equals={"region": "north"})) == []

    async def test_equals_reads_the_rows_holding_the_value(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(equals={"region": "north", "kind": "memo"})) == ["a", "b"]

    async def test_equals_none_reads_the_rows_holding_no_value(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(equals={"kind": None})) == ["e"]

    async def test_among_reads_the_rows_holding_one_of_the_values(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(among={"score": [1, 3, 99]})) == ["a", "c"]
        assert await self._ids(notes, RowFilter(among={"owner_id": ["o2", "o3"]})) == ["b", "d"]

    async def test_among_no_values_reads_no_row(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(among={"owner_id": []})) == []

    async def test_among_instants_reads_the_rows_seen_at_one_of_them(self, notes: Any) -> None:
        where = RowFilter(among={"seen_at": [_T0, _T0 + timedelta(days=4)]})
        assert await self._ids(notes, where) == ["a", "e"]

    async def test_equals_a_date_reads_the_rows_due_that_day(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(equals={"date_due": _D0})) == ["a", "c"]

    async def test_among_dates_reads_the_rows_due_one_of_those_days(self, notes: Any) -> None:
        where = RowFilter(among={"date_due": [_D0 + timedelta(days=1), _D0 + timedelta(days=7)]})
        assert await self._ids(notes, where) == ["b", "e"]

    async def test_not_among_dates_leaves_out_those_days_and_the_rows_with_no_day(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(not_among={"date_due": [_D0]})) == ["b", "e"]

    async def test_a_date_reads_back_a_date(self, notes: Any) -> None:
        rows = await notes.fetch_where(NOTES.name, RowFilter(equals={"id": "a"}), columns=["id", "date_due"])
        assert rows == [{"id": "a", "date_due": _D0}]
        assert type(rows[0]["date_due"]) is date

    async def test_not_among_leaves_out_the_values_and_the_rows_holding_none(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(not_among={"kind": ["memo"]})) == ["c", "d"]

    async def test_not_among_no_values_leaves_out_only_the_rows_holding_none(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(not_among={"kind": []})) == ["a", "b", "c", "d"]

    async def test_among_none_reads_the_rows_holding_no_value_beside_those_holding_a_value_named(
        self, notes: Any
    ) -> None:
        """Flips if a None among the values is dropped, or makes the filter match no row."""
        assert await self._ids(notes, RowFilter(among={"kind": ["memo", None]})) == ["a", "b", "e"]
        assert await self._ids(notes, RowFilter(among={"kind": [None]})) == ["e"]

    async def test_not_among_none_leaves_out_the_values_and_the_rows_holding_none(self, notes: Any) -> None:
        """Flips if a None among the values makes the filter match no row (NOT IN over a null is never true)."""
        assert await self._ids(notes, RowFilter(not_among={"kind": ["memo", None]})) == ["c", "d"]
        assert await self._ids(notes, RowFilter(not_among={"kind": [None]})) == ["a", "b", "c", "d"]

    async def test_not_null_reads_the_rows_holding_a_value(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(not_null=["score", "kind"])) == ["a", "b", "c"]

    async def test_a_pattern_matches_by_case(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(like_any={"title": ["Alpha%"]})) == ["a"]
        assert await self._ids(notes, RowFilter(like_any={"title": ["alpha%"]})) == ["b"]

    async def test_patterns_are_alternatives_and_an_underscore_is_one_character(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(like_any={"title": ["%plan", "_lpha notes"]})) == ["a", "b"]

    async def test_a_pattern_reads_its_other_characters_as_themselves(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(like_any={"title": ["a*b [x]?"]})) == ["d"]
        assert await self._ids(notes, RowFilter(like_any={"title": ["a*%"]})) == ["d"]
        assert await self._ids(notes, RowFilter(like_any={"title": ["a?%", "[a]%"]})) == []

    async def test_no_patterns_read_no_row(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(like_any={"title": []})) == []

    async def test_older_than_reads_the_rows_before_the_instant_and_those_never_seen(self, notes: Any) -> None:
        where = RowFilter(older_than={"seen_at": _T0 + timedelta(days=1)})
        assert await self._ids(notes, where) == ["a", "d"]

    async def test_within_reads_the_rows_whose_value_the_other_table_holds(self, notes: Any) -> None:
        high = RowFilter(within=[Membership("owner_id", OWNERS.name, "owner_id", {"rank": "high"})])
        assert await self._ids(notes, high) == ["a", "c", "d"]
        anyone = RowFilter(within=[Membership("owner_id", OWNERS.name, "owner_id")])
        assert await self._ids(notes, anyone) == ["a", "b", "c", "d"]

    async def test_every_condition_given_must_hold(self, notes: Any) -> None:
        where = RowFilter(
            equals={"region": "north"},
            among={"kind": ["memo", "draft"]},
            not_among={"owner_id": ["o2"]},
            not_null=["score"],
            like_any={"title": ["%a%"]},
            older_than={"seen_at": _T0 + timedelta(days=1)},
            within=[Membership("owner_id", OWNERS.name, "owner_id", {"rank": "high"})],
        )
        assert await self._ids(notes, where) == ["a"]

    async def test_a_read_answers_the_columns_asked_for_and_no_other(self, notes: Any) -> None:
        rows = await notes.fetch_where(NOTES.name, RowFilter(equals={"region": "south"}), columns=["score", "kind"])
        assert rows == [{"score": None, "kind": "draft"}, {"score": 5, "kind": None}]

    async def test_a_limit_stops_the_read_in_key_order(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(), limit=2) == ["a", "b"]
        assert await self._ids(notes, RowFilter(equals={"region": "south"}), limit=10) == ["d", "e"]

    async def test_newest_first_reads_the_latest_rows_and_a_row_with_no_value_last(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(), newest_by="seen_at", limit=2) == ["e", "c"]
        assert await self._ids(notes, RowFilter(), newest_by="seen_at", limit=10) == ["e", "c", "b", "a", "d"]

    async def test_a_limit_reads_the_first_rows_by_the_key_whatever_index_the_filter_leads(self, notes: Any) -> None:
        """Flips if a limited read takes the first rows of the index its filter leads (here kind, then region),
        which is not the key order every store answers by."""
        await notes.upsert(NOTES.name, _note("f", kind="letter", region="south"))
        await notes.upsert(NOTES.name, _note("g", kind="letter", region="north"))
        assert await self._ids(notes, RowFilter(equals={"kind": "letter"}), limit=1) == ["f"]
        assert await self._ids(notes, RowFilter(equals={"kind": "letter"}), limit=2) == ["f", "g"]

    async def test_a_read_of_many_pages_keeps_every_row_an_index_column_holds_no_value_in(self, store: Any) -> None:
        """Flips if a read pinning the lead of an index with a nullable column pages on that index: the cursor
        past a row compares its null, which is never true, and every row after it is lost."""
        rows = [
            _note(f"k{n:04d}", title="bulk", owner_id=None if n % 5 < 3 else f"o{n % 7}") for n in range(_PAGES_OF_ROWS)
        ]
        await store.upsert_many(NOTES.name, rows, max_rows=500, max_bytes=5_000_000)
        expected = [row["id"] for row in rows]
        assert await self._ids(store, RowFilter(equals={"title": "bulk"})) == expected
        scanned = await store.scan(NOTES.name, {"title": "bulk"})
        assert sorted(row["id"] for row in scanned) == expected

    async def test_newest_first_by_a_decimal_orders_by_its_value(self, notes: Any) -> None:
        """Flips if a decimal is ordered by its text, which puts 9.00 above 100.00."""
        for key, amount in (("m1", "9.00"), ("m2", "100.00"), ("m3", "10.50"), ("m4", "-2.00"), ("m5", "9.50")):
            await notes.upsert(NOTES.name, _note(key, kind="money", amount=Decimal(amount)))
        await notes.upsert(NOTES.name, _note("m6", kind="money"))
        money = RowFilter(equals={"kind": "money"})
        assert await self._ids(notes, money, newest_by="amount", limit=10) == ["m2", "m3", "m5", "m1", "m4", "m6"]
        assert await self._ids(notes, money, newest_by="amount", limit=2) == ["m2", "m3"]

    async def test_a_decimal_is_found_by_its_value_however_it_is_written(self, notes: Any) -> None:
        """Flips if a decimal is compared as its text, so 9 never finds the row holding 9.00."""
        await notes.upsert(NOTES.name, _note("m1", kind="money", amount=Decimal("9.00")))
        await notes.upsert(NOTES.name, _note("m2", kind="money", amount=Decimal("10.50")))
        assert await self._ids(notes, RowFilter(equals={"amount": Decimal("9")})) == ["m1"]
        assert await self._ids(notes, RowFilter(among={"amount": [Decimal("10.5"), Decimal("7")]})) == ["m2"]
        money = RowFilter(equals={"kind": "money"}, not_among={"amount": [Decimal("9.0")]})
        assert await self._ids(notes, money) == ["m2"]

    async def test_newest_first_reads_rows_of_one_value_in_key_order(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(), newest_by="region", limit=10) == ["d", "e", "a", "b", "c"]

    async def test_newest_first_within_a_filter_answers_whole_rows(self, notes: Any) -> None:
        rows = await notes.fetch_where(NOTES.name, RowFilter(equals={"kind": "memo"}), newest_by="seen_at", limit=1)
        assert rows == [_NOTES[1]]

    async def test_a_read_in_a_transaction_sees_what_the_transaction_wrote(self, notes: Any) -> None:
        async with notes.transaction() as conn:
            await notes.upsert(NOTES.name, _note("f", kind="memo"), conn=conn)
            inside = await self._ids(notes, RowFilter(equals={"kind": "memo"}), conn=conn)
            assert inside == ["a", "b", "f"]

    async def test_among_keys_reads_the_rows_of_those_keys(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(among={"id": ["c", "a", "zz"]})) == ["a", "c"]

    async def test_among_keys_in_a_transaction_reads_the_rows_of_those_keys(self, notes: Any) -> None:
        async with notes.transaction() as conn:
            await notes.upsert(NOTES.name, _note("f", kind="memo"), conn=conn)
            inside = await self._ids(notes, RowFilter(among={"id": ["f", "a", "zz"]}), conn=conn)
            assert inside == ["a", "f"]

    async def test_a_two_column_key_reads_in_key_order_whichever_column_is_pinned(self, notes: Any) -> None:
        assert await self._tallies(notes, RowFilter()) == [(row["id"], row["kind"]) for row in _TALLIES]
        assert await self._tallies(notes, RowFilter(equals={"kind": "seen"})) == [
            ("a", "seen"),
            ("b", "seen"),
            ("c", "seen"),
        ]
        assert await self._tallies(notes, RowFilter(equals={"id": "c"})) == [("c", "seen"), ("c", "sent")]
        named = RowFilter(equals={"kind": "sent"}, among={"id": ["c", "a", "zz"]})
        assert await self._tallies(notes, named) == [("a", "sent"), ("c", "sent")]

    async def test_a_two_column_key_reads_the_same_in_a_transaction(self, notes: Any) -> None:
        async with notes.transaction() as conn:
            await notes.upsert(TALLIES.name, {"id": "b", "kind": "sent", "count": 6}, conn=conn)
            assert await self._tallies(notes, RowFilter(), conn=conn) == [
                ("a", "seen"),
                ("a", "sent"),
                ("b", "seen"),
                ("b", "sent"),
                ("c", "seen"),
                ("c", "sent"),
            ]
            named = RowFilter(equals={"kind": "sent"}, among={"id": ["b", "a", "zz"]})
            assert await self._tallies(notes, named, conn=conn) == [("a", "sent"), ("b", "sent")]

    async def test_newest_first_without_a_limit_is_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="needs a limit"):
            await store.fetch_where(NOTES.name, RowFilter(), newest_by="seen_at")

    async def test_a_limit_under_one_is_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="at least one row"):
            await store.fetch_where(NOTES.name, RowFilter(), limit=0)

    async def test_a_column_the_table_does_not_hold_is_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="no column 'nope'"):
            await store.fetch_where(NOTES.name, RowFilter(equals={"nope": 1}))
        with pytest.raises(ValueError, match="no column 'nope'"):
            await store.fetch_where(NOTES.name, RowFilter(), columns=["nope"])
        with pytest.raises(ValueError, match="no column 'nope'"):
            await store.fetch_where(NOTES.name, RowFilter(), newest_by="nope", limit=1)

    async def test_a_table_that_is_not_registered_is_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="flt_strangers"):
            await store.fetch_where("flt_strangers", RowFilter())
        with pytest.raises(ValueError, match="flt_strangers"):
            where = RowFilter(within=[Membership("owner_id", "flt_strangers", "owner_id")])
            await store.fetch_where(NOTES.name, where)


class _Undone(Exception):
    """raised inside a transaction to roll it back."""


class FilteredDeleteContract(_HeldNotes):
    """what ``delete_where`` deletes and answers; a subclass supplies the ``store`` fixture."""

    def test_the_store_claims_the_protocol(self, store: Any) -> None:
        assert isinstance(store, FilterDeletingStore)

    async def test_the_rows_a_filter_names_are_deleted_and_counted(self, notes: Any) -> None:
        assert await notes.delete_where(NOTES.name, RowFilter(equals={"kind": "memo"})) == 2
        assert await self._ids(notes, RowFilter()) == ["c", "d", "e"]

    async def test_a_filter_naming_no_row_deletes_nothing(self, notes: Any) -> None:
        assert await notes.delete_where(NOTES.name, RowFilter(equals={"kind": "letter"})) == 0
        assert await notes.delete_where(NOTES.name, RowFilter(among={"owner_id": []})) == 0
        assert await self._ids(notes, RowFilter()) == ["a", "b", "c", "d", "e"]

    async def test_a_table_holding_nothing_deletes_nothing(self, store: Any) -> None:
        assert await store.delete_where(NOTES.name, RowFilter(equals={"region": "north"})) == 0

    async def test_the_rows_any_of_several_filters_names_go_and_a_row_named_twice_is_counted_once(
        self, notes: Any
    ) -> None:
        both = [RowFilter(equals={"kind": "memo"}), RowFilter(among={"owner_id": ["o1"]})]
        assert await notes.delete_where(NOTES.name, both) == 3
        assert await self._ids(notes, RowFilter()) == ["d", "e"]

    async def test_no_filters_delete_nothing(self, notes: Any) -> None:
        assert await notes.delete_where(NOTES.name, []) == 0
        assert await self._ids(notes, RowFilter()) == ["a", "b", "c", "d", "e"]

    async def test_older_than_deletes_the_rows_before_the_instant_and_those_never_seen(self, notes: Any) -> None:
        assert await notes.delete_where(NOTES.name, RowFilter(older_than={"seen_at": _T0 + timedelta(days=1)})) == 2
        assert await self._ids(notes, RowFilter()) == ["b", "c", "e"]

    async def test_rows_another_table_names_are_deleted(self, notes: Any) -> None:
        high = RowFilter(within=[Membership("owner_id", OWNERS.name, "owner_id", {"rank": "high"})])
        assert await notes.delete_where(NOTES.name, high) == 3
        assert await self._ids(notes, RowFilter()) == ["b", "e"]

    async def test_every_condition_given_must_hold(self, notes: Any) -> None:
        where = RowFilter(
            equals={"region": "north"},
            not_among={"owner_id": ["o2"]},
            not_null=["score"],
            like_any={"title": ["%a%"]},
        )
        assert await notes.delete_where(NOTES.name, where) == 1
        assert await self._ids(notes, RowFilter()) == ["b", "c", "d", "e"]

    async def test_not_among_no_values_deletes_the_rows_holding_a_value_and_keeps_those_holding_none(
        self, notes: Any
    ) -> None:
        assert await notes.delete_where(NOTES.name, RowFilter(not_among={"kind": []})) == 4
        assert await self._ids(notes, RowFilter()) == ["e"]

    async def test_not_among_none_deletes_the_rows_holding_another_value(self, notes: Any) -> None:
        """Flips if a None among the values makes the delete name no row."""
        assert await notes.delete_where(NOTES.name, RowFilter(not_among={"kind": ["memo", None]})) == 2
        assert await self._ids(notes, RowFilter()) == ["a", "b", "e"]

    async def test_a_filter_with_no_condition_is_refused_and_nothing_is_deleted(self, notes: Any) -> None:
        with pytest.raises(ValueError, match="truncate"):
            await notes.delete_where(NOTES.name, RowFilter())
        with pytest.raises(ValueError, match="truncate"):
            await notes.delete_where(NOTES.name, [RowFilter(equals={"kind": "memo"}), RowFilter()])
        assert await self._ids(notes, RowFilter()) == ["a", "b", "c", "d", "e"]

    async def test_a_delete_in_a_transaction_is_seen_inside_it_and_undone_with_it(self, notes: Any) -> None:
        with pytest.raises(_Undone):
            async with notes.transaction() as conn:
                several = [RowFilter(equals={"kind": "memo"}), RowFilter(equals={"region": "south"})]
                assert await notes.delete_where(NOTES.name, several, conn=conn) == 4
                assert await self._ids(notes, RowFilter(), conn=conn) == ["c"]
                raise _Undone
        assert await self._ids(notes, RowFilter()) == ["a", "b", "c", "d", "e"]

    async def test_rows_of_a_two_column_key_are_deleted_by_one_column_and_a_membership_of_the_other(
        self, notes: Any
    ) -> None:
        named = RowFilter(equals={"kind": "seen"}, among={"id": ["c", "a", "zz"]})
        assert await notes.delete_where(TALLIES.name, named) == 2
        assert await self._tallies(notes, RowFilter()) == [("a", "sent"), ("b", "seen"), ("c", "sent")]

    async def test_rows_of_a_two_column_key_are_deleted_in_a_transaction_and_undone_with_it(self, notes: Any) -> None:
        named = RowFilter(equals={"kind": "seen"}, among={"id": ["c", "a", "zz"]})
        with pytest.raises(_Undone):
            async with notes.transaction() as conn:
                assert await notes.delete_where(TALLIES.name, named, conn=conn) == 2
                assert await self._tallies(notes, RowFilter(), conn=conn) == [
                    ("a", "sent"),
                    ("b", "seen"),
                    ("c", "sent"),
                ]
                raise _Undone
        assert await self._tallies(notes, RowFilter()) == [(row["id"], row["kind"]) for row in _TALLIES]
        async with notes.transaction() as conn:
            assert await notes.delete_where(TALLIES.name, named, conn=conn) == 2
        assert await self._tallies(notes, RowFilter()) == [("a", "sent"), ("b", "seen"), ("c", "sent")]

    async def test_a_membership_in_the_table_deleted_from_judges_the_rows_before_the_delete(self, store: Any) -> None:
        """Flips if the filters are run one after another over what the earlier ones left: the parents go first,
        and the children their membership names are no longer named."""
        nodes = [
            {"id": "p1", "kind": "x", "parent_id": None},
            {"id": "p2", "kind": "x", "parent_id": None},
            {"id": "c1", "kind": "y", "parent_id": "p1"},
            {"id": "c2", "kind": "y", "parent_id": "p2"},
            {"id": "g1", "kind": "y", "parent_id": "c1"},
            {"id": "q1", "kind": "y", "parent_id": None},
        ]
        await store.upsert_many(NODES.name, nodes, max_rows=100, max_bytes=1_000_000)
        parents = RowFilter(equals={"kind": "x"})
        children = RowFilter(within=[Membership("parent_id", NODES.name, "id", {"kind": "x"})])
        assert await store.delete_where(NODES.name, [parents, children]) == 4
        left = await store.fetch_where(NODES.name, RowFilter(), columns=["id"])
        assert [row["id"] for row in left] == ["g1", "q1"]

    async def test_a_membership_in_the_table_deleted_from_judges_every_page_before_the_delete(self, store: Any) -> None:
        """Flips if a delete of many pages reads each page after the last was deleted: a row whose parent an
        earlier page deleted is no longer named, though it was when the delete began."""
        chain = [
            {"id": f"n{n:04d}", "kind": "y", "parent_id": None if n == 0 else f"n{n - 1:04d}"}
            for n in range(_PAGES_OF_ROWS)
        ]
        await store.upsert_many(NODES.name, chain, max_rows=500, max_bytes=5_000_000)
        has_parent = RowFilter(within=[Membership("parent_id", NODES.name, "id")])
        assert await store.delete_where(NODES.name, has_parent) == _PAGES_OF_ROWS - 1
        left = await store.fetch_where(NODES.name, RowFilter(), columns=["id"])
        assert [row["id"] for row in left] == ["n0000"]

    async def test_a_membership_in_a_table_the_delete_cascades_into_judges_the_rows_before_the_delete(
        self, store: Any
    ) -> None:
        """Flips, on a store that keeps foreign keys, if a filter whose membership is in a table the delete changes
        through ``ON DELETE CASCADE`` is read after an earlier filter's rows went: h1's going takes k1 with it, and h2,
        named by k1's owner when the delete began, would be left."""
        await store.upsert_many(
            HOLDERS.name,
            [{"id": "h1", "owner_id": "o1"}, {"id": "h2", "owner_id": "o2"}, {"id": "h3", "owner_id": "o3"}],
            max_rows=100,
            max_bytes=1_000_000,
        )
        await store.upsert_many(
            HELD.name, [{"id": "k1", "holder_id": "h1", "owner_id": "o2"}], max_rows=100, max_bytes=1_000_000
        )
        first = RowFilter(among={"id": ["h1"]})
        held_owner = RowFilter(within=[Membership("owner_id", HELD.name, "owner_id")])
        assert await store.delete_where(HOLDERS.name, [first, held_owner]) == 2
        left = await store.fetch_where(HOLDERS.name, RowFilter(), columns=["id"])
        assert [row["id"] for row in left] == ["h3"]

    async def test_the_rows_of_the_keys_named_are_deleted(self, notes: Any) -> None:
        assert await notes.delete_where(NOTES.name, RowFilter(among={"id": ["c", "a", "zz"]})) == 2
        assert await self._ids(notes, RowFilter()) == ["b", "d", "e"]

    async def test_the_rows_of_the_keys_named_are_deleted_in_a_transaction(self, notes: Any) -> None:
        async with notes.transaction() as conn:
            where = RowFilter(equals={"region": "north"}, among={"id": ["c", "a", "d"]})
            assert await notes.delete_where(NOTES.name, where, conn=conn) == 2
        assert await self._ids(notes, RowFilter()) == ["b", "d", "e"]

    async def test_a_column_the_table_does_not_hold_is_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="no column 'nope'"):
            await store.delete_where(NOTES.name, RowFilter(equals={"nope": 1}))

    async def test_a_table_that_is_not_registered_is_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="flt_strangers"):
            await store.delete_where("flt_strangers", RowFilter(equals={"id": "a"}))
        with pytest.raises(ValueError, match="flt_strangers"):
            where = RowFilter(within=[Membership("owner_id", "flt_strangers", "owner_id")])
            await store.delete_where(NOTES.name, where)


def _spied_reads(store: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[int | None, int]]:
    """each ``fetch_where`` the store makes from here on, as (the limit it asked, the rows it answered)."""
    reads: list[tuple[int | None, int]] = []
    read = store.fetch_where

    async def recorded(table: str, where: RowFilter, **options: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = await read(table, where, **options)
        reads.append((options.get("limit"), len(rows)))
        return rows

    monkeypatch.setattr(store, "fetch_where", recorded)
    return reads


class FilteredDeletePages:
    """how much of what it deletes a store holds, for a store whose ``delete_where`` reads the named keys with its own
    ``fetch_where`` (Postgres, SQLite); a subclass supplies the ``store`` fixture and the store's ``page`` of keys.

    A filter the delete cannot change is read a page of keys at a time, each deleted before the next is read; only a
    filter whose membership is in a table the delete changes is read whole first, as it must be.
    """

    page: int

    async def test_a_filter_the_delete_cannot_change_holds_one_page_of_keys_at_a_time(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if every filter's keys are read whole before the delete: a cull of many pages would hold them all."""
        rows = [_note(f"k{n:04d}", owner_id="o1" if n % 2 else "o2") for n in range(_PAGES_OF_ROWS)]
        await store.upsert_many(NOTES.name, rows, max_rows=500, max_bytes=5_000_000)
        await store.upsert_many(OWNERS.name, list(_OWNERS), max_rows=100, max_bytes=1_000_000)
        reads = _spied_reads(store, monkeypatch)
        high = RowFilter(within=[Membership("owner_id", OWNERS.name, "owner_id", {"rank": "high"})])
        assert await store.delete_where(NOTES.name, [RowFilter(equals={"region": "north"}), high]) == _PAGES_OF_ROWS
        assert len(reads) > _PAGES_OF_ROWS // self.page
        assert all(limit == self.page and answered <= self.page for limit, answered in reads), reads
        assert await self._left(store) == []

    async def test_a_filter_the_delete_can_change_is_read_whole_before_any_row_goes(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if a filter whose membership is in the table deleted from is read a page at a time, or after another
        filter's rows went, though it comes second."""
        chain = [
            {"id": f"n{n:04d}", "kind": "y", "parent_id": None if n == 0 else f"n{n - 1:04d}"}
            for n in range(_PAGES_OF_ROWS)
        ]
        await store.upsert_many(NODES.name, chain, max_rows=500, max_bytes=5_000_000)
        reads = _spied_reads(store, monkeypatch)
        has_parent = RowFilter(within=[Membership("parent_id", NODES.name, "id")])
        assert await store.delete_where(NODES.name, [RowFilter(equals={"kind": "y"}), has_parent]) == _PAGES_OF_ROWS
        assert reads[0] == (None, _PAGES_OF_ROWS - 1)
        assert all(limit == self.page for limit, _ in reads[1:]), reads

    async def _left(self, store: Any) -> list[str]:
        return [row["id"] for row in await store.fetch_where(NOTES.name, RowFilter(), columns=["id"])]


def _point(key: str, place: list[float] | None, **held: Any) -> dict[str, Any]:
    return {"id": key, "region": "north", "owner_id": None, "place": place, "spare": None, **held}


#: the rows every nearest-vector case ranks; from [1, 0, 0] the north ones are a, c, b in order of either distance
_POINTS: tuple[dict[str, Any], ...] = (
    _point("a", [1.0, 0.0, 0.0], owner_id="o1"),
    _point("b", [0.0, 1.0, 0.0], owner_id="o2"),
    _point("c", [0.6, 0.8, 0.0], owner_id="o1"),
    _point("d", [0.9, 0.1, 0.0], region="south", owner_id="o3"),
    _point("e", None, owner_id="o1"),
    _point("f", [0.0, 0.0, 0.0], owner_id="o1"),
    _point("g", [3.0, 0.3, 0.0], owner_id="o2"),
)
_FROM = (1.0, 0.0, 0.0)
_NORTH = RowFilter(equals={"region": "north"})


class NearestReadContract:
    """what ``fetch_nearest`` answers; a subclass supplies the ``store`` fixture, holding :data:`NEAREST_SCHEMAS`."""

    @pytest.fixture
    async def points(self, store: Any) -> Any:
        """the store, holding the contract's rows."""
        await store.upsert_many(POINTS.name, list(_POINTS), max_rows=100, max_bytes=1_000_000)
        await store.upsert_many(OWNERS.name, list(_OWNERS), max_rows=100, max_bytes=1_000_000)
        return store

    async def _near(self, store: Any, where: RowFilter, **options: Any) -> list[tuple[str, float]]:
        options.setdefault("limit", 10)
        found = await store.fetch_nearest(POINTS.name, "place", _FROM, where, columns=["id"], **options)
        # pgvector holds a vector's values in single precision, so the stores agree to about seven digits
        return [(row["id"], round(away, 5)) for row, away in found]

    def test_the_store_claims_the_protocol(self, store: Any) -> None:
        assert isinstance(store, NearestReadingStore)

    async def test_cosine_ranks_by_direction_and_leaves_out_a_row_with_none(self, points: Any) -> None:
        # g points nearly where the query does, though it is three times as long; e holds no vector and f only zeros
        cosine_of_g = 1 - 3.0 / (9.09**0.5)
        assert await self._near(points, _NORTH) == [("a", 0.0), ("g", round(cosine_of_g, 5)), ("c", 0.4), ("b", 1.0)]

    async def test_euclidean_ranks_by_length_and_answers_a_row_of_zeros(self, points: Any) -> None:
        found = await self._near(points, _NORTH, distance="euclidean")
        assert found[0] == ("a", 0.0)
        assert found[1] == ("c", round(0.8**0.5, 5))
        # f, all zeros, is one away; b is the root of two; g is the farthest
        assert found[2:] == [("f", 1.0), ("b", round(2**0.5, 5)), ("g", round(4.09**0.5, 5))]

    async def test_a_limit_keeps_the_nearest(self, points: Any) -> None:
        assert await self._near(points, _NORTH, limit=2, distance="euclidean") == [
            ("a", 0.0),
            ("c", round(0.8**0.5, 5)),
        ]

    async def test_only_the_rows_the_filter_names_are_ranked(self, points: Any) -> None:
        south = await self._near(points, RowFilter(equals={"region": "south"}))
        assert south == [("d", round(1 - 0.9 / (0.82**0.5), 5))]
        mine = RowFilter(equals={"region": "north"}, among={"owner_id": ["o2"]})
        assert [key for key, _ in await self._near(points, mine, distance="euclidean")] == ["b", "g"]
        high = RowFilter(
            equals={"region": "north"}, within=[Membership("owner_id", OWNERS.name, "owner_id", {"rank": "high"})]
        )
        assert [key for key, _ in await self._near(points, high)] == ["a", "c"]

    async def test_a_filter_naming_no_row_answers_none(self, points: Any) -> None:
        assert await self._near(points, RowFilter(equals={"region": "west"})) == []

    async def test_a_row_answers_the_columns_asked_for_and_whole_when_none_are(self, points: Any) -> None:
        one = RowFilter(equals={"region": "north", "owner_id": "o2"})
        found = await points.fetch_nearest(POINTS.name, "place", _FROM, one, limit=1, columns=["owner_id", "region"])
        assert [row for row, _ in found] == [{"owner_id": "o2", "region": "north"}]
        whole = await points.fetch_nearest(POINTS.name, "place", _FROM, one, limit=1, distance="euclidean")
        assert [row for row, _ in whole] == [_POINTS[1]]

    async def test_a_read_in_a_transaction_sees_what_the_transaction_wrote(self, points: Any) -> None:
        async with points.transaction() as conn:
            await points.upsert(POINTS.name, _point("h", [1.0, 0.0, 0.0], region="east"), conn=conn)
            assert await self._near(points, RowFilter(equals={"region": "east"}), conn=conn) == [("h", 0.0)]

    async def test_a_read_that_pins_no_column_is_refused(self, store: Any) -> None:
        for unpinned in (RowFilter(), RowFilter(among={"region": ["north"]}), RowFilter(equals={"owner_id": None})):
            with pytest.raises(ValueError, match="is pinned"):
                await store.fetch_nearest(POINTS.name, "place", _FROM, unpinned, limit=3)

    async def test_a_vector_the_column_cannot_be_measured_from_is_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="3-wide"):
            await store.fetch_nearest(POINTS.name, "place", [1.0, 0.0], _NORTH, limit=3)
        with pytest.raises(ValueError, match="no direction"):
            await store.fetch_nearest(POINTS.name, "place", [0.0, 0.0, 0.0], _NORTH, limit=3)
        with pytest.raises(ValueError, match="finite"):
            await store.fetch_nearest(POINTS.name, "place", [1.0, float("nan"), 0.0], _NORTH, limit=3)

    async def test_a_column_that_is_not_a_vector_and_an_unknown_distance_are_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="no vector column 'region'"):
            await store.fetch_nearest(POINTS.name, "region", _FROM, _NORTH, limit=3)
        with pytest.raises(ValueError, match="no vector column 'nope'"):
            await store.fetch_nearest(POINTS.name, "nope", _FROM, _NORTH, limit=3)
        with pytest.raises(ValueError, match="declares no vector index of 'spare'"):
            await store.fetch_nearest(POINTS.name, "spare", _FROM, _NORTH, limit=3)
        with pytest.raises(ValueError, match="distance is one of"):
            await store.fetch_nearest(POINTS.name, "place", _FROM, _NORTH, limit=3, distance="manhattan")

    async def test_a_limit_under_one_and_a_table_not_registered_are_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="asks for 1 to"):
            await store.fetch_nearest(POINTS.name, "place", _FROM, _NORTH, limit=0)
        with pytest.raises(ValueError, match="flt_strangers"):
            await store.fetch_nearest("flt_strangers", "place", _FROM, _NORTH, limit=3)
        with pytest.raises(ValueError, match="no column 'nope'"):
            await store.fetch_nearest(POINTS.name, "place", _FROM, RowFilter(equals={"nope": 1}), limit=3)
