"""the rows of one table a caller names without writing SQL.

A :class:`RowFilter` is what the filtered contracts in :mod:`threetears.core.backends.protocol` are asked with
(:class:`~threetears.core.backends.protocol.FilteredReadingStore` and its siblings). It holds conditions, one field a
kind, all of which a row must meet:

==============  ===========================================================================================
``equals``      column -> value: the column holds it; ``None`` matches a null
``among``       column -> values: the column holds one of them, a ``None`` among them matching a null; no values
                name no row
``not_among``   column -> values: the column holds none of them; a null column never matches, so no values (or
                only ``None``) name every row whose column holds a value
``not_null``    columns that hold a value
``like_any``    column -> patterns: the column matches one (``%`` any run, ``_`` any one character, by case)
``older_than``  column -> instant: the column is null or before it
``within``      :class:`Membership`: the column holds a value another table's column holds
==============  ===========================================================================================

A store checks a filter against its registered schemas (:func:`checked`) before it builds a statement, so no name a
caller gave reaches one unchecked, and renders it through its own spelling (:func:`conditions`): the
engines differ in how a set of values is bound and how a pattern is matched, and in nothing else here.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol

from threetears.core.backends import schema_sql
from threetears.core.keyset import keyset_pages
from threetears.interfaces.keyed.filters import Fragment, quote_identifier

if TYPE_CHECKING:
    from threetears.core.collections.schema_backed import Column, TableSchema

__all__ = [
    "Membership",
    "PostgresSpelling",
    "RowFilter",
    "checked",
    "conditions",
    "delete_named",
    "filters_to_delete",
    "nearest_checked",
    "newest_checked",
    "projected",
    "read_where",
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
    :param among: column -> the values it holds one of; ``None`` among them matches a null
    :ptype among: Mapping[str, Sequence[Any]]
    :param not_among: column -> the values it holds none of; a null column never matches, ``None`` among them or not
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


class _Spelling(Protocol):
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
        self.params: tuple[Any, ...] = ()

    def bind(self, value: Any) -> str:
        """bind ``value`` as the next parameter.

        :param value: the value as the driver takes it
        :ptype value: Any
        :return: its placeholder
        :rtype: str
        """
        self.params = (*self.params, value)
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
        return self.bind(schema_sql.normalize_write_value(column, value))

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
        return f"{self.name(column.name)} = ANY({self.bind(held)}::{array})"

    def matches(self, column: Column, pattern: str) -> str:
        """``"column" LIKE $n``.

        :param column: the column compared
        :ptype column: Column
        :param pattern: the pattern
        :ptype pattern: str
        :return: the test
        :rtype: str
        """
        return f"{self.name(column.name)} LIKE {self.bind(pattern)}"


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
            "a filter compares strings, whole and decimal numbers, booleans, instants, calendar dates, uuids, enums "
            "and bytes (a float compares inexactly, and differently on each store)"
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


def _equal(spelling: _Spelling, schema: TableSchema, name: str, value: Any) -> str:
    """the test that the column ``name`` holds ``value``, a null when it is None.

    :param spelling: the engine's spelling
    :ptype spelling: _Spelling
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


def _held_values(values: Sequence[Any]) -> tuple[list[Any], bool]:
    """``values`` without ``None``, and whether a ``None`` was among them.

    A ``None`` names the null, as it does in ``equals``. It is never bound into a set: ``x IN (..., NULL)`` is
    null for every ``x`` the set does not hold, so ``NOT`` of it is never true, and BigQuery binds no array that
    holds a null.

    :param values: the values a set condition was given
    :ptype values: Sequence[Any]
    :return: the values that are not None, in order, and whether one was None
    :rtype: tuple[list[Any], bool]
    """
    held = [value for value in values if value is not None]
    return held, len(held) < len(values)


def _among(spelling: _Spelling, schema: TableSchema, name: str, values: Sequence[Any]) -> str:
    """the test that the column ``name`` holds one of ``values``, a ``None`` among them naming the null.

    :param spelling: the engine's spelling
    :ptype spelling: _Spelling
    :param schema: the column's table
    :ptype schema: TableSchema
    :param name: the column
    :ptype name: str
    :param values: the values
    :ptype values: Sequence[Any]
    :return: the test; no row's when no value is given
    :rtype: str
    """
    held, null = _held_values(values)
    tests = [spelling.one_of(schema, schema.column(name), held)] if held else []
    if null:
        tests.append(f"{spelling.name(name)} IS NULL")
    if not tests:
        return _NO_ROW
    return tests[0] if len(tests) == 1 else "(" + " OR ".join(tests) + ")"


def _not_among(spelling: _Spelling, schema: TableSchema, name: str, values: Sequence[Any]) -> str:
    """the test that the column ``name`` holds a value and none of ``values``.

    A null column never matches, with values or with none, ``None`` among them or not: a filter that names a
    column is a condition on its value.

    :param spelling: the engine's spelling
    :ptype spelling: _Spelling
    :param schema: the column's table
    :ptype schema: TableSchema
    :param name: the column
    :ptype name: str
    :param values: the values
    :ptype values: Sequence[Any]
    :return: the test
    :rtype: str
    """
    held, _ = _held_values(values)
    if not held:
        return f"{spelling.name(name)} IS NOT NULL"
    # NOT of a set test is null for a null column, so such a row is left out, as the None asked
    return f"NOT ({spelling.one_of(schema, schema.column(name), held)})"


def conditions(
    where: RowFilter,
    schema: TableSchema,
    schema_of: Callable[[str], TableSchema | None],
    spelling: _Spelling,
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
    :ptype spelling: _Spelling
    :param with_equals: False to leave ``equals`` out, for a reader that takes the equality filters itself
    :ptype with_equals: bool
    :return: the conditions; none for a filter that names every row
    :rtype: list[str]
    """
    written: list[str] = []
    if with_equals:
        written += [_equal(spelling, schema, name, value) for name, value in where.equals.items()]
    for name, values in where.among.items():
        written.append(_among(spelling, schema, name, values))
    for name, values in where.not_among.items():
        written.append(_not_among(spelling, schema, name, values))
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


def projected(schema: TableSchema, columns: Sequence[str] | None) -> list[str]:
    """the columns a filtered read answers: those asked for, or every declared one.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param columns: the columns asked for, or None for all
    :ptype columns: Sequence[str] | None
    :return: the column names, in the order asked
    :rtype: list[str]
    :raises ValueError: when none is asked for, or one is not a column of the table
    """
    if columns is None:
        return [column.name for column in schema.columns]
    if isinstance(columns, str):
        raise ValueError("columns must be a sequence of column names, not one str")
    names = list(columns)
    if not names:
        raise ValueError(f"a read of {schema.name!r} must ask for at least one column")
    for name in names:
        if schema.get_column(name) is None:
            raise ValueError(f"{schema.name!r} has no column {name!r} to read")
    return names


def newest_checked(schema: TableSchema, newest_by: str, limit: int | None, most: int) -> None:
    """refuse a newest-first read the store cannot answer in one statement.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param newest_by: the column the rows are ordered by, newest first
    :ptype newest_by: str
    :param limit: the most rows asked for
    :ptype limit: int | None
    :param most: the most rows one statement of the store answers
    :ptype most: int
    :return: nothing
    :rtype: None
    :raises ValueError: when the column is unknown or cannot be ordered, no limit is given, or it passes ``most``
    """
    _column(schema, newest_by, what="newest_by")
    if limit is None:
        raise ValueError(f"a newest-first read of {schema.name!r} needs a limit: it is one statement, never paged")
    if limit > most:
        raise ValueError(
            f"a newest-first read of {schema.name!r} answers at most {most} rows in its one statement, not {limit}"
        )


async def read_where(
    reader: Any,
    schema: TableSchema,
    schema_of: Callable[[str], TableSchema | None],
    where: RowFilter,
    *,
    spelling: Callable[[], PostgresSpelling],
    columns: Sequence[str] | None,
    newest_by: str | None,
    limit: int | None,
    page_size: int,
    table: str | None,
) -> list[dict[str, Any]]:
    """the rows of a table a filter names, read as the Postgres and the SQLite store read them.

    In key order the read is paged by the declared index the equality conditions lead
    (:meth:`TableSchema.keyset_order`), ``page_size`` rows a statement, as a scan is; with a limit it is paged by the
    primary key, so the rows a limit keeps are the first by the key, on every store. Newest first it is one statement.

    :param reader: what runs the statements: the store, or a caller's connection of it
    :ptype reader: Any
    :param schema: the table's schema
    :ptype schema: TableSchema
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :param where: the filter
    :ptype where: RowFilter
    :param spelling: makes the store's spelling, its parameters numbered from ``$1``
    :ptype spelling: Callable[[], PostgresSpelling]
    :param columns: the columns to answer, or None for every declared one
    :ptype columns: Sequence[str] | None
    :param newest_by: a column to order by, newest first and a null last, or None for key order
    :ptype newest_by: str | None
    :param limit: the most rows to answer, or None for all (key order only)
    :ptype limit: int | None
    :param page_size: the most rows one statement of the store answers
    :ptype page_size: int
    :param table: the table as the pager is told it (a versioned or stamped table's live rows), or None
    :ptype table: str | None
    :return: the rows, read-coerced, holding the columns asked for
    :rtype: list[dict[str, Any]]
    :raises ValueError: when the filter, a column or the limit is refused
    """
    checked(where, schema, schema_of)
    names = projected(schema, columns)
    if limit is not None and limit < 1:
        raise ValueError(f"a read of {schema.name!r} with a limit asks for at least one row, not {limit}")
    source = f"FROM {quote_identifier(schema.name)}"
    if newest_by is not None:
        newest_checked(schema, newest_by, limit, page_size)
        if schema.row_epoch is not None:
            raise ValueError(
                f"{schema.name!r} keeps a row epoch, and a newest-first read is not offered on such a table"
            )
        whole = spelling()
        written = conditions(where, schema, schema_of, whole)
        order = ", ".join(quote_identifier(name) for name in schema.pk_columns)
        statement = (
            f"SELECT {schema_sql.build_select_column_list(schema, names)} {source}"  # noqa: S608 - checked names
            + (f" WHERE {' AND '.join(written)}" if written else "")
            + f" ORDER BY {quote_identifier(newest_by)} DESC NULLS LAST, {order} LIMIT {int(limit or 0)}"
        )
        return [schema_sql.coerce_row(schema, dict(row)) for row in await reader.fetch(statement, *whole.params)]
    # the pager takes the equality filters itself, to page by the index they lead; it compares each with ``=``, which
    # no null meets, so a filter on a null is written beside them
    pinned = {
        name: schema_sql.normalize_write_value(schema.column(name), value)
        for name, value in where.equals.items()
        if value is not None
    }
    # every row named is read in the order of the index the equality filters lead, so no page sorts the rows the
    # filters leave; a limited read answers the first rows by the primary key, which every store reads in, so a
    # limit names the same rows on each
    order_by = schema.keyset_order(pinned) if limit is None else schema.pk_columns
    selected = names + [name for name in order_by if name not in names]
    rest = spelling()
    written = [f"{rest.name(name)} IS NULL" for name, value in where.equals.items() if value is None]
    written += conditions(where, schema, schema_of, rest, with_equals=False)
    rows: list[dict[str, Any]] = []
    pages = keyset_pages(
        reader,
        f"SELECT {schema_sql.build_select_column_list(schema, selected)} {source}",  # noqa: S608 - checked names
        list(order_by),
        where=pinned,
        page_size=page_size if limit is None else min(page_size, limit),
        conditions=[Fragment(sql="(" + " AND ".join(written) + ")", params=rest.params)] if written else [],
        lead_array=schema.hashed_lead_array(order_by),
        table=table,
    )
    async with aclosing(pages) as read:
        async for page in read:
            rows.extend(page)
            if limit is not None and len(rows) >= limit:
                break
    kept = rows if limit is None else rows[:limit]
    return [schema_sql.coerce_row(schema, {name: row[name] for name in names}) for row in kept]


def filters_to_delete(
    where: RowFilter | Sequence[RowFilter],
    schema: TableSchema,
    schema_of: Callable[[str], TableSchema | None],
) -> list[RowFilter]:
    """the filters a delete was given, each checked, none of them naming every row.

    :param where: one filter, or several whose rows all go
    :ptype where: RowFilter | Sequence[RowFilter]
    :param schema: the table's schema
    :ptype schema: TableSchema
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :return: the filters, in the order given
    :rtype: list[RowFilter]
    :raises ValueError: when a filter is refused (:func:`checked`) or holds no condition
    """
    filters = [where] if isinstance(where, RowFilter) else list(where)
    for one in filters:
        checked(one, schema, schema_of)
        if one.names_every_row:
            raise ValueError(
                f"a delete from {schema.name!r} by a filter with no condition would empty the table; "
                "that is truncate, asked for by name"
            )
    return filters


#: the referential actions by which deleting a referenced row changes the rows that reference it
_CHANGING_ACTIONS: Final = frozenset({"CASCADE", "SET NULL"})


def _deletes_reach(start: str, table: str, schema_of: Callable[[str], TableSchema | None]) -> bool:
    """whether deleting rows of ``table`` can delete rows of ``start``: it is ``table``, or a foreign key it declares
    ``ON DELETE CASCADE`` references a table such a delete reaches.

    :param start: the table asked about
    :ptype start: str
    :param table: the table deleted from
    :ptype table: str
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :return: whether its rows can go with the delete
    :rtype: bool
    """
    seen: set[str] = set()
    waiting = [start]
    while waiting:
        name = waiting.pop()
        if name == table:
            return True
        if name in seen:
            continue
        seen.add(name)
        schema = schema_of(name)
        if schema is not None:
            waiting.extend(fk.ref_table for fk in schema.foreign_keys if fk.on_delete == "CASCADE")
    return False


def _judged_by_the_delete(where: RowFilter, table: str, schema_of: Callable[[str], TableSchema | None]) -> bool:
    """whether a delete from ``table`` can change which rows ``where`` names while it runs: a membership in
    ``table`` itself, or in a table whose declared foreign keys delete or null its rows when a row the delete reaches
    goes (``ON DELETE CASCADE`` / ``SET NULL``). Every other condition reads the row's own columns, or a table the
    delete leaves as it was.

    :param where: the filter
    :ptype where: RowFilter
    :param table: the table deleted from
    :ptype table: str
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :return: whether the filter must be read before any row is deleted
    :rtype: bool
    """
    for membership in where.within:
        if membership.table == table:
            return True
        other = schema_of(membership.table)
        if other is not None and any(
            fk.on_delete in _CHANGING_ACTIONS and _deletes_reach(fk.ref_table, table, schema_of)
            for fk in other.foreign_keys
        ):
            return True
    return False


async def delete_named(
    store: Any,
    table: str,
    key: Sequence[str],
    filters: Sequence[RowFilter],
    conn: Any,
    *,
    page: int,
    schema_of: Callable[[str], TableSchema | None],
    delete_keys: Callable[[list[tuple[Any, ...]]], Awaitable[int]],
) -> int:
    """delete the rows ``filters`` name from ``table`` on ``conn``, a page of keys a ``delete_keys`` call; the rows
    deleted.

    WHY two ways: a filter the delete can change (:func:`_judged_by_the_delete`: a row whose parent in the same table
    is named) read after an earlier page or filter went judges what the delete left, and loses the rows whose parent
    went first. So the key of every row such a filter names is read before any row is deleted, each filter judging
    the rows as they were when the delete began, and held, only the keys, until they are deleted. Every other filter
    names the same rows however much was deleted before it, so it is read and deleted a page at a time, holding one
    page of keys, however many rows it names.

    :param store: the store, whose ``fetch_where`` reads each filter a page a statement
    :ptype store: Any
    :param table: the table
    :ptype table: str
    :param key: its primary-key columns, in declared order
    :ptype key: Sequence[str]
    :param filters: the filters, each checked and holding a condition
    :ptype filters: Sequence[RowFilter]
    :param conn: the connection whose transaction holds the delete
    :ptype conn: Any
    :param page: the most keys one ``delete_keys`` call is given, and one read of a filter answers
    :ptype page: int
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :param delete_keys: deletes the rows of the keys given (each key's values in ``key``'s order) on ``conn``; the
        rows deleted
    :ptype delete_keys: Callable[[list[tuple[Any, ...]]], Awaitable[int]]
    :return: the rows deleted
    :rtype: int
    """
    columns = list(key)
    judged = [_judged_by_the_delete(one, table, schema_of) for one in filters]
    held: dict[tuple[Any, ...], None] = {}
    for one in (one for one, first in zip(filters, judged, strict=True) if first):
        for row in await store.fetch_where(table, one, columns=columns, conn=conn):
            held.setdefault(tuple(row[column] for column in columns), None)
    named = list(held)
    deleted = 0
    for start in range(0, len(named), page):
        deleted += await delete_keys(named[start : start + page])
    for one in (one for one, first in zip(filters, judged, strict=True) if not first):
        while True:
            rows = await store.fetch_where(table, one, columns=columns, limit=page, conn=conn)
            if rows:
                deleted += await delete_keys([tuple(row[column] for column in columns) for row in rows])
            if len(rows) < page:
                break
    return deleted


#: the distances a nearest-vector read orders by
_DISTANCES: Final[frozenset[str]] = frozenset({"cosine", "euclidean"})
_VECTOR_TYPE: Final = "vector"
#: the index methods that answer a nearest-vector read: pgvector's two, and YugabyteDB's
_NEAREST_INDEXES: Final[frozenset[str]] = frozenset({"hnsw", "ivfflat", "ybhnsw"})


def nearest_checked(
    schema: TableSchema,
    schema_of: Callable[[str], TableSchema | None],
    column: str,
    vector: Sequence[float],
    where: RowFilter,
    *,
    limit: int,
    distance: str,
    most: int,
) -> list[float]:
    """refuse a nearest-vector read a store cannot answer the same on every engine; the query vector as floats.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :param column: the vector column the rows are ranked by
    :ptype column: str
    :param vector: the vector the rows are nearest to
    :ptype vector: Sequence[float]
    :param where: the filter the rows are read within
    :ptype where: RowFilter
    :param limit: the most rows asked for
    :ptype limit: int
    :param distance: the distance asked for
    :ptype distance: str
    :param most: the most rows one statement of the store answers
    :ptype most: int
    :return: the query vector
    :rtype: list[float]
    :raises ValueError: when the filter is refused (:func:`checked`) or pins no column by a value; the column is not
        a vector column of the table, or the table declares no vector index of it; the vector is not the column's
        width, holds a value that is not a finite number, or is all zeros under cosine; the distance is unknown;
        or the limit is under one or past a page
    """
    checked(where, schema, schema_of)
    held = schema.get_column(column)
    if held is None or held.column_type != _VECTOR_TYPE:
        raise ValueError(f"{schema.name!r} has no vector column {column!r} to read the nearest rows by")
    if not any(index.using in _NEAREST_INDEXES and index.columns[:1] == (column,) for index in schema.indexes):
        raise ValueError(
            f"{schema.name!r} declares no vector index of {column!r} (one of {sorted(_NEAREST_INDEXES)}), and a "
            "nearest read without one compares every row the filter names"
        )
    if distance not in _DISTANCES:
        raise ValueError(f"a nearest read's distance is one of {sorted(_DISTANCES)}, got {distance!r}")
    if not 1 <= limit <= most:
        raise ValueError(f"a nearest read of {schema.name!r} asks for 1 to {most} rows, not {limit}")
    if not any(value is not None for value in where.equals.values()):
        raise ValueError(
            f"a nearest read of {schema.name!r} is pinned: its filter names at least one column by a value in equals"
        )
    query = [float(value) for value in vector]
    if len(query) != held.vector_dim:
        raise ValueError(
            f"{schema.name}.{column} holds {held.vector_dim}-wide vectors, and the vector asked about is "
            f"{len(query)} wide"
        )
    if not all(math.isfinite(value) for value in query):
        raise ValueError(f"the vector asked about for {schema.name}.{column} holds a value that is not a finite number")
    if distance == "cosine" and not any(query):
        raise ValueError(
            f"a vector of zeros has no direction, so no row of {schema.name!r} is a cosine distance from it"
        )
    return query
