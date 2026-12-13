"""a row filter as the BigQuery store writes it: one statement of a filtered read."""

from __future__ import annotations

from datetime import UTC, datetime

from threetears.core.backends.bigquery.writes import where_statement
from threetears.core.backends.row_filter import Membership, RowFilter
from threetears.core.collections.schema_backed import DATETIMETZ_TYPE, INT_TYPE, STRING_TYPE, Column, TableSchema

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

    def test_sets_with_no_values(self) -> None:
        where = RowFilter(among={"n": []}, not_among={"kind": []}, like_any={"kind": []})
        statement, parameters = where_statement(
            _THINGS, _SCHEMAS.get, where, ["id", "tenant"], after=None, limit=5, newest_by=None
        )
        assert " WHERE 1 = 0 AND 1 = 0 ORDER BY" in statement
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
