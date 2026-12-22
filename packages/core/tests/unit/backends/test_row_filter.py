"""a row filter: what it refuses, and the conditions Postgres reads it as."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from threetears.core.backends.row_filter import (
    Membership,
    PostgresSpelling,
    RowFilter,
    checked,
    conditions,
    nearest_checked,
)
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    STRING_TYPE,
    VECTOR_TYPE,
    Column,
    Index,
    TableSchema,
)

_THINGS = TableSchema(
    name="things",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("kind", STRING_TYPE, nullable=True),
        Column("n", INT_TYPE, nullable=True),
        Column("seen_at", DATETIMETZ_TYPE, nullable=True),
        Column("doc", JSONB_TYPE, nullable=True),
        Column("owner_id", STRING_TYPE, nullable=True),
    ],
)
_OWNERS = TableSchema(
    name="owners",
    primary_key="owner_id",
    columns=[Column("owner_id", STRING_TYPE), Column("rank", STRING_TYPE, nullable=True)],
)
_SCHEMAS = {"things": _THINGS, "owners": _OWNERS}
_WHEN = datetime(2026, 1, 2, tzinfo=UTC)


def _written(where: RowFilter, *, first: int = 1, with_equals: bool = True) -> tuple[list[str], list[object]]:
    checked(where, _THINGS, _SCHEMAS.get)
    spelling = PostgresSpelling(first)
    written = conditions(where, _THINGS, _SCHEMAS.get, spelling, with_equals=with_equals)
    return written, list(spelling.params)


class TestTheValue:
    def test_a_filter_with_no_condition_names_every_row(self) -> None:
        assert RowFilter().names_every_row
        assert not RowFilter(not_null=["kind"]).names_every_row
        assert not RowFilter(among={"kind": []}).names_every_row
        assert not RowFilter(not_among={"kind": []}).names_every_row

    def test_what_a_caller_gave_cannot_be_changed_through_the_filter(self) -> None:
        given = {"kind": ["a"]}
        where = RowFilter(among=given)
        given["kind"].append("b")
        assert where.among["kind"] == ("a",)
        with pytest.raises(TypeError):
            where.among["other"] = ()  # type: ignore[index]

    def test_one_string_is_refused_as_a_set_of_values(self) -> None:
        with pytest.raises(TypeError, match="'kind'"):
            RowFilter(among={"kind": "ab"})
        with pytest.raises(TypeError, match="not_null"):
            RowFilter(not_null="kind")


class TestWhatIsRefused:
    @pytest.mark.parametrize(
        "where",
        [
            RowFilter(equals={"nope": 1}),
            RowFilter(among={"nope": [1]}),
            RowFilter(not_among={"nope": [1]}),
            RowFilter(not_null=["nope"]),
            RowFilter(like_any={"nope": ["a%"]}),
            RowFilter(older_than={"nope": _WHEN}),
            RowFilter(within=[Membership("nope", "owners", "owner_id")]),
            RowFilter(within=[Membership("owner_id", "owners", "nope")]),
            RowFilter(within=[Membership("owner_id", "owners", "owner_id", {"nope": 1})]),
        ],
    )
    def test_a_column_the_table_does_not_hold(self, where: RowFilter) -> None:
        with pytest.raises(ValueError, match="no column 'nope'"):
            checked(where, _THINGS, _SCHEMAS.get)

    def test_a_table_that_is_not_registered(self) -> None:
        with pytest.raises(ValueError, match="'strangers'"):
            checked(RowFilter(within=[Membership("owner_id", "strangers", "owner_id")]), _THINGS, _SCHEMAS.get)

    def test_a_column_of_a_type_no_condition_compares(self) -> None:
        with pytest.raises(ValueError, match=r"things\.doc is a jsonb column"):
            checked(RowFilter(equals={"doc": {}}), _THINGS, _SCHEMAS.get)

    def test_a_pattern_asked_of_a_column_that_is_not_a_string(self) -> None:
        with pytest.raises(ValueError, match=r"things\.n is not a string column"):
            checked(RowFilter(like_any={"n": ["1%"]}), _THINGS, _SCHEMAS.get)

    def test_a_pattern_holding_a_backslash(self) -> None:
        with pytest.raises(ValueError, match="backslash"):
            checked(RowFilter(like_any={"kind": ["a\\%"]}), _THINGS, _SCHEMAS.get)

    def test_an_instant_asked_of_a_column_that_is_not_one(self) -> None:
        with pytest.raises(ValueError, match=r"things\.kind is not an instant column"):
            checked(RowFilter(older_than={"kind": _WHEN}), _THINGS, _SCHEMAS.get)

    def test_an_instant_that_is_not_a_datetime(self) -> None:
        with pytest.raises(ValueError, match="takes a datetime"):
            checked(RowFilter(older_than={"seen_at": "2026-01-02"}), _THINGS, _SCHEMAS.get)  # type: ignore[dict-item]


class TestAsPostgresReadsIt:
    def test_a_filter_with_no_condition_writes_none(self) -> None:
        assert _written(RowFilter()) == ([], [])

    def test_equals_binds_a_value_and_reads_none_as_a_null(self) -> None:
        assert _written(RowFilter(equals={"kind": "a", "n": None})) == (['"kind" = $1', '"n" IS NULL'], ["a"])

    def test_equals_is_left_out_for_a_reader_that_takes_it_itself(self) -> None:
        where = RowFilter(equals={"kind": "a"}, not_null=["n"])
        assert _written(where, with_equals=False) == (['"n" IS NOT NULL'], [])

    def test_a_set_is_one_array_parameter(self) -> None:
        assert _written(RowFilter(among={"n": [1, 2]})) == (['"n" = ANY($1::integer[])'], [[1, 2]])

    def test_a_set_with_no_values_names_no_row(self) -> None:
        assert _written(RowFilter(among={"n": []})) == (["1 = 0"], [])

    def test_a_set_to_stay_out_of(self) -> None:
        assert _written(RowFilter(not_among={"kind": ["a"]})) == (['NOT ("kind" = ANY($1::text[]))'], [["a"]])

    def test_a_set_to_stay_out_of_with_no_values_names_the_rows_holding_a_value(self) -> None:
        assert _written(RowFilter(not_among={"kind": []})) == (['"kind" IS NOT NULL'], [])

    def test_patterns_are_alternatives(self) -> None:
        assert _written(RowFilter(like_any={"kind": ["a%", "b_"]})) == (
            ['("kind" LIKE $1 OR "kind" LIKE $2)'],
            ["a%", "b_"],
        )

    def test_no_patterns_name_no_row(self) -> None:
        assert _written(RowFilter(like_any={"kind": []})) == (["1 = 0"], [])

    def test_older_than_takes_a_null_as_older(self) -> None:
        assert _written(RowFilter(older_than={"seen_at": _WHEN})) == (
            ['("seen_at" IS NULL OR "seen_at" < $1)'],
            [_WHEN],
        )

    def test_a_membership_reads_the_other_table(self) -> None:
        where = RowFilter(within=[Membership("owner_id", "owners", "owner_id", {"rank": "high"})])
        assert _written(where) == (
            ['"owner_id" IN (SELECT "owner_id" FROM "owners" WHERE "rank" = $1)'],
            ["high"],
        )

    def test_a_membership_in_every_row_of_the_other_table(self) -> None:
        where = RowFilter(within=[Membership("owner_id", "owners", "owner_id")])
        assert _written(where) == (['"owner_id" IN (SELECT "owner_id" FROM "owners")'], [])

    def test_parameters_are_numbered_from_where_the_statement_has_reached(self) -> None:
        where = RowFilter(equals={"kind": "a"}, among={"n": [1]}, older_than={"seen_at": _WHEN})
        written, params = _written(where, first=4)
        assert written == [
            '"kind" = $4',
            '"n" = ANY($5::integer[])',
            '("seen_at" IS NULL OR "seen_at" < $6)',
        ]
        assert params == ["a", [1], _WHEN]


_POINTS = TableSchema(
    name="points",
    primary_key="id",
    columns=[
        Column("id", STRING_TYPE),
        Column("region", STRING_TYPE, nullable=True),
        Column("place", VECTOR_TYPE, nullable=True, vector_dim=3),
        Column("spare", VECTOR_TYPE, nullable=True, vector_dim=3),
    ],
    indexes=(
        Index("points_region", "region", "id"),
        Index("points_place", "place", using="hnsw", ops={"place": "vector_cosine_ops"}),
    ),
)
_PINNED = RowFilter(equals={"region": "north"})


def _nearest(
    vector: list[float],
    where: RowFilter = _PINNED,
    *,
    column: str = "place",
    limit: int = 5,
    distance: str = "cosine",
) -> list[float]:
    return nearest_checked(
        _POINTS, {"points": _POINTS}.get, column, vector, where, limit=limit, distance=distance, most=10
    )


class TestANearestReadIsChecked:
    def test_a_read_every_store_answers_gives_the_vector_as_floats(self) -> None:
        answered = _nearest([1, 0, 2])
        assert answered == [1.0, 0.0, 2.0]
        assert all(type(value) is float for value in answered)

    def test_the_most_rows_a_page_holds_may_be_asked_for(self) -> None:
        assert _nearest([1.0, 0.0, 0.0], limit=10) == [1.0, 0.0, 0.0]

    def test_a_filter_naming_a_column_the_table_does_not_hold_is_refused(self) -> None:
        with pytest.raises(ValueError, match="nope"):
            _nearest([1.0, 0.0, 0.0], RowFilter(equals={"region": "north", "nope": 1}))

    @pytest.mark.parametrize("column", ["region", "nope"])
    def test_a_column_that_is_not_a_vector_column_of_the_table_is_refused(self, column: str) -> None:
        with pytest.raises(ValueError, match="has no vector column"):
            _nearest([1.0, 0.0, 0.0], column=column)

    def test_a_vector_column_the_table_declares_no_vector_index_of_is_refused(self) -> None:
        with pytest.raises(ValueError, match="declares no vector index of 'spare'"):
            _nearest([1.0, 0.0, 0.0], column="spare")

    def test_a_distance_no_store_measures_is_refused(self) -> None:
        with pytest.raises(ValueError, match="distance is one of"):
            _nearest([1.0, 0.0, 0.0], distance="manhattan")

    @pytest.mark.parametrize("limit", [0, -1, 11])
    def test_a_limit_under_one_or_past_a_page_is_refused(self, limit: int) -> None:
        with pytest.raises(ValueError, match="asks for 1 to 10"):
            _nearest([1.0, 0.0, 0.0], limit=limit)

    @pytest.mark.parametrize(
        "where",
        [
            RowFilter(),
            RowFilter(equals={"region": None}),
            RowFilter(among={"region": ["north"]}),
            RowFilter(not_null=["region"]),
        ],
        ids=["no-condition", "equals-null", "among", "not-null"],
    )
    def test_a_filter_that_names_no_column_by_a_value_is_refused(self, where: RowFilter) -> None:
        with pytest.raises(ValueError, match="is pinned"):
            _nearest([1.0, 0.0, 0.0], where)

    @pytest.mark.parametrize("vector", [[1.0, 0.0], [1.0, 0.0, 0.0, 0.0], []])
    def test_a_vector_of_another_width_is_refused(self, vector: list[float]) -> None:
        with pytest.raises(ValueError, match="3-wide"):
            _nearest(vector)

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_a_value_that_is_not_a_finite_number_is_refused(self, value: float) -> None:
        with pytest.raises(ValueError, match="finite"):
            _nearest([1.0, value, 0.0])

    def test_a_vector_of_zeros_is_refused_under_cosine_alone(self) -> None:
        with pytest.raises(ValueError, match="no direction"):
            _nearest([0.0, 0.0, 0.0])
        assert _nearest([0.0, 0.0, 0.0], distance="euclidean") == [0.0, 0.0, 0.0]
