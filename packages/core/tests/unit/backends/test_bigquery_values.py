"""how the BigQuery store types a column and binds a value."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from google.cloud import bigquery

from threetears.core.backends.bigquery.values import (
    bound_parameters,
    column_parameter,
    column_type,
)
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    BOOL_TYPE,
    BYTES_TYPE,
    DATE_TYPE,
    DATETIMETZ_TYPE,
    ENUM_TYPE,
    FLOAT_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    NUMERIC_TYPE,
    STRING_LIST_TYPE,
    STRING_TYPE,
    TSVECTOR_TYPE,
    UUID_TYPE,
    VECTOR_TYPE,
    Column,
    TableSchema,
)


def _told(parameter: Any) -> tuple[str, Any]:
    """a parameter's type and value, as it is sent."""
    sent = parameter.to_api_repr()
    kind = sent["parameterType"]
    if kind["type"] == "ARRAY":
        return f"ARRAY<{kind['arrayType']['type']}>", [v["value"] for v in sent["parameterValue"]["arrayValues"]]
    return kind["type"], sent["parameterValue"].get("value")


class TestColumnTypes:
    @pytest.mark.parametrize(
        ("column", "declared"),
        [
            (Column("c", UUID_TYPE), "STRING"),
            (Column("c", STRING_TYPE), "STRING"),
            (Column("c", ENUM_TYPE, enum_type=("a", "b"), enum_name="kind"), "STRING"),
            (Column("c", DATETIMETZ_TYPE), "TIMESTAMP"),
            (Column("c", JSONB_TYPE), "JSON"),
            (Column("c", BYTES_TYPE), "BYTES"),
            (Column("c", INT_TYPE), "INT64"),
            (Column("c", BIGINT_TYPE), "INT64"),
            (Column("c", BOOL_TYPE), "BOOL"),
            (Column("c", NUMERIC_TYPE, precision=12, scale=2), "NUMERIC(12, 2)"),
            (Column("c", DATE_TYPE), "DATE"),
            (Column("c", FLOAT_TYPE), "FLOAT64"),
            (Column("c", VECTOR_TYPE, vector_dim=3), "ARRAY<FLOAT64>"),
            (Column("c", STRING_LIST_TYPE), "ARRAY<STRING>"),
        ],
    )
    def test_a_column_is_stored_under_one_bigquery_type(self, column: Column, declared: str) -> None:
        assert column_type(column) == declared

    def test_a_text_search_column_is_refused_naming_it(self) -> None:
        with pytest.raises(ValueError, match="'body'.*tsvector"):
            column_type(Column("body", TSVECTOR_TYPE, nullable=True, immutable=True))


class TestColumnParameters:
    def test_a_date_binds_as_a_date_from_a_date_or_its_text(self) -> None:
        assert _told(column_parameter("p1", Column("c", DATE_TYPE), date(2026, 11, 3))) == ("DATE", "2026-11-03")
        assert _told(column_parameter("p1", Column("c", DATE_TYPE), "2026-11-03")) == ("DATE", "2026-11-03")

    def test_a_float_binds_as_a_float_from_a_whole_number(self) -> None:
        assert _told(column_parameter("p1", Column("c", FLOAT_TYPE), 3)) == ("FLOAT64", 3.0)

    def test_a_string_and_a_uuid_bind_as_text(self) -> None:
        key = uuid.UUID("12345678-1234-5678-1234-567812345678")
        assert _told(column_parameter("p1", Column("c", STRING_TYPE), "x")) == ("STRING", "x")
        assert _told(column_parameter("p1", Column("c", UUID_TYPE), key)) == ("STRING", str(key))
        assert _told(column_parameter("p1", Column("c", UUID_TYPE), str(key))) == ("STRING", str(key))

    def test_a_null_keeps_its_columns_type(self) -> None:
        sent = column_parameter("p1", Column("c", DATETIMETZ_TYPE, nullable=True), None).to_api_repr()
        assert sent["parameterType"] == {"type": "TIMESTAMP"}
        assert sent["parameterValue"] == {"value": None}

    def test_an_instant_binds_as_its_utc_instant(self) -> None:
        aware = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=timezone(timedelta(hours=2)))
        kind, value = _told(column_parameter("p1", Column("c", DATETIMETZ_TYPE), aware))
        assert kind == "TIMESTAMP"
        assert value.startswith("2026-01-02 01:04:05.123456")
        naive = datetime(2026, 1, 2, 3, 4, 5)
        assert _told(column_parameter("p1", Column("c", DATETIMETZ_TYPE), naive))[1].startswith("2026-01-02 03:04:05")

    def test_a_decimal_bytes_a_bool_and_an_int_bind_as_themselves(self) -> None:
        assert _told(column_parameter("p1", Column("c", NUMERIC_TYPE, precision=12, scale=2), Decimal("12.34"))) == (
            "NUMERIC",
            "12.34",
        )
        assert _told(column_parameter("p1", Column("c", BYTES_TYPE), b"\x00\xff"))[0] == "BYTES"
        assert _told(column_parameter("p1", Column("c", BOOL_TYPE), False)) == ("BOOL", "false")
        assert _told(column_parameter("p1", Column("c", BIGINT_TYPE), 2**40)) == ("INT64", str(2**40))

    def test_a_json_value_binds_as_one_json_document(self) -> None:
        when = datetime(2026, 1, 2, tzinfo=UTC)
        kind, value = _told(column_parameter("p1", Column("c", JSONB_TYPE), {"k": [1, {"at": when}]}))
        assert kind == "JSON"
        # encoded once: the document, not a string holding a document
        assert value == '{"k": [1, {"at": "2026-01-02T00:00:00.000000+00:00"}]}'

    def test_a_json_text_is_read_as_the_document_it_spells(self) -> None:
        assert _told(column_parameter("p1", Column("c", JSONB_TYPE), '{"a": 1}'))[1] == '{"a": 1}'

    def test_a_vector_binds_as_an_array_of_floats(self) -> None:
        column = Column("c", VECTOR_TYPE, vector_dim=2)
        assert _told(column_parameter("p1", column, [0.5, 1])) == ("ARRAY<FLOAT64>", [0.5, 1.0])
        assert _told(column_parameter("p1", column, "[0.5, 1.25]")) == ("ARRAY<FLOAT64>", [0.5, 1.25])
        # BigQuery stores no null array: no vector is the empty one
        assert _told(column_parameter("p1", column, None)) == ("ARRAY<FLOAT64>", [])

    def test_a_string_list_binds_as_an_array_of_text(self) -> None:
        column = Column("c", STRING_LIST_TYPE, nullable=True)
        assert _told(column_parameter("p1", column, ["b", "a", "b"])) == ("ARRAY<STRING>", ["b", "a", "b"])
        assert _told(column_parameter("p1", column, ("a",))) == ("ARRAY<STRING>", ["a"])
        # BigQuery stores no null array: no list is the empty one
        assert _told(column_parameter("p1", column, None)) == ("ARRAY<STRING>", [])

    def test_a_string_list_refuses_a_bare_string(self) -> None:
        with pytest.raises(TypeError, match="c"):
            column_parameter("p1", Column("c", STRING_LIST_TYPE), "ab")


class TestValueParameters:
    @pytest.mark.parametrize(
        ("value", "kind"),
        [
            ("x", "STRING"),
            (True, "BOOL"),
            (7, "INT64"),
            (1.5, "FLOAT64"),
            (b"\x00", "BYTES"),
            (Decimal("1.5"), "NUMERIC"),
            (datetime(2026, 1, 2, tzinfo=UTC), "TIMESTAMP"),
            (date(2026, 1, 2), "DATE"),
            (uuid.UUID(int=1), "STRING"),
            ({"a": 1}, "JSON"),
            (["a", "b"], "ARRAY<STRING>"),
            ([1, 2], "ARRAY<INT64>"),
        ],
    )
    def test_a_value_with_no_declared_type_is_typed_by_what_it_is(self, value: Any, kind: str) -> None:
        _, (parameter,) = bound_parameters("SELECT $1", [value])
        assert _told(parameter)[0] == kind

    def test_a_none_with_no_declared_type_has_no_parameter(self) -> None:
        assert bound_parameters("SELECT $1", [None]) == ("SELECT NULL", [])

    def test_a_declared_type_wins(self) -> None:
        _, (sent,) = bound_parameters("SELECT $1::timestamptz", [None])
        assert sent.to_api_repr()["parameterType"] == {"type": "TIMESTAMP"}
        assert _told(bound_parameters("SELECT $1::jsonb", [[1, 2]])[1][0]) == ("JSON", "[1, 2]")
        assert _told(bound_parameters("SELECT $1::text[]", [[]])[1][0]) == ("ARRAY<STRING>", [])
        assert _told(bound_parameters("SELECT $1::text", [uuid.UUID(int=1)])[1][0]) == (
            "STRING",
            str(uuid.UUID(int=1)),
        )

    def test_an_empty_list_with_no_declared_type_is_refused(self) -> None:
        with pytest.raises(ValueError, match="empty list"):
            bound_parameters("SELECT $1", [[]])

    def test_a_list_of_mixed_types_is_refused(self) -> None:
        with pytest.raises(ValueError, match="one type"):
            bound_parameters("SELECT $1", [[1, "a"]])

    def test_a_value_of_no_known_type_is_refused_naming_it(self) -> None:
        with pytest.raises(TypeError, match="object"):
            bound_parameters("SELECT $1", [object()])


class TestAStatementsParameters:
    def test_a_statement_is_bound_with_one_parameter_a_placeholder(self) -> None:
        sql, parameters = bound_parameters(
            "UPDATE t SET a = $1, at = $2::timestamptz, b = $3 WHERE id = $4", ["x", None, None, 7]
        )
        assert sql == "UPDATE t SET a = @p1, at = @p2, b = NULL WHERE id = @p4"
        assert [p.name for p in parameters] == ["p1", "p2", "p4"]
        assert [_told(p)[0] for p in parameters] == ["STRING", "TIMESTAMP", "INT64"]
        assert all(isinstance(p, bigquery.ScalarQueryParameter) for p in parameters)

    def test_a_parameter_the_statement_never_names_is_refused(self) -> None:
        with pytest.raises(ValueError, match="2 parameters.*names 1"):
            bound_parameters("SELECT $1", ["a", "b"])

    def test_a_placeholder_with_no_parameter_is_refused(self) -> None:
        with pytest.raises(ValueError, match=r"\$2"):
            bound_parameters("SELECT $1, $2", ["a"])


def _registered() -> list[TableSchema]:
    things = TableSchema(
        name="things",
        primary_key="id",
        columns=[
            Column("id", UUID_TYPE),
            Column("data", JSONB_TYPE, nullable=True),
            Column("at", DATETIMETZ_TYPE, nullable=True),
            Column("n", INT_TYPE, nullable=True),
        ],
    )
    others = TableSchema(
        name="others",
        primary_key="id",
        columns=[Column("id", STRING_TYPE), Column("n", STRING_TYPE, nullable=True)],
    )
    return [things, others]


class TestAParameterTypedByItsColumn:
    def test_a_text_written_to_a_json_column_is_bound_as_json(self) -> None:
        _sql, (data, key) = bound_parameters(
            "UPDATE things SET data = $1 WHERE id = $2",
            ['{"a": 1}', "0190a3c2-0000-7000-8000-000000000001"],
            _registered(),
        )
        assert _told(data)[0] == "JSON"
        assert _told(key) == ("STRING", "0190a3c2-0000-7000-8000-000000000001")

    def test_a_null_keeps_its_columns_type_and_stays_a_parameter(self) -> None:
        sql, (at,) = bound_parameters("UPDATE things SET at = $1", [None], _registered())
        assert sql == "UPDATE things SET at = @p1"
        assert _told(at) == ("TIMESTAMP", None)

    def test_an_inserted_value_is_typed_by_its_place(self) -> None:
        key = uuid.UUID("0190a3c2-0000-7000-8000-000000000001")
        _sql, parameters = bound_parameters(
            "INSERT INTO things (id, data, n) VALUES ($1, $2, $3)", [key, {"a": 1}, None], _registered()
        )
        assert [_told(p)[0] for p in parameters] == ["STRING", "JSON", "INT64"]

    def test_an_array_compared_with_a_column_is_an_array_of_the_columns_type(self) -> None:
        keys = [uuid.UUID("0190a3c2-0000-7000-8000-000000000001"), "0190a3c2-0000-7000-8000-000000000002"]
        sql, (bound,) = bound_parameters("SELECT * FROM things WHERE id = ANY($1)", [keys], _registered())
        assert sql == "SELECT * FROM things WHERE id IN UNNEST(@p1)"
        assert _told(bound) == (
            "ARRAY<STRING>",
            ["0190a3c2-0000-7000-8000-000000000001", "0190a3c2-0000-7000-8000-000000000002"],
        )

    def test_an_empty_array_compared_with_a_column_is_bound(self) -> None:
        _sql, (bound,) = bound_parameters("SELECT * FROM things WHERE n = ANY($1)", [[]], _registered())
        assert isinstance(bound, bigquery.ArrayQueryParameter)
        assert (bound.array_type, bound.values) == ("INT64", [])

    def test_a_cast_wins_over_the_column(self) -> None:
        _sql, (bound,) = bound_parameters("SELECT * FROM things WHERE n = $1::text", ["7"], _registered())
        assert _told(bound)[0] == "STRING"

    def test_a_column_of_a_table_the_statement_does_not_name_types_nothing(self) -> None:
        _sql, (bound,) = bound_parameters("SELECT * FROM elsewhere WHERE data = $1", ["{}"], _registered())
        assert _told(bound)[0] == "STRING"

    def test_a_column_two_named_tables_type_differently_is_left_to_the_value(self) -> None:
        _sql, (bound,) = bound_parameters(
            "SELECT 1 FROM things JOIN others ON things.id = others.id WHERE n = $1", [7], _registered()
        )
        assert _told(bound)[0] == "INT64"
        sql, parameters = bound_parameters(
            "SELECT 1 FROM things JOIN others ON things.id = others.id WHERE n = $1", [None], _registered()
        )
        assert sql.endswith("WHERE n = NULL")
        assert parameters == []

    def test_a_placeholder_against_no_column_is_typed_by_its_value(self) -> None:
        _sql, (bound,) = bound_parameters("SELECT * FROM things LIMIT $1", [5], _registered())
        assert _told(bound)[0] == "INT64"

    def test_a_construct_with_no_googlesql_form_is_refused_before_it_is_bound(self) -> None:
        with pytest.raises(ValueError, match="RETURNING has no BigQuery form"):
            bound_parameters("DELETE FROM things WHERE id = $1 RETURNING id", ["x"], _registered())
