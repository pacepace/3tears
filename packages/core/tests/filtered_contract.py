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

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from threetears.core.backends.protocol import FilterDeletingStore, FilteredReadingStore
from threetears.core.backends.row_filter import Membership, RowFilter
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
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
    ],
    indexes=(Index("flt_notes_region", "region", "id"),),
    l1_eviction=TEST_L1_TABLE,
)
OWNERS = TableSchema(
    name="flt_owners",
    primary_key="owner_id",
    columns=[Column("owner_id", STRING_TYPE), Column("rank", STRING_TYPE, nullable=True)],
    l1_eviction=TEST_L1_TABLE,
)

#: every table the contract writes, registered by the ``store`` fixture over empty tables
FILTERED_SCHEMAS: tuple[TableSchema, ...] = (NOTES, OWNERS)

_T0 = datetime(2026, 11, 25, 9, 30, tzinfo=UTC)


def _note(key: str, **held: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": key,
        "region": "north",
        "kind": None,
        "owner_id": None,
        "score": None,
        "seen_at": None,
        "title": None,
    }
    row.update(held)
    return row


#: the rows every case reads, in key order
_NOTES: tuple[dict[str, Any], ...] = (
    _note("a", kind="memo", owner_id="o1", score=1, seen_at=_T0, title="Alpha plan"),
    _note("b", kind="memo", owner_id="o2", score=2, seen_at=_T0 + timedelta(days=1), title="alpha notes"),
    _note("c", kind="draft", owner_id="o1", score=3, seen_at=_T0 + timedelta(days=2), title="50% done"),
    _note("d", region="south", kind="draft", owner_id="o3", score=None, seen_at=None, title="a*b [x]?"),
    _note("e", region="south", kind=None, owner_id=None, score=5, seen_at=_T0 + timedelta(days=4), title=None),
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
        return store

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

    async def test_not_among_leaves_out_the_values_and_the_rows_holding_none(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(not_among={"kind": ["memo"]})) == ["c", "d"]

    async def test_not_among_no_values_leaves_out_nothing(self, notes: Any) -> None:
        assert await self._ids(notes, RowFilter(not_among={"kind": []})) == ["a", "b", "c", "d", "e"]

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

    async def test_a_column_the_table_does_not_hold_is_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="no column 'nope'"):
            await store.delete_where(NOTES.name, RowFilter(equals={"nope": 1}))

    async def test_a_table_that_is_not_registered_is_refused(self, store: Any) -> None:
        with pytest.raises(ValueError, match="flt_strangers"):
            await store.delete_where("flt_strangers", RowFilter(equals={"id": "a"}))
        with pytest.raises(ValueError, match="flt_strangers"):
            where = RowFilter(within=[Membership("owner_id", "flt_strangers", "owner_id")])
            await store.delete_where(NOTES.name, where)
