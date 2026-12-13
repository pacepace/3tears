"""the rows of one table a caller names without writing SQL.

A :class:`RowFilter` is what the filtered contracts in :mod:`threetears.core.backends.protocol` are asked with
(:class:`~threetears.core.backends.protocol.FilteredReadingStore` and its siblings). It holds conditions, one field a
kind, all of which a row must meet:

==============  ===========================================================================================
``equals``      column -> value: the column holds it; ``None`` matches a null
``among``       column -> values: the column holds one of them; no values name no row
``not_among``   column -> values: the column holds none of them; a null column never matches
``not_null``    columns that hold a value
``like_any``    column -> patterns: the column matches one (``%`` any run, ``_`` any one character, by case)
``older_than``  column -> instant: the column is null or before it
``within``      :class:`Membership`: the column holds a value another table's column holds
==============  ===========================================================================================

A store checks a filter against its registered schemas (:func:`checked`) before it builds a statement, so no name a
caller gave reaches one unchecked, and renders it through its own :class:`Spelling` (:func:`conditions`): the
engines differ in how a set of values is bound and how a pattern is matched, and in nothing else here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol

from threetears.core.backends import schema_sql
from threetears.interfaces.keyed.filters import quote_identifier

if TYPE_CHECKING:
    from threetears.core.collections.schema_backed import Column, TableSchema

__all__ = [
    "Membership",
    "PostgresSpelling",
    "RowFilter",
    "Spelling",
    "checked",
    "conditions",
]

#: the condition no row meets, as every engine here reads it
_NO_ROW: Final = "1 = 0"
_STRING_TYPE: Final = "string"
_INSTANT_TYPE: Final = "datetimetz"


def _frozen(values: Mapping[str, Any]) -> Mapping[str, Any]:
    """``values`` as a mapping nothing can change.

    :param values: the mapping a caller gave
    :ptype values: Mapping[str, Any]
    :return: a read-only copy
    :rtype: Mapping[str, Any]
    """
    return MappingProxyType(dict(values))


def _frozen_sets(values: Mapping[str, Sequence[Any]]) -> Mapping[str, tuple[Any, ...]]:
    """``values`` as a read-only mapping of tuples.

    :param values: each column's values
    :ptype values: Mapping[str, Sequence[Any]]
    :return: a read-only copy
    :rtype: Mapping[str, tuple[Any, ...]]
    :raises TypeError: when a column's values are one string, which would be read a character at a time
    """
    frozen: dict[str, tuple[Any, ...]] = {}
    for name, held in values.items():
        if isinstance(held, (str, bytes)):
            raise TypeError(f"the values of {name!r} must be a sequence of values, not one {type(held).__name__}")
        frozen[name] = tuple(held)
    return MappingProxyType(frozen)


@dataclass(frozen=True, slots=True)
class Membership:
    """the condition that a column holds a value another table's column holds.

    :param column: the filtered table's column
    :ptype column: str
    :param table: the other table, registered with the same store
    :ptype table: str
    :param select_column: the other table's column whose values are meant
    :ptype select_column: str
    :param equals: which of the other table's rows count, column -> value; every row when empty
    :ptype equals: Mapping[str, Any]
    """

    column: str
    table: str
    select_column: str
    equals: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "equals", _frozen(self.equals))


@dataclass(frozen=True, slots=True)
class RowFilter:
    """the rows of one table that meet every condition given.

    :param equals: column -> the value it holds; ``None`` matches a null
    :ptype equals: Mapping[str, Any]
    :param among: column -> the values it holds one of
    :ptype among: Mapping[str, Sequence[Any]]
    :param not_among: column -> the values it holds none of; a null column never matches
    :ptype not_among: Mapping[str, Sequence[Any]]
    :param not_null: the columns that hold a value
    :ptype not_null: Sequence[str]
    :param like_any: column -> the patterns it matches one of
    :ptype like_any: Mapping[str, Sequence[str]]
    :param older_than: column -> the instant it is null or before
    :ptype older_than: Mapping[str, datetime]
    :param within: the memberships in other tables it holds
    :ptype within: Sequence[Membership]
    :raises TypeError: when a set of values is one string
    """

    equals: Mapping[str, Any] = field(default_factory=dict)
    among: Mapping[str, Sequence[Any]] = field(default_factory=dict)
    not_among: Mapping[str, Sequence[Any]] = field(default_factory=dict)
    not_null: Sequence[str] = ()
    like_any: Mapping[str, Sequence[str]] = field(default_factory=dict)
    older_than: Mapping[str, datetime] = field(default_factory=dict)
    within: Sequence[Membership] = ()

    def __post_init__(self) -> None:
        if isinstance(self.not_null, str):
            raise TypeError("not_null must be a sequence of column names, not one str")
        object.__setattr__(self, "equals", _frozen(self.equals))
        object.__setattr__(self, "among", _frozen_sets(self.among))
        object.__setattr__(self, "not_among", _frozen_sets(self.not_among))
        object.__setattr__(self, "not_null", tuple(self.not_null))
        object.__setattr__(self, "like_any", _frozen_sets(self.like_any))
        object.__setattr__(self, "older_than", _frozen(self.older_than))
        object.__setattr__(self, "within", tuple(self.within))

    @property
    def names_every_row(self) -> bool:
        """whether the filter holds no condition, so every row of the table meets it.

        :return: True when no condition is given
        :rtype: bool
        """
        return not (
            self.equals
            or self.among
            or self.not_among
            or self.not_null
            or self.like_any
            or self.older_than
            or self.within
        )


class Spelling(Protocol):
    """how one engine writes the pieces of a condition, and the parameters it has bound for them."""

    def name(self, name: str) -> str:
        """a checked table or column name as the engine quotes it.

        :param name: the name
        :ptype name: str
        :return: the quoted name
        :rtype: str
        """
        ...

    def value(self, column: Column, value: Any) -> str:
        """bind ``value`` to compare with ``column``.

        :param column: the column compared
        :ptype column: Column
        :param value: the value, never None
        :ptype value: Any
        :return: the parameter's reference in a statement
        :rtype: str
        """
        ...

    def one_of(self, schema: TableSchema, column: Column, values: Sequence[Any]) -> str:
        """the test that ``column`` holds one of ``values``, all bound at once.

        :param schema: the column's table
        :ptype schema: TableSchema
        :param column: the column compared
        :ptype column: Column
        :param values: the values, at least one
        :ptype values: Sequence[Any]
        :return: the test, the column's name included
        :rtype: str
        """
        ...

    def matches(self, column: Column, pattern: str) -> str:
        """the test that ``column`` matches ``pattern`` by case.

        :param column: the string column compared
        :ptype column: Column
        :param pattern: the pattern, ``%`` and ``_`` its wildcards
        :ptype pattern: str
        :return: the test, the column's name included
        :rtype: str
        """
        ...


class PostgresSpelling:
    """conditions as Postgres reads them, their parameters numbered from ``first``.

    The SQLite store reads the same text (it rewrites ``$n`` and drops casts) and overrides the two pieces SQLite
    writes differently.

    :param first: the number of the first parameter bound
    :ptype first: int
    """

    def __init__(self, first: int = 1) -> None:
        self._first = first
        #: the parameters bound so far, in order
        self.params: list[Any] = []

    def _bound(self, value: Any) -> str:
        """bind ``value`` as the next parameter.

        :param value: the value as the driver takes it
        :ptype value: Any
        :return: its placeholder
        :rtype: str
        """
        self.params.append(value)
        return f"${self._first + len(self.params) - 1}"

    def name(self, name: str) -> str:
        """``name`` in double quotes.

        :param name: the name
        :ptype name: str
        :return: the quoted name
        :rtype: str
        """
        return quote_identifier(name)

    def value(self, column: Column, value: Any) -> str:
        """bind ``value`` as a write to ``column`` binds it.

        :param column: the column compared
        :ptype column: Column
        :param value: the value
        :ptype value: Any
        :return: its placeholder
        :rtype: str
        """
        return self._bound(schema_sql.normalize_write_value(column, value))

    def one_of(self, schema: TableSchema, column: Column, values: Sequence[Any]) -> str:
        """``"column" = ANY($n::type[])``, the values one array parameter.

        :param schema: the column's table
        :ptype schema: TableSchema
        :param column: the column compared
        :ptype column: Column
        :param values: the values
        :ptype values: Sequence[Any]
        :return: the test
        :rtype: str
        """
        array = schema_sql.key_array_type(schema, column.name)
        held = [schema_sql.normalize_write_value(column, value) for value in values]
        return f"{self.name(column.name)} = ANY({self._bound(held)}::{array})"

    def matches(self, column: Column, pattern: str) -> str:
        """``"column" LIKE $n``.

        :param column: the column compared
        :ptype column: Column
        :param pattern: the pattern
        :ptype pattern: str
        :return: the test
        :rtype: str
        """
        return f"{self.name(column.name)} LIKE {self._bound(pattern)}"


def _column(schema: TableSchema, name: str, *, what: str) -> Column:
    """the column ``name`` of ``schema``, which a condition compares.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param name: the column a caller named
    :ptype name: str
    :param what: the condition naming it, for the refusal
    :ptype what: str
    :return: the column
    :rtype: Column
    :raises ValueError: when the table holds no such column, or its type is one no condition compares
    """
    column = schema.get_column(name)
    if column is None:
        raise ValueError(f"{schema.name!r} has no column {name!r} for {what} to filter on")
    if schema_sql.key_array_type(schema, name) is None:
        raise ValueError(
            f"{schema.name}.{name} is a {column.column_type} column, which {what} cannot compare; "
            "a filter compares strings, numbers, booleans, instants, uuids, enums and bytes"
        )
    return column


def checked(where: RowFilter, schema: TableSchema, schema_of: Callable[[str], TableSchema | None]) -> None:
    """refuse a filter that names what the store does not hold or asks what a column cannot answer.

    :param where: the filter
    :ptype where: RowFilter
    :param schema: the filtered table's schema
    :ptype schema: TableSchema
    :param schema_of: the registered schema of a table by name, None for one not registered
    :ptype schema_of: Callable[[str], TableSchema | None]
    :return: nothing
    :rtype: None
    :raises ValueError: when a column or table is unknown, a column's type cannot be compared, a pattern is asked of
        a column that is not a string or holds a backslash, or an instant is asked of a column that is not one
    """
    for name in where.equals:
        _column(schema, name, what="equals")
    for name in where.among:
        _column(schema, name, what="among")
    for name in where.not_among:
        _column(schema, name, what="not_among")
    for name in where.not_null:
        if schema.get_column(name) is None:
            raise ValueError(f"{schema.name!r} has no column {name!r} for not_null to filter on")
    for name, patterns in where.like_any.items():
        if _column(schema, name, what="like_any").column_type != _STRING_TYPE:
            raise ValueError(f"{schema.name}.{name} is not a string column, so like_any cannot match it")
        for pattern in patterns:
            if not isinstance(pattern, str):
                raise ValueError(f"a pattern for {schema.name}.{name} must be a str, not {type(pattern).__name__}")
            if "\\" in pattern:
                raise ValueError(
                    f"the pattern {pattern!r} for {schema.name}.{name} holds a backslash, which the engines escape "
                    "differently; a pattern takes % and _ and no escape"
                )
    for name, instant in where.older_than.items():
        if _column(schema, name, what="older_than").column_type != _INSTANT_TYPE:
            raise ValueError(f"{schema.name}.{name} is not an instant column, so older_than cannot compare it")
        if not isinstance(instant, datetime):
            raise ValueError(f"older_than for {schema.name}.{name} takes a datetime, not {type(instant).__name__}")
    for membership in where.within:
        _column(schema, membership.column, what="within")
        other = schema_of(membership.table)
        if other is None:
            raise ValueError(
                f"within names the table {membership.table!r}, which has no schema registered with this store"
            )
        _column(other, membership.select_column, what="within")
        for name in membership.equals:
            _column(other, name, what="within")


def _equal(spelling: Spelling, schema: TableSchema, name: str, value: Any) -> str:
    """the test that the column ``name`` holds ``value``, a null when it is None.

    :param spelling: the engine's spelling
    :ptype spelling: Spelling
    :param schema: the column's table
    :ptype schema: TableSchema
    :param name: the column
    :ptype name: str
    :param value: the value
    :ptype value: Any
    :return: the test
    :rtype: str
    """
    quoted = spelling.name(name)
    if value is None:
        return f"{quoted} IS NULL"
    return f"{quoted} = {spelling.value(schema.column(name), value)}"


def conditions(
    where: RowFilter,
    schema: TableSchema,
    schema_of: Callable[[str], TableSchema | None],
    spelling: Spelling,
    *,
    with_equals: bool = True,
) -> list[str]:
    """each condition of a checked filter as ``spelling`` writes it, to be joined by ``AND``.

    :param where: the filter, already :func:`checked`
    :ptype where: RowFilter
    :param schema: the filtered table's schema
    :ptype schema: TableSchema
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :param spelling: the engine's spelling, which binds the parameters
    :ptype spelling: Spelling
    :param with_equals: False to leave ``equals`` out, for a reader that takes the equality filters itself
    :ptype with_equals: bool
    :return: the conditions; none for a filter that names every row
    :rtype: list[str]
    """
    written: list[str] = []
    if with_equals:
        written += [_equal(spelling, schema, name, value) for name, value in where.equals.items()]
    for name, values in where.among.items():
        written.append(spelling.one_of(schema, schema.column(name), values) if values else _NO_ROW)
    for name, values in where.not_among.items():
        if values:
            written.append(f"NOT ({spelling.one_of(schema, schema.column(name), values)})")
    written += [f"{spelling.name(name)} IS NOT NULL" for name in where.not_null]
    for name, patterns in where.like_any.items():
        column = schema.column(name)
        tests = [spelling.matches(column, pattern) for pattern in patterns]
        written.append("(" + " OR ".join(tests) + ")" if tests else _NO_ROW)
    for name, instant in where.older_than.items():
        quoted = spelling.name(name)
        written.append(f"({quoted} IS NULL OR {quoted} < {spelling.value(schema.column(name), instant)})")
    for membership in where.within:
        other = schema_of(membership.table)
        if other is None:  # checked() refused it; a filter never reaches here unchecked
            raise ValueError(f"within names the table {membership.table!r}, which has no schema registered")
        narrowed = [_equal(spelling, other, name, value) for name, value in membership.equals.items()]
        inner = (
            f"SELECT {spelling.name(membership.select_column)} FROM {spelling.name(membership.table)}"  # noqa: S608
            + (f" WHERE {' AND '.join(narrowed)}" if narrowed else "")
        )
        written.append(f"{spelling.name(membership.column)} IN ({inner})")
    return written
