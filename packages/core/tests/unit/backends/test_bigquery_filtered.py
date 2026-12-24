"""a row filter as the BigQuery store writes it: one statement of a filtered read, and the deletes of a filter."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from threetears.core.backends.bigquery.writes import (
    NEAREST_DISTANCE,
    delete_where_writes,
    nearest_statement,
    where_statement,
)
from threetears.core.backends.row_filter import Membership, RowFilter
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    VECTOR_TYPE,
    Column,
    TableSchema,
)

_THINGS = TableSchema(
    name="things",
    primary_key=("tenant", "id"),
    columns=[
        Column("tenant", STRING_TYPE),
        Column("id", STRING_TYPE),
        Column("kind", STRING_TYPE, nullable=True),
        Column("n", INT_TYPE, nullable=True),
        Column("seen_at", DATETIMETZ_TYPE, nullable=True),
    ],
)
_OWNERS = TableSchema(
    name="owners",
    primary_key="id",
    columns=[Column("id", STRING_TYPE), Column("rank", STRING_TYPE, nullable=True)],
)
_SCHEMAS = {"things": _THINGS, "owners": _OWNERS}
_WHEN = datetime(2026, 1, 2, tzinfo=UTC)


def _kinds(parameters: list) -> list[tuple[str, str, object]]:  # type: ignore[type-arg]
    described = []
    for parameter in parameters:
        kind = getattr(parameter, "type_", None) or f"ARRAY<{parameter.array_type}>"
        described.append(
            (parameter.name, kind, getattr(parameter, "value", None) or getattr(parameter, "values", None))
        )
    return described


class TestAPageInKeyOrder:
    def test_a_filter_with_no_condition_reads_the_first_page_by_key(self) -> None:
        statement, parameters = where_statement(
            _THINGS, _SCHEMAS.get, RowFilter(), ["kind"], after=None, limit=10, newest_by=None
        )
        # the key is selected beside the column asked for, so the next page can start after this one
        assert statement == "SELECT `kind`, `tenant`, `id` FROM `things` ORDER BY `tenant`, `id` LIMIT 10"
        assert parameters == []

    def test_each_kind_of_condition_and_its_typed_parameters(self) -> None:
        where = RowFilter(
            equals={"tenant": "t", "kind": None},
            among={"n": [1, 2]},
            not_among={"kind": ["x"]},
            not_null=["n"],
            like_any={"kind": ["a%", "b_"]},
            older_than={"seen_at": _WHEN},
            within=[Membership("id", "owners", "id", {"rank": "high"})],
        )
        statement, parameters = where_statement(
            _THINGS, _SCHEMAS.get, where, ["id"], after=None, limit=5, newest_by=None
        )
        assert statement == (
            "SELECT `id`, `tenant` FROM `things` WHERE `tenant` = @p1 AND `kind` IS NULL "
            "AND `n` IN UNNEST(@p2) AND NOT (`kind` IN UNNEST(@p3)) AND `n` IS NOT NULL "
            "AND (`kind` LIKE @p4 OR `kind` LIKE @p5) AND (`seen_at` IS NULL OR `seen_at` < @p6) "
            "AND `id` IN (SELECT `id` FROM `owners` WHERE `rank` = @p7) ORDER BY `tenant`, `id` LIMIT 5"
        )
        assert _kinds(parameters) == [
            ("p1", "STRING", "t"),
            ("p2", "ARRAY<INT64>", [1, 2]),
            ("p3", "ARRAY<STRING>", ["x"]),
            ("p4", "STRING", "a%"),
            ("p5", "STRING", "b_"),
            ("p6", "TIMESTAMP", _WHEN),
            ("p7", "STRING", "high"),
        ]

    def test_a_later_page_starts_after_the_last_key_within_the_filter(self) -> None:
        statement, parameters = where_statement(
            _THINGS,
            _SCHEMAS.get,
            RowFilter(not_null=["n"]),
            ["tenant", "id"],
            after={"tenant": "t", "id": "a"},
            limit=50,
            newest_by=None,
        )
        assert statement == (
            "SELECT `tenant`, `id` FROM `things` WHERE `n` IS NOT NULL AND "
            "((`tenant` > @p1) OR (`tenant` = @p2 AND `id` > @p3)) ORDER BY `tenant`, `id` LIMIT 50"
        )
        assert len(parameters) == 3

    def test_a_none_among_the_values_names_the_null_and_is_never_bound(self) -> None:
        """Flips if the None is bound into the array (BigQuery binds no array holding a null, and a set test over
        one is never true for a value it does not hold) or is dropped from among."""
        where = RowFilter(among={"kind": ["a", None]}, not_among={"n": [1, None]})
        statement, parameters = where_statement(
            _THINGS, _SCHEMAS.get, where, ["id", "tenant"], after=None, limit=5, newest_by=None
        )
        assert " WHERE (`kind` IN UNNEST(@p1) OR `kind` IS NULL) AND NOT (`n` IN UNNEST(@p2)) ORDER BY" in statement
        assert _kinds(parameters) == [("p1", "ARRAY<STRING>", ["a"]), ("p2", "ARRAY<INT64>", [1])]
        only_null = RowFilter(among={"kind": [None]}, not_among={"n": [None]})
        statement, parameters = where_statement(
            _THINGS, _SCHEMAS.get, only_null, ["id", "tenant"], after=None, limit=5, newest_by=None
        )
        assert " WHERE `kind` IS NULL AND `n` IS NOT NULL ORDER BY" in statement
        assert parameters == []

    def test_sets_with_no_values(self) -> None:
        where = RowFilter(among={"n": []}, not_among={"kind": []}, like_any={"kind": []})
        statement, parameters = where_statement(
            _THINGS, _SCHEMAS.get, where, ["id", "tenant"], after=None, limit=5, newest_by=None
        )
        assert " WHERE 1 = 0 AND `kind` IS NOT NULL AND 1 = 0 ORDER BY" in statement
        assert parameters == []


class TestTheNewestRows:
    def test_newest_first_with_a_null_last_and_ties_in_key_order(self) -> None:
        statement, _ = where_statement(
            _THINGS, _SCHEMAS.get, RowFilter(equals={"tenant": "t"}), ["id"], after=None, limit=3, newest_by="seen_at"
        )
        assert statement == (
            "SELECT `id`, `tenant` FROM `things` WHERE `tenant` = @p1 "
            "ORDER BY `seen_at` DESC NULLS LAST, `tenant`, `id` LIMIT 3"
        )


class TestADeleteByFilters:
    def test_one_filter_is_one_unlocked_statement(self) -> None:
        (write,) = delete_where_writes(_THINGS, _SCHEMAS.get, RowFilter(equals={"tenant": "t"}, among={"n": [1, 2]}))
        assert write.table == "things"
        assert write.statements == ("DELETE FROM `things` WHERE (`tenant` = @p1 AND `n` IN UNNEST(@p2))",)
        assert not write.locked
        assert _kinds(list(write.parameters)) == [("p1", "STRING", "t"), ("p2", "ARRAY<INT64>", [1, 2])]

    def test_several_filters_are_alternatives_of_one_statement(self) -> None:
        filters = [RowFilter(equals={"tenant": "t", "kind": None}), RowFilter(older_than={"seen_at": _WHEN})]
        (write,) = delete_where_writes(_THINGS, _SCHEMAS.get, filters)
        assert write.statements == (
            "DELETE FROM `things` WHERE (`tenant` = @p1 AND `kind` IS NULL) "
            "OR ((`seen_at` IS NULL OR `seen_at` < @p2))",
        )

    def test_no_filters_are_no_statement(self) -> None:
        assert delete_where_writes(_THINGS, _SCHEMAS.get, []) == []

    def test_a_filter_with_no_condition_is_refused(self) -> None:
        with pytest.raises(ValueError, match="truncate"):
            delete_where_writes(_THINGS, _SCHEMAS.get, [RowFilter(equals={"tenant": "t"}), RowFilter()])

    def test_more_filters_than_a_job_holds_parameters_for_are_several_statements(self) -> None:
        # a job takes some thousands of parameters; these filters bind 12,000, a hundred each
        filters = [RowFilter(like_any={"kind": [f"{n}-{m}%" for m in range(100)]}) for n in range(120)]
        writes = delete_where_writes(_THINGS, _SCHEMAS.get, filters)
        assert len(writes) > 1
        assert sum(len(write.parameters) for write in writes) == 12_000
        for write in writes:
            # no filter is split across jobs, and each job numbers its own parameters from one
            assert len(write.parameters) % 100 == 0
            assert [parameter.name for parameter in write.parameters[:2]] == ["p1", "p2"]
            assert write.statements[0].count("@p") == len(write.parameters)
        assert _kinds(list(writes[0].parameters[:1])) == [("p1", "STRING", "0-0%")]

    def test_a_membership_in_the_table_itself_past_the_first_statement_is_refused(self) -> None:
        """Flips if a later statement's membership in the table is run over what the earlier statements left."""
        many = [RowFilter(like_any={"kind": [f"{n}-{m}%" for m in range(100)]}) for n in range(120)]
        own = RowFilter(within=[Membership("id", "things", "id", {"kind": "x"})])
        with pytest.raises(ValueError, match="membership in 'things'"):
            delete_where_writes(_THINGS, _SCHEMAS.get, [*many, own])
        # first, it is in the first statement, which judges the rows as they were
        assert len(delete_where_writes(_THINGS, _SCHEMAS.get, [own, *many])) > 1
        # a membership in another table reads no row the delete changes
        other = RowFilter(within=[Membership("id", "owners", "id", {"rank": "high"})])
        assert len(delete_where_writes(_THINGS, _SCHEMAS.get, [*many, other])) > 1


_POINTS = TableSchema(
    name="points",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("region", STRING_TYPE, nullable=True),
        Column("place", VECTOR_TYPE, nullable=True, vector_dim=3),
    ],
)


def _nearest(columns: list[str], distance: str) -> tuple[str, list]:  # type: ignore[type-arg]
    return nearest_statement(
        _POINTS,
        {"points": _POINTS}.get,
        RowFilter(equals={"region": "north"}),
        columns,
        column="place",
        vector=[1.0, 0.0, 2.0],
        limit=4,
        distance=distance,
    )


class TestTheNearestRows:
    def test_cosine_searches_the_rows_the_filter_names_that_hold_a_whole_vector_with_a_direction(self) -> None:
        statement, parameters = _nearest(["id", "region"], "cosine")
        # one empty, short or all-zero array among the rows searched fails the whole search, so each is left out
        assert statement == (
            "SELECT base.`id` AS `id`, base.`region` AS `region`, distance AS `" + NEAREST_DISTANCE + "` FROM "
            "VECTOR_SEARCH((SELECT `id`, `region`, `place` FROM `points` WHERE `region` = @p1 AND "
            "ARRAY_LENGTH(`place`) = 3 AND EXISTS (SELECT 1 FROM UNNEST(`place`) AS held WHERE held != 0)), "
            "'place', (SELECT @p2 AS `place`), top_k => 4, distance_type => 'COSINE') ORDER BY distance"
        )
        assert _kinds(parameters) == [("p1", "STRING", "north"), ("p2", "ARRAY<FLOAT64>", [1.0, 0.0, 2.0])]

    def test_euclidean_keeps_a_row_of_zeros(self) -> None:
        statement, _ = _nearest(["id"], "euclidean")
        assert "ARRAY_LENGTH(`place`) = 3" in statement
        assert "UNNEST" not in statement
        assert statement.endswith("distance_type => 'EUCLIDEAN') ORDER BY distance")

    def test_the_vector_column_asked_for_is_searched_once_and_answered(self) -> None:
        statement, _ = _nearest(["id", "place"], "euclidean")
        assert "(SELECT `id`, `place` FROM `points` WHERE" in statement
        assert statement.startswith("SELECT base.`id` AS `id`, base.`place` AS `place`, distance AS ")
