"""how the BigQuery store types a column and binds a value.

BigQuery binds no parameter without a type, so every value sent is typed here: by its column's declared type when a
schema-registered operation writes it (:func:`column_parameter`), and for a raw statement (:func:`bound_parameters`)
by the first of these that names one: the cast the statement wrote on its placeholder; the registered column the
statement sets the placeholder against (``UPDATE t SET data = $1``, ``WHERE id = ANY($1)``:
:func:`~threetears.core.backends.bigquery.statement.named_columns`); the Python value itself. A ``None`` whose type
none of them names cannot be bound at all, and is written into the statement as ``NULL``.

A column's stored type (:func:`column_type`):

=================  ==================  =============================================================
declared           BigQuery            note
=================  ==================  =============================================================
uuid               ``STRING``          its canonical text
string, enum       ``STRING``          an enum's allowed values are the collection's to keep
datetimetz         ``TIMESTAMP``       an instant to the microsecond, as Postgres keeps it
jsonb              ``JSON``
bytes              ``BYTES``
int, bigint        ``INT64``
bool               ``BOOL``
numeric            ``NUMERIC``         with the declared precision and scale
date               ``DATE``            a calendar date
float              ``FLOAT64``
string_list        ``ARRAY<STRING>``   a row with no list holds the empty array
vector             ``ARRAY<FLOAT64>``
tsvector           refused             BigQuery has no text-search vector type
=================  ==================  =============================================================
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from google.cloud import bigquery

from threetears.core.backends import schema_sql
from threetears.core.backends.bigquery.statement import googlesql, named_columns, parameter_name
from threetears.interfaces.keyed.filters import each_placeholder

if TYPE_CHECKING:
    from threetears.core.collections.schema_backed import Column, TableSchema

__all__ = ["QueryParameter", "bound_parameters", "column_parameter", "column_type", "column_values_parameter"]

#: a parameter as the client sends it
QueryParameter = bigquery.ScalarQueryParameter | bigquery.ArrayQueryParameter

#: each declared column type's BigQuery type, without a precision; ``numeric`` and ``vector`` are finished in
#: :func:`column_type`
_COLUMN_TYPES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "uuid": "STRING",
        "string": "STRING",
        "enum": "STRING",
        "datetimetz": "TIMESTAMP",
        "jsonb": "JSON",
        "bytes": "BYTES",
        "int": "INT64",
        "bigint": "INT64",
        "bool": "BOOL",
        "numeric": "NUMERIC",
        "date": "DATE",
        "float": "FLOAT64",
        "string_list": "ARRAY<STRING>",
        "vector": "ARRAY<FLOAT64>",
    }
)

_ARRAY_PREFIX: Final = "ARRAY<"


def _bare_type(column: Column) -> str:
    """the BigQuery type a value of ``column`` is bound as: its stored type without a precision.

    :param column: the column
    :ptype column: Column
    :return: the type
    :rtype: str
    :raises ValueError: when BigQuery has no type for the column
    """
    found = _COLUMN_TYPES.get(column.column_type)
    if found is None:
        raise ValueError(
            f"column {column.name!r}: BigQuery has no type for a {column.column_type} column; the BigQuery store "
            f"cannot hold this table"
        )
    return found


def column_type(column: Column) -> str:
    """the BigQuery type ``column`` is stored under (the module docstring's table).

    :param column: the column
    :ptype column: Column
    :return: the type as a ``CREATE TABLE`` writes it
    :rtype: str
    :raises ValueError: when BigQuery has no type for the column
    """
    bare = _bare_type(column)
    if bare == "NUMERIC":
        # a numeric column always declares both (Column refuses one without them)
        return f"NUMERIC({column.precision}, {column.scale})"
    return bare


def _json_document(value: Any) -> Any:
    """``value`` as plain JSON data, which the client encodes once.

    :param value: a dict or list, possibly holding instants, UUIDs or decimals
    :ptype value: Any
    :return: the same document made of JSON's own types
    :rtype: Any
    """
    return json.loads(json.dumps(value, default=schema_sql.json_default))


def _scalar(kind: str, value: Any) -> Any:
    """``value`` as the client binds it under the BigQuery type ``kind``.

    :param kind: the bare BigQuery type
    :ptype kind: str
    :param value: the value; never ``None``
    :ptype value: Any
    :return: the value to hand the client
    :rtype: Any
    """
    if kind == "JSON":
        return _json_document(schema_sql.encode_jsonb(value) if isinstance(value, str) else value)
    if kind == "STRING" and isinstance(value, uuid.UUID):
        return str(value)
    if kind == "TIMESTAMP":
        return schema_sql.coerce_datetime_for_write_tz(value)
    if kind == "BYTES" and isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    return value


def _typed(name: str, kind: str, value: Any) -> QueryParameter:
    """the parameter ``name`` of BigQuery type ``kind`` holding ``value``.

    :param name: the parameter's name
    :ptype name: str
    :param kind: the BigQuery type, ``ARRAY<...>`` for an array
    :ptype kind: str
    :param value: the value, or ``None``
    :ptype value: Any
    :return: the parameter
    :rtype: QueryParameter
    """
    if kind.startswith(_ARRAY_PREFIX):
        element = kind[len(_ARRAY_PREFIX) : -1]
        values = [] if value is None else [_scalar(element, item) for item in value]
        return bigquery.ArrayQueryParameter(name, element, values)
    return bigquery.ScalarQueryParameter(name, kind, None if value is None else _scalar(kind, value))


def column_parameter(name: str, column: Column, value: Any) -> QueryParameter:
    """the parameter that binds ``value`` for ``column``, typed by the column.

    :param name: the parameter's name
    :ptype name: str
    :param column: the column the value is written to or compared with
    :ptype column: Column
    :param value: the value as the caller gave it, or ``None``
    :ptype value: Any
    :return: the parameter
    :rtype: QueryParameter
    :raises ValueError: when BigQuery has no type for the column
    """
    kind = _bare_type(column)
    if value is None:
        # BigQuery stores no null array: a vector column with no vector holds the empty array, which a read answers
        # as None
        return _typed(name, kind, None)
    if column.column_type == "vector":
        return _typed(name, kind, schema_sql.decode_vector(value))
    return _typed(name, kind, schema_sql.normalize_write_value(column, value))


def column_values_parameter(name: str, column: Column, values: Sequence[Any]) -> QueryParameter:
    """the array parameter that binds ``values`` to compare with ``column``, each typed by the column.

    :param name: the parameter's name
    :ptype name: str
    :param column: the column the values are compared with
    :ptype column: Column
    :param values: the values, none of them ``None``
    :ptype values: Sequence[Any]
    :return: the parameter
    :rtype: QueryParameter
    :raises ValueError: when BigQuery has no type for the column
    """
    held = [schema_sql.normalize_write_value(column, value) for value in values]
    return _typed(name, f"{_ARRAY_PREFIX}{_bare_type(column)}>", held)


def _value_type(value: Any) -> str:
    """the BigQuery type a Python value is bound as when nothing declares one.

    :param value: the value; never ``None``
    :ptype value: Any
    :return: the type
    :rtype: str
    :raises TypeError: when the value is of no type BigQuery binds
    :raises ValueError: when a list is empty or holds more than one type
    """
    # bool before int, datetime before date: each is a subclass of the other
    for types, kind in (
        (bool, "BOOL"),
        (int, "INT64"),
        (float, "FLOAT64"),
        (str, "STRING"),
        ((bytes, bytearray, memoryview), "BYTES"),
        (Decimal, "NUMERIC"),
        (datetime, "TIMESTAMP"),
        (date, "DATE"),
        (time, "TIME"),
        (uuid.UUID, "STRING"),
        (dict, "JSON"),
    ):
        if isinstance(value, types):
            return kind
    if isinstance(value, (list, tuple)):
        if not value:
            raise ValueError("an empty list has no type to bind it by: cast its placeholder ($1::text[])")
        kinds = {_value_type(item) for item in value}
        if len(kinds) != 1:
            raise ValueError(f"a list binds as an array of one type; this one holds {sorted(kinds)}")
        return f"{_ARRAY_PREFIX}{kinds.pop()}>"
    raise TypeError(f"the BigQuery store binds no value of type {type(value).__name__}")


def _value_parameter(name: str, value: Any, declared: str | None) -> QueryParameter | None:
    """the parameter that binds ``value`` in a raw statement.

    :param name: the parameter's name
    :ptype name: str
    :param value: the value
    :ptype value: Any
    :param declared: the BigQuery type the statement's cast named for it, or ``None``
    :ptype declared: str | None
    :return: the parameter; ``None`` for a ``None`` nothing declares a type for, which cannot be bound
    :rtype: QueryParameter | None
    :raises TypeError: when the value is of no type BigQuery binds
    :raises ValueError: when a list is empty or holds more than one type, and no type is declared
    """
    if declared is None and value is None:
        return None
    return _typed(name, declared if declared is not None else _value_type(value), value)


def _column_parameters(
    sql: str, params: Sequence[Any], schemas: Collection[TableSchema], cast: Collection[int]
) -> dict[int, QueryParameter]:
    """the parameters of a raw statement that a registered column types.

    A placeholder is typed by a column when the statement sets it against one (``named_columns``) that a registered
    table the statement names declares, and every such column is of one BigQuery type. A placeholder set against
    columns of two types, or against no registered column, is left to its value.

    :param sql: the statement, ``$n`` placeholders
    :ptype sql: str
    :param params: the parameters, ``$1`` first
    :ptype params: Sequence[Any]
    :param schemas: the registered tables' schemas
    :ptype schemas: Collection[TableSchema]
    :param cast: the numbers of the placeholders a cast types, which no column does
    :ptype cast: Collection[int]
    :return: for each placeholder number a column types, its parameter
    :rtype: dict[int, QueryParameter]
    """
    names, against = named_columns(sql)
    named = [schema for schema in schemas if schema.name in names]
    typed: dict[int, QueryParameter] = {}
    for number, columns in against.items():
        if number in cast or not named:
            continue
        found: dict[tuple[str, bool], Column] = {}
        for column_name, array in columns:
            for schema in named:
                for column in schema.columns:
                    if column.name == column_name:
                        found[(_bare_type(column), array)] = column
        if len(found) != 1:
            continue
        (kind, array), column = next(iter(found.items()))
        name = parameter_name(number)
        value = params[number - 1]
        if not array:
            typed[number] = column_parameter(name, column, value)
        elif not kind.startswith(_ARRAY_PREFIX):
            items = None if value is None else [schema_sql.normalize_write_value(column, item) for item in value]
            typed[number] = _typed(name, f"{_ARRAY_PREFIX}{kind}>", items)
    return typed


def bound_parameters(
    sql: str, params: Sequence[Any], schemas: Collection[TableSchema] = ()
) -> tuple[str, list[QueryParameter]]:
    """a raw statement written for Postgres and its positional parameters, as BigQuery takes them.

    :param sql: the statement, ``$n`` placeholders
    :ptype sql: str
    :param params: the parameters, ``$1`` first
    :ptype params: Sequence[Any]
    :param schemas: the registered tables' schemas, whose columns type the parameters the statement sets against
        them (the module docstring)
    :ptype schemas: Collection[TableSchema]
    :return: the statement in GoogleSQL, and its parameters; a ``None`` with no type is in the statement as ``NULL``
    :rtype: tuple[str, list[QueryParameter]]
    :raises ValueError: when the statement names a placeholder with no parameter, leaves a parameter unnamed, or
        holds a construct with no GoogleSQL form
    """
    named: set[int] = set()

    def seen(number: int) -> str:
        named.add(number)
        return f"${number}"

    each_placeholder(sql, seen)
    missing = sorted(number for number in named if not 1 <= number <= len(params))
    if missing:
        raise ValueError(f"the statement names ${missing[0]} and was given {len(params)} parameters: {sql!r}")
    if len(named) != len(params):
        raise ValueError(f"the statement was given {len(params)} parameters and names {len(named)}: {sql!r}")
    cast_types = googlesql(sql).cast_types
    by_column = _column_parameters(sql, params, schemas, cast_types.keys())
    parameters: list[QueryParameter] = []
    untyped_nulls: set[int] = set()
    for number, value in enumerate(params, start=1):
        parameter = by_column.get(number)
        if parameter is None:
            parameter = _value_parameter(parameter_name(number), value, cast_types.get(number))
        if parameter is None:
            untyped_nulls.add(number)
        else:
            parameters.append(parameter)
    return googlesql(sql, untyped_nulls=untyped_nulls).sql, parameters
