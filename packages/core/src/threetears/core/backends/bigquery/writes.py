"""the statements the BigQuery store reads and writes a schema-registered table with.

The Postgres store writes a row with ``INSERT ... ON CONFLICT``; GoogleSQL has no such clause, so the same writes are
``MERGE`` statements here. Which shape a write takes, which columns it inserts and which it sets are decided by
:mod:`~threetears.core.backends.schema_sql`, the rules every SQL store shares; only the dialect is this module's.

BigQuery enforces no key and lets two statements insert one key at once, so a write is more than its statement
(:class:`Write`):

* a write that could insert a row, or change a column a unique constraint covers, runs in a transaction that first
  updates the table's lock row (:func:`~threetears.core.backends.bigquery.ddl.lock_update`). Two such transactions
  on one table collide: BigQuery ends the later one, and the store runs it again.
* a table that raises on a held key is checked for the key before the insert; unique constraints and unique indexes
  are checked after the write, among the rows the write named. A check that fails stops the transaction with the
  text :func:`~threetears.core.backends.bigquery.errors.unique_violation_text` builds, and nothing is kept.
* a fenced update of a table with no unique constraint, and a delete, are one statement and need neither.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from threetears.core.backends import schema_sql
from threetears.core.backends.bigquery.ddl import declared_unique, lock_update
from threetears.core.backends.bigquery.errors import not_null_violation, unique_violation, unique_violation_text
from threetears.core.backends.bigquery.statement import parameter_name, quoted_name, string_literal
from threetears.core.backends.bigquery.values import QueryParameter, column_parameter, column_values_parameter
from threetears.core.backends.row_filter import RowFilter, conditions, filters_to_delete

if TYPE_CHECKING:
    from threetears.core.collections.schema_backed import Column, TableSchema

__all__ = [
    "Write",
    "bulk_writes",
    "delete_where_writes",
    "NEAREST_DISTANCE",
    "delete_write",
    "nearest_statement",
    "fetch_statement",
    "ordered_write",
    "scan_statement",
    "upsert_write",
    "where_statement",
]

_TARGET: Final = "tt3_t"
_SOURCE: Final = "tt3_s"
_ROWS: Final = "tt3_rows"
#: in a uniqueness check, a row the write named and another row of the table
_WRITTEN: Final = "tt3_w"
_OTHER: Final = "tt3_o"
#: the most parameters one job of a bulk write binds; BigQuery takes 10,000 a query
_MOST_JOB_PARAMETERS: Final = 8000
#: the most bytes of values one job of a bulk write carries; BigQuery takes a request of 10 MB
_MOST_JOB_BYTES: Final = 6 * 1024 * 1024
_L2_EPOCH: Final = "l2_epoch"
#: the name each row of a nearest-vector read carries its distance under
NEAREST_DISTANCE: Final = "_tt3_distance"
_L2_REVISION: Final = "l2_revision"


@dataclass(frozen=True, slots=True)
class Write:
    """one write to a table: its statements, and what must hold around them."""

    #: the table written
    table: str
    #: the statements that write, in order; the rows the write affected are theirs together
    statements: tuple[str, ...]
    #: every parameter the statements and checks name
    parameters: tuple[QueryParameter, ...]
    #: whether the write runs in a transaction holding the table's lock row
    locked: bool = False
    #: checks run before the statements, each raising when it fails
    before: tuple[str, ...] = ()
    #: checks run after the statements, each raising when it fails
    after: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.locked and (len(self.statements) != 1 or self.before or self.after):
            raise ValueError("a write that holds no lock is one statement with no checks")

    def script(self, *, transaction: bool) -> str:
        """the write as one script, answering one row whose ``n`` is the rows it affected.

        :param transaction: whether the script opens and commits its own transaction; ``False`` inside a
            transaction the caller holds
        :ptype transaction: bool
        :return: the script
        :rtype: str
        """
        lines = [f"DECLARE {_ROWS} INT64 DEFAULT 0;"]
        if transaction:
            lines.append("BEGIN TRANSACTION;")
        lines.append(f"{lock_update(self.table)};")
        lines.extend(self.before)
        for statement in self.statements:
            lines.append(f"{statement};")
            lines.append(f"SET {_ROWS} = {_ROWS} + @@row_count;")
        lines.extend(self.after)
        if transaction:
            lines.append("COMMIT TRANSACTION;")
        lines.append(f"SELECT {_ROWS} AS n;")
        return "\n".join(lines)


class _Binder:
    """the parameters of one job, named in the order they are bound."""

    def __init__(self) -> None:
        self.parameters: tuple[QueryParameter, ...] = ()

    def bind(self, column: Column, value: Any) -> str:
        """bind ``value`` for ``column``.

        :param column: the column the value is written to or compared with
        :ptype column: Column
        :param value: the value
        :ptype value: Any
        :return: the parameter's reference in a statement (``@p3``)
        :rtype: str
        """
        name = parameter_name(len(self.parameters) + 1)
        self.parameters = (*self.parameters, column_parameter(name, column, value))
        return f"@{name}"

    def bind_all(self, column: Column, values: Sequence[Any]) -> str:
        """bind ``values`` as one array to compare with ``column``.

        :param column: the column the values are compared with
        :ptype column: Column
        :param values: the values
        :ptype values: Sequence[Any]
        :return: the array parameter's reference in a statement
        :rtype: str
        """
        name = parameter_name(len(self.parameters) + 1)
        self.parameters = (*self.parameters, column_values_parameter(name, column, values))
        return f"@{name}"


class _FilterSpelling:
    """a row filter's conditions as GoogleSQL writes them, the spelling
    :func:`~threetears.core.backends.row_filter.conditions` asks.

    :param binder: the job's parameters
    :ptype binder: _Binder
    """

    def __init__(self, binder: _Binder) -> None:
        self._binder = binder

    def name(self, name: str) -> str:
        """``name`` in backticks.

        :param name: the name
        :ptype name: str
        :return: the quoted name
        :rtype: str
        """
        return quoted_name(name)

    def value(self, column: Column, value: Any) -> str:
        """bind ``value``, typed by ``column``.

        :param column: the column compared
        :ptype column: Column
        :param value: the value
        :ptype value: Any
        :return: the parameter's reference
        :rtype: str
        """
        return self._binder.bind(column, value)

    def one_of(self, schema: TableSchema, column: Column, values: Sequence[Any]) -> str:
        """```column` IN UNNEST(@pN)``, the values one array parameter.

        :param schema: the column's table
        :ptype schema: TableSchema
        :param column: the column compared
        :ptype column: Column
        :param values: the values
        :ptype values: Sequence[Any]
        :return: the test
        :rtype: str
        """
        return f"{quoted_name(column.name)} IN UNNEST({self._binder.bind_all(column, values)})"

    def matches(self, column: Column, pattern: str) -> str:
        """```column` LIKE @pN``.

        :param column: the column compared
        :ptype column: Column
        :param pattern: the pattern
        :ptype pattern: str
        :return: the test
        :rtype: str
        """
        return f"{quoted_name(column.name)} LIKE {self._binder.bind(column, pattern)}"


def _written(binder: _Binder, schema: TableSchema, column: Column, value: Any) -> str:
    """bind ``value`` as what a write stores in ``column``, refusing a null the column may not hold.

    BigQuery refuses a null only in a column stored as required, and a column added to a stored table is never
    stored so; the declaration is what a write is held to, as on Postgres.

    :param binder: the job's parameters
    :ptype binder: _Binder
    :param schema: the table's schema
    :ptype schema: TableSchema
    :param column: the column written
    :ptype column: Column
    :param value: the value
    :ptype value: Any
    :return: the parameter's reference in a statement
    :rtype: str
    :raises asyncpg.NotNullViolationError: when the value is null and the column is a key's or not nullable
    """
    if value is None and (not column.nullable or column.name in schema.pk_columns):
        raise not_null_violation(column.name)
    return binder.bind(column, value)


def _key_match(schema: TableSchema, left: str, right: str) -> str:
    """the condition that two relations' rows hold one key.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param left: one relation's alias
    :ptype left: str
    :param right: the other's
    :ptype right: str
    :return: the condition
    :rtype: str
    """
    return " AND ".join(f"{left}.{quoted_name(name)} = {right}.{quoted_name(name)}" for name in schema.pk_columns)


def _key_is(schema: TableSchema, references: Mapping[str, str]) -> str:
    """the condition that a row of the table holds the key ``references`` binds.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param references: each key column's parameter reference
    :ptype references: Mapping[str, str]
    :return: the condition, in parentheses
    :rtype: str
    """
    return "(" + " AND ".join(f"{quoted_name(name)} = {references[name]}" for name in schema.pk_columns) + ")"


def _raise(constraint: str) -> str:
    """the statement that stops a script for a violation of ``constraint``.

    :param constraint: the constraint's name
    :ptype constraint: str
    :return: the statement
    :rtype: str
    """
    return f"RAISE USING MESSAGE = {string_literal(unique_violation_text(constraint))};"


def _key_free_check(schema: TableSchema, keys: Sequence[Mapping[str, str]]) -> str:
    """the check, run before an insert that raises on a held key, that none of ``keys`` is held.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param keys: each written row's key, as parameter references
    :ptype keys: Sequence[Mapping[str, str]]
    :return: the check
    :rtype: str
    """
    held = " OR ".join(_key_is(schema, key) for key in keys)
    table = quoted_name(schema.name)
    return f"IF EXISTS (SELECT 1 FROM {table} WHERE {held}) THEN {_raise(f'{schema.name}_pkey')} END IF;"  # noqa: S608 - registered names


def _unique_checks(schema: TableSchema, keys: Sequence[Mapping[str, str]]) -> tuple[str, ...]:
    """the checks, run after a write, that no row it named shares a unique value with another.

    One for each unique constraint and unique index. A value is shared when two rows hold it and, for a partial
    index, both meet its condition; a null is shared only where the index declares nulls not distinct. Rows the
    write did not name are not judged, so a duplicate another path left in the table fails no later write.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param keys: each written row's key, as parameter references
    :ptype keys: Sequence[Mapping[str, str]]
    :return: the checks (none for a table that declares nothing unique)
    :rtype: tuple[str, ...]
    """
    declared = declared_unique(schema)
    if not declared:
        return ()
    table = quoted_name(schema.name)
    written = " OR ".join(_key_is(schema, key) for key in keys)
    another = f"NOT ({_key_match(schema, _OTHER, _WRITTEN)})"
    checks = []
    for name, columns, where, nulls_not_distinct in declared:
        quoted = [quoted_name(column) for column in columns]
        # a null equals nothing, so two nulls are one value only where their JSON text is compared
        same = " AND ".join(
            f"TO_JSON_STRING({_OTHER}.{column}) = TO_JSON_STRING({_WRITTEN}.{column})"
            if nulls_not_distinct
            else f"{_OTHER}.{column} = {_WRITTEN}.{column}"
            for column in quoted
        )
        # a bare column name is the nearest relation's: the written row's outside, the other row's inside
        judged = "" if where is None else f" AND ({where})"
        checks.append(
            f"IF EXISTS (SELECT 1 FROM {table} AS {_WRITTEN} WHERE ({written}){judged} AND EXISTS ("  # noqa: S608 - registered names
            f"SELECT 1 FROM {table} AS {_OTHER} WHERE {same} AND {another}{judged})) "
            f"THEN {_raise(name)} END IF;"
        )
    return tuple(checks)


def _source(binder: _Binder, schema: TableSchema, columns: Sequence[Column], rows: Sequence[dict[str, Any]]) -> str:
    """the rows a ``MERGE`` or an ``INSERT`` writes, as a query of their bound values.

    :param binder: the job's parameters
    :ptype binder: _Binder
    :param schema: the table's schema
    :ptype schema: TableSchema
    :param columns: the columns every row supplies
    :ptype columns: Sequence[Column]
    :param rows: the rows
    :ptype rows: Sequence[dict[str, Any]]
    :return: the query, one ``SELECT`` a row
    :rtype: str
    :raises KeyError: when a row lacks a column that may not be null
    """
    selects = []
    for row in rows:
        values = ", ".join(
            f"{_written(binder, schema, column, schema_sql.pull_value(schema, row, column))} "
            f"AS {quoted_name(column.name)}"
            for column in columns
        )
        selects.append(f"SELECT {values}")
    return " UNION ALL ".join(selects)


def _insert_clause(columns: Sequence[Column]) -> str:
    """a ``MERGE``'s insert of the source row.

    :param columns: the columns the source supplies
    :ptype columns: Sequence[Column]
    :return: the clause
    :rtype: str
    """
    names = ", ".join(quoted_name(column.name) for column in columns)
    values = ", ".join(f"{_SOURCE}.{quoted_name(column.name)}" for column in columns)
    return f"WHEN NOT MATCHED THEN INSERT ({names}) VALUES ({values})"


def _set_clause(mutable: Sequence[Column], named: Sequence[str]) -> str:
    """the ``SET`` list of a ``MERGE``'s update: the columns the row names, from the source.

    When the row names none, the first mutable column is set to its stored value: the held row is still updated
    (one row affected) and nothing in it changes, as the Postgres store's upsert does.

    :param mutable: the mutable columns the source supplies; at least one
    :ptype mutable: Sequence[Column]
    :param named: the columns to set
    :ptype named: Sequence[str]
    :return: the list
    :rtype: str
    """
    if named:
        return ", ".join(f"{quoted_name(name)} = {_SOURCE}.{quoted_name(name)}" for name in named)
    first = quoted_name(mutable[0].name)
    return f"{first} = {_TARGET}.{first}"


def _merge(schema: TableSchema, source: str, clauses: Sequence[str]) -> str:
    """a ``MERGE`` of ``source`` into the table by its key.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param source: the source query
    :ptype source: str
    :param clauses: its ``WHEN`` clauses
    :ptype clauses: Sequence[str]
    :return: the statement
    :rtype: str
    """
    return (
        f"MERGE {quoted_name(schema.name)} AS {_TARGET} USING ({source}) AS {_SOURCE} "
        f"ON {_key_match(schema, _TARGET, _SOURCE)} {' '.join(clauses)}"
    )


def _mutable_emitted(schema: TableSchema, columns: Sequence[Column]) -> list[Column]:
    """the mutable columns among ``columns``, in declared order.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param columns: the columns a write supplies
    :ptype columns: Sequence[Column]
    :return: those an update may set
    :rtype: list[Column]
    """
    emitted = {column.name for column in columns}
    return [column for column in schema.mutable_columns() if column.name in emitted]


def _row_key(binder: _Binder, schema: TableSchema, row: dict[str, Any]) -> dict[str, str]:
    """bind ``row``'s key.

    :param binder: the job's parameters
    :ptype binder: _Binder
    :param schema: the table's schema
    :ptype schema: TableSchema
    :param row: a row or a key, by column
    :ptype row: dict[str, Any]
    :return: each key column's parameter reference
    :rtype: dict[str, str]
    """
    return {
        name: binder.bind(schema.column(name), schema_sql.pull_value(schema, row, schema.column(name)))
        for name in schema.pk_columns
    }


def _update_under_fence(schema: TableSchema, row: dict[str, Any], cas: datetime) -> Write:
    """the update of a row the caller read, landing only while its fence column still holds ``cas``.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param row: the row
    :ptype row: dict[str, Any]
    :param cas: the fence value the caller read
    :ptype cas: datetime
    :return: the write
    :rtype: Write
    """
    binder = _Binder()
    fence = quoted_name(str(schema.cas_column))
    key = _row_key(binder, schema, row)
    sets = [
        f"{quoted_name(column.name)} = {_written(binder, schema, column, schema_sql.pull_value(schema, row, column))}"
        for column in schema_sql.cas_mutable_columns_for_data(schema, row)
    ]
    # a row that names no mutable column still matches (or misses) the fence, and changes nothing
    assignments = ", ".join(sets) if sets else f"{fence} = {fence}"
    held = binder.bind(schema.column(str(schema.cas_column)), cas)
    statement = (
        f"UPDATE {quoted_name(schema.name)} SET {assignments} "  # noqa: S608 - registered names
        f"WHERE {_key_is(schema, key)} AND {fence} = {held}"
    )
    after = _unique_checks(schema, [key])
    return Write(schema.name, (statement,), binder.parameters, locked=bool(after), after=after)


def _source_key(schema: TableSchema, binder: _Binder, columns: Sequence[Column], first: int) -> dict[str, str]:
    """the references a source row's key was bound under.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param binder: the job's parameters
    :ptype binder: _Binder
    :param columns: the columns the source supplies, in the order they were bound
    :ptype columns: Sequence[Column]
    :param first: how many parameters were bound before the row's
    :ptype first: int
    :return: each key column's parameter reference
    :rtype: dict[str, str]
    """
    place = {column.name: index for index, column in enumerate(columns)}
    return {name: f"@{binder.parameters[first + place[name]].name}" for name in schema.pk_columns}


def upsert_write(schema: TableSchema, row: Mapping[str, Any], cas: datetime | None) -> Write:
    """the write a schema-registered upsert of ``row`` is, by the schema's conflict mode and fence.

    The three shapes of :func:`~threetears.core.backends.schema_sql.build_upsert_statement`, chosen by
    :func:`~threetears.core.backends.schema_sql.upsert_shape`.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param row: the row, by column
    :ptype row: Mapping[str, Any]
    :param cas: the fence value the caller read, or ``None``
    :ptype cas: datetime | None
    :return: the write
    :rtype: Write
    :raises KeyError: when the row lacks a column that may not be null
    :raises RuntimeError: when a fenced upsert would not be fenced (``schema_sql.cas_upsert_columns``)
    """
    data = dict(row)
    shape = schema_sql.upsert_shape(schema, cas)
    if shape == "fenced_update" and cas is not None:
        return _update_under_fence(schema, data, cas)
    binder = _Binder()
    if shape == "cas_upsert":
        columns = schema_sql.cas_upsert_columns(schema, data)
        source = _source(binder, schema, columns, [data])
        key = _source_key(schema, binder, columns, 0)
        fence = schema.column(str(schema.cas_column))
        held = binder.bind(fence, cas)
        named = [column.name for column in _mutable_emitted(schema, columns) if column.name in data]
        clauses = [
            f"WHEN MATCHED AND {_TARGET}.{quoted_name(fence.name)} IS NOT DISTINCT FROM {held} "
            f"THEN UPDATE SET {_set_clause(_mutable_emitted(schema, columns), named)}",
            _insert_clause(columns),
        ]
        statement = _merge(schema, source, clauses)
        return Write(schema.name, (statement,), binder.parameters, locked=True, after=_unique_checks(schema, [key]))
    columns = schema_sql.insert_columns_for_data(schema, data)
    source = _source(binder, schema, columns, [data])
    key = _source_key(schema, binder, columns, 0)
    before: tuple[str, ...] = ()
    if schema.on_conflict == "raise":
        names = ", ".join(quoted_name(column.name) for column in columns)
        statement = f"INSERT {quoted_name(schema.name)} ({names}) {source}"
        before = (_key_free_check(schema, [key]),)
    else:
        mutable = _mutable_emitted(schema, columns)
        clauses = []
        if schema.on_conflict == "update" and mutable:
            named = schema_sql.upsert_set_columns(schema, data)
            clauses.append(f"WHEN MATCHED THEN UPDATE SET {_set_clause(mutable, named)}")
        clauses.append(_insert_clause(columns))
        statement = _merge(schema, source, clauses)
    return Write(
        schema.name,
        (statement,),
        binder.parameters,
        locked=True,
        before=before,
        after=_unique_checks(schema, [key]),
    )


def ordered_write(schema: TableSchema, row: Mapping[str, Any]) -> Write:
    """the upsert that lands only over a row holding an older compare-and-swap order.

    :func:`~threetears.core.backends.schema_sql.build_ordered_upsert_sql` in GoogleSQL, which compares no rows: a
    stored order is older when its epoch is null or earlier, or the same with a null or lower revision.

    :param schema: the table's schema, declaring the ``l2_epoch`` / ``l2_revision`` columns
    :ptype schema: TableSchema
    :param row: the row, order columns included
    :ptype row: Mapping[str, Any]
    :return: the write
    :rtype: Write
    :raises RuntimeError: when the schema does not declare both order columns as mutable, or the row carries no order
    """
    data = dict(row)
    columns = schema_sql.ordered_upsert_columns(schema, data)
    binder = _Binder()
    source = _source(binder, schema, columns, [data])
    key = _source_key(schema, binder, columns, 0)
    mutable = _mutable_emitted(schema, columns)
    named = [column.name for column in mutable if column.name in data]
    epoch, revision = quoted_name(_L2_EPOCH), quoted_name(_L2_REVISION)
    older = (
        f"({_TARGET}.{epoch} IS NULL OR {_TARGET}.{epoch} < {_SOURCE}.{epoch} OR "
        f"({_TARGET}.{epoch} = {_SOURCE}.{epoch} AND COALESCE({_TARGET}.{revision}, -1) < {_SOURCE}.{revision}))"
    )
    statement = _merge(
        schema,
        source,
        [f"WHEN MATCHED AND {older} THEN UPDATE SET {_set_clause(mutable, named)}", _insert_clause(columns)],
    )
    return Write(schema.name, (statement,), binder.parameters, locked=True, after=_unique_checks(schema, [key]))


def _one_row_a_key(schema: TableSchema, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """``rows`` with one row for each key, as writing them one after another would leave them.

    A table that ignores a held key keeps the first row of a key. One that updates on it keeps the first row with
    each later row's mutable columns over it, since an update sets those alone.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param rows: the rows
    :ptype rows: Sequence[Mapping[str, Any]]
    :return: the rows to write, in the order their keys first appear
    :rtype: list[dict[str, Any]]
    :raises asyncpg.UniqueViolationError: when the table raises on a held key and two rows name one
    """
    kept: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in rows:
        key = tuple(schema_sql.normalize_write_value(schema.column(name), row.get(name)) for name in schema.pk_columns)
        first = kept.get(key)
        if first is None:
            kept[key] = dict(row)
            continue
        if schema.on_conflict == "raise":
            raise unique_violation(f"{schema.name}_pkey")
        if schema.on_conflict == "ignore":
            continue
        supplied = schema_sql.insert_columns_for_data(schema, dict(row))
        updated = frozenset(schema_sql.bulk_update_columns(schema, supplied) or ())
        kept[key] = {**first, **{name: value for name, value in row.items() if name in updated}}
    return list(kept.values())


def bulk_writes(
    schema: TableSchema, rows: Sequence[Mapping[str, Any]], *, max_rows: int, max_bytes: int
) -> list[Write]:
    """the writes that insert or update every row of ``rows``.

    Each statement writes at most ``max_rows`` rows of at most ``max_bytes`` of values, and sets every mutable
    column the rows supply (:func:`~threetears.core.backends.schema_sql.bulk_update_columns`). As many statements
    as one job carries are one write; a caller given more than one write runs them in one transaction.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param rows: the rows, each keyed by column, every row supplying the same columns
    :ptype rows: Sequence[Mapping[str, Any]]
    :param max_rows: the most rows one statement writes
    :ptype max_rows: int
    :param max_bytes: the most bytes of values one statement carries
    :ptype max_bytes: int
    :return: the writes, in order (none for no rows)
    :rtype: list[Write]
    :raises ValueError: when the rows disagree on which columns they supply
    :raises KeyError: when a row lacks a column that may not be null
    :raises asyncpg.UniqueViolationError: when the table raises on a held key and two rows name one
    """
    if not rows:
        return []
    columns = schema_sql.insert_columns_for_data(schema, dict(rows[0]))
    supplied = [column.name for column in columns]
    for row in rows:
        if [column.name for column in schema_sql.insert_columns_for_data(schema, dict(row))] != supplied:
            raise ValueError(
                f"upsert_many({schema.name!r}): the rows disagree on which defaulted columns they supply; one "
                "statement names one column list"
            )
    # each value as the caller gave it: binding it is what coerces it, once
    values = [
        [schema_sql.pull_value(schema, row, column) for column in columns] for row in _one_row_a_key(schema, rows)
    ]
    most_rows = max(1, min(max_rows, _MOST_JOB_PARAMETERS // max(1, len(columns))))
    batches = schema_sql.bulk_batches(values, max_rows=most_rows, max_bytes=max_bytes, max_params=_MOST_JOB_PARAMETERS)
    writes: list[Write] = []
    job: list[list[list[Any]]] = []
    carried = held = 0
    for batch in batches:
        size = sum(schema_sql.transport_params_bytes(row) for row in batch)
        bound = len(batch) * len(columns)
        if job and (held + bound > _MOST_JOB_PARAMETERS or carried + size > _MOST_JOB_BYTES):
            writes.append(_bulk_write(schema, columns, job))
            job, carried, held = [], 0, 0
        job.append(batch)
        carried += size
        held += bound
    writes.append(_bulk_write(schema, columns, job))
    return writes


def _bulk_write(schema: TableSchema, columns: Sequence[Column], batches: Sequence[Sequence[Sequence[Any]]]) -> Write:
    """one job's worth of a bulk write: a statement for each batch, the checks for all of them.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param columns: the columns every row supplies
    :ptype columns: Sequence[Column]
    :param batches: the rows of each statement, each row its values in the order of ``columns``
    :ptype batches: Sequence[Sequence[Sequence[Any]]]
    :return: the write
    :rtype: Write
    """
    binder = _Binder()
    names = ", ".join(quoted_name(column.name) for column in columns)
    updated = schema_sql.bulk_update_columns(schema, list(columns))
    statements = []
    keys: list[dict[str, str]] = []
    for batch in batches:
        selects = []
        for values in batch:
            first = len(binder.parameters)
            selects.append(
                "SELECT "
                + ", ".join(
                    f"{_written(binder, schema, column, value)} AS {quoted_name(column.name)}"
                    for column, value in zip(columns, values, strict=True)
                )
            )
            keys.append(_source_key(schema, binder, columns, first))
        source = " UNION ALL ".join(selects)
        if updated is None:
            statements.append(f"INSERT {quoted_name(schema.name)} ({names}) {source}")
            continue
        clauses = []
        if updated:
            clauses.append(f"WHEN MATCHED THEN UPDATE SET {_set_clause(_mutable_emitted(schema, columns), updated)}")
        clauses.append(_insert_clause(columns))
        statements.append(_merge(schema, source, clauses))
    return Write(
        schema.name,
        tuple(statements),
        binder.parameters,
        locked=True,
        before=(_key_free_check(schema, keys),) if updated is None else (),
        after=_unique_checks(schema, keys),
    )


def delete_write(schema: TableSchema, pk: Mapping[str, Any]) -> Write:
    """the delete of the row whose key is ``pk``.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param pk: the key, by column
    :ptype pk: Mapping[str, Any]
    :return: the write
    :rtype: Write
    """
    binder = _Binder()
    key = _row_key(binder, schema, dict(pk))
    statement = f"DELETE FROM {quoted_name(schema.name)} WHERE {_key_is(schema, key)}"  # noqa: S608 - registered names
    return Write(schema.name, (statement,), binder.parameters)


def delete_where_writes(
    schema: TableSchema,
    schema_of: Callable[[str], TableSchema | None],
    where: RowFilter | Sequence[RowFilter],
) -> list[Write]:
    """the deletes of the rows some filters name: one statement for as many filters as a job's parameters hold.

    A statement here is a job of about a second, so the filters are alternatives of one ``WHERE`` and not a
    statement each. A row several of them name is deleted, and counted, once. One statement judges every row as it
    was before it ran; filters past one job's parameters are a later statement, which reads what the earlier ones
    left, so a filter there that names rows by a membership in the table itself is refused.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :param where: one filter, or several whose rows all go
    :ptype where: RowFilter | Sequence[RowFilter]
    :return: the writes, in order; none for no filters
    :rtype: list[Write]
    :raises ValueError: when a filter is refused or holds no condition, or a filter past the first statement names
        rows by a membership in the table deleted from
    """
    writes: list[Write] = []
    binder = _Binder()
    alternatives: list[str] = []

    def flush() -> None:
        named = " OR ".join(alternatives)
        statement = f"DELETE FROM {quoted_name(schema.name)} WHERE {named}"  # noqa: S608 - registered names
        writes.append(Write(schema.name, (statement,), binder.parameters))

    for one in filters_to_delete(where, schema, schema_of):
        before = binder.parameters
        named = "(" + " AND ".join(conditions(one, schema, schema_of, _FilterSpelling(binder))) + ")"
        if alternatives and len(binder.parameters) > _MOST_JOB_PARAMETERS:
            # this filter starts the next job: bind it again there, so its parameters are numbered from one
            binder.parameters = before
            flush()
            binder = _Binder()
            alternatives = []
            named = "(" + " AND ".join(conditions(one, schema, schema_of, _FilterSpelling(binder))) + ")"
        if writes and any(membership.table == schema.name for membership in one.within):
            # a job after the first reads the table after the jobs before it deleted from it, so its membership
            # would judge what they left, not the rows as they were when the delete began
            raise ValueError(
                f"a delete from {schema.name!r} by filters binding more than {_MOST_JOB_PARAMETERS} values is "
                f"several statements, and a filter past the first names rows by a membership in {schema.name!r} "
                "itself, which the statements before it change; give the filters with such a membership first, so "
                "the first statement judges them"
            )
        alternatives.append(named)
    if alternatives:
        flush()
    return writes


def _projection(schema: TableSchema) -> str:
    """the declared columns, as a read selects them: never ``*``, so a stored column the schema lacks is not read.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :return: the select list
    :rtype: str
    """
    return ", ".join(quoted_name(column.name) for column in schema.columns)


def fetch_statement(schema: TableSchema, pk: Mapping[str, Any]) -> tuple[str, list[QueryParameter]]:
    """the read of the row whose key is ``pk``.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param pk: the key, by column
    :ptype pk: Mapping[str, Any]
    :return: the statement and its parameters
    :rtype: tuple[str, list[QueryParameter]]
    """
    binder = _Binder()
    key = _row_key(binder, schema, dict(pk))
    statement = f"SELECT {_projection(schema)} FROM {quoted_name(schema.name)} WHERE {_key_is(schema, key)}"  # noqa: S608 - registered names
    return statement, list(binder.parameters)


def scan_statement(
    schema: TableSchema, filters: Mapping[str, Any], after: Mapping[str, Any] | None, limit: int
) -> tuple[str, list[QueryParameter]]:
    """one page of the rows matching the equality ``filters``, in key order.

    GoogleSQL compares no rows, so the page starts after the key ``after`` by the comparison written out a column
    at a time: past the first key column, or equal on it and past the second, and so on.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param filters: each filtered column's value; ``None`` matches a null
    :ptype filters: Mapping[str, Any]
    :param after: the key of the last row of the page before, or ``None`` for the first page
    :ptype after: Mapping[str, Any] | None
    :param limit: the most rows the page holds
    :ptype limit: int
    :return: the statement and its parameters
    :rtype: tuple[str, list[QueryParameter]]
    :raises ValueError: when a filter names a column the table does not hold
    """
    binder = _Binder()
    conditions = []
    for name, value in filters.items():
        column = schema.get_column(name)
        if column is None:
            raise ValueError(f"BigQueryL3Backend.scan: {schema.name!r} has no column {name!r} to filter on")
        quoted = quoted_name(name)
        conditions.append(f"{quoted} IS NULL" if value is None else f"{quoted} = {binder.bind(column, value)}")
    if after is not None:
        conditions.append(_past(binder, schema, after))
    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    statement = (
        f"SELECT {_projection(schema)} FROM {quoted_name(schema.name)}{where} "  # noqa: S608 - registered names
        f"ORDER BY {_key_order(schema)} LIMIT {int(limit)}"
    )
    return statement, list(binder.parameters)


def _key_order(schema: TableSchema) -> str:
    """the key's columns, as a read orders by them.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :return: the order list
    :rtype: str
    """
    return ", ".join(quoted_name(name) for name in schema.pk_columns)


def _past(binder: _Binder, schema: TableSchema, after: Mapping[str, Any]) -> str:
    """the condition that a row's key is past the key ``after``, in key order.

    GoogleSQL compares no rows, so it is written out a column at a time: past the first key column, or equal on it
    and past the second, and so on.

    :param binder: the job's parameters
    :ptype binder: _Binder
    :param schema: the table's schema
    :ptype schema: TableSchema
    :param after: the key of the last row of the page before
    :ptype after: Mapping[str, Any]
    :return: the condition
    :rtype: str
    """
    keys = schema.pk_columns
    steps = []
    for depth, name in enumerate(keys):
        column = schema.column(name)
        equal = [f"{quoted_name(k)} = {binder.bind(schema.column(k), after[k])}" for k in keys[:depth]]
        steps.append("(" + " AND ".join([*equal, f"{quoted_name(name)} > {binder.bind(column, after[name])}"]) + ")")
    return "(" + " OR ".join(steps) + ")"


def nearest_statement(
    schema: TableSchema,
    schema_of: Callable[[str], TableSchema | None],
    where: RowFilter,
    columns: Sequence[str],
    *,
    column: str,
    vector: Sequence[float],
    limit: int,
    distance: str,
) -> tuple[str, list[QueryParameter]]:
    """the statement of a nearest-vector read: ``VECTOR_SEARCH`` over the rows a filter names, nearest first.

    The search fails whole on one row whose vector is not the query's width (the empty array a row with no vector
    holds), and under cosine on one row of zeros, so the rows searched are those holding a vector of the column's
    width, and under cosine one that is not all zeros. Each row answered carries its distance as
    :data:`NEAREST_DISTANCE`.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :param where: the filter, already checked against the schemas
    :ptype where: RowFilter
    :param columns: the columns asked for
    :ptype columns: Sequence[str]
    :param column: the vector column the rows are ranked by
    :ptype column: str
    :param vector: the vector the rows are nearest to, as wide as the column
    :ptype vector: Sequence[float]
    :param limit: the most rows the statement answers
    :ptype limit: int
    :param distance: ``cosine`` or ``euclidean``
    :ptype distance: str
    :return: the statement and its parameters
    :rtype: tuple[str, list[QueryParameter]]
    """
    binder = _Binder()
    ranked = schema.column(column)
    quoted = quoted_name(column)
    written = conditions(where, schema, schema_of, _FilterSpelling(binder))
    written.append(f"ARRAY_LENGTH({quoted}) = {int(ranked.vector_dim or 0)}")
    if distance == "cosine":
        written.append(f"EXISTS (SELECT 1 FROM UNNEST({quoted}) AS held WHERE held != 0)")
    searched = [*columns, *([] if column in columns else [column])]
    base = (
        f"SELECT {', '.join(quoted_name(name) for name in searched)} FROM {quoted_name(schema.name)}"  # noqa: S608
        f" WHERE {' AND '.join(written)}"
    )
    answered = ", ".join(f"base.{quoted_name(name)} AS {quoted_name(name)}" for name in columns)
    statement = (
        f"SELECT {answered}, distance AS {quoted_name(NEAREST_DISTANCE)} FROM VECTOR_SEARCH(({base}), '{column}', "  # noqa: S608
        f"(SELECT {binder.bind(ranked, list(vector))} AS {quoted}), top_k => {int(limit)}, "
        f"distance_type => '{distance.upper()}') ORDER BY distance"
    )
    return statement, list(binder.parameters)


def where_statement(
    schema: TableSchema,
    schema_of: Callable[[str], TableSchema | None],
    where: RowFilter,
    columns: Sequence[str],
    *,
    after: Mapping[str, Any] | None,
    limit: int,
    newest_by: str | None,
) -> tuple[str, list[QueryParameter]]:
    """one statement of a filtered read: a page in key order, or the newest rows by a column.

    A page selects the key's columns beside those asked for, so the next page can start after its last row.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param schema_of: the registered schema of a table by name
    :ptype schema_of: Callable[[str], TableSchema | None]
    :param where: the filter, already checked against the schemas
    :ptype where: RowFilter
    :param columns: the columns asked for
    :ptype columns: Sequence[str]
    :param after: the key of the last row of the page before, or ``None`` for the first page
    :ptype after: Mapping[str, Any] | None
    :param limit: the most rows the statement answers
    :ptype limit: int
    :param newest_by: the column to order by, newest first and a null last, or ``None`` for key order
    :ptype newest_by: str | None
    :return: the statement and its parameters
    :rtype: tuple[str, list[QueryParameter]]
    """
    binder = _Binder()
    written = conditions(where, schema, schema_of, _FilterSpelling(binder))
    if after is not None:
        written.append(_past(binder, schema, after))
    selected = [*columns, *(name for name in schema.pk_columns if name not in columns)]
    order = _key_order(schema)
    if newest_by is not None:
        order = f"{quoted_name(newest_by)} DESC NULLS LAST, {order}"
    statement = (
        f"SELECT {', '.join(quoted_name(name) for name in selected)} FROM {quoted_name(schema.name)}"  # noqa: S608
        + (f" WHERE {' AND '.join(written)}" if written else "")
        + f" ORDER BY {order} LIMIT {int(limit)}"
    )
    return statement, list(binder.parameters)
