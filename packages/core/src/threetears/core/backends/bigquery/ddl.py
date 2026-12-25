"""how the BigQuery store shapes a table from its declared schema.

A registered table is created as its :class:`~threetears.core.collections.schema_backed.TableSchema` declares it, or
checked against the table the dataset already holds. A stored table may gain a declared column that is nullable or
has a default (an additive migration, the one kind applied here); any other difference is refused
(:class:`BigQueryStoreFormatError`), and the store rewrites no table on its own.

BigQuery adds a column only as nullable and without a default, so a defaulted column is added in three steps: the
column, its default, then the default written into the rows already stored. The steps are not one transaction. A
label on the table records a column whose rows are not yet filled, so a store that finds one finishes the work
another began; until it is finished a reader may see a null in that column.

What BigQuery keeps of a declaration: each column's type, whether it may be null (for a column the table was created
with), and its default. What it does not keep, and the store therefore does itself or not at all:

* **uniqueness.** BigQuery enforces no key. The primary key, unique constraints and unique indexes are checked by the
  store inside the transaction that writes (:mod:`.writes`). A unique constraint or index declared over a table
  that already holds a value twice is refused the first time the table is used, naming it; a label on the table
  records each one found clean, so the whole table is read for it once.
* **required columns added later.** A column added to a stored table is stored nullable. A write through the store
  is held to the declaration all the same (:mod:`.writes`).
* **one writer at a time.** Beside each table the store keeps a one-row lock table (:func:`_lock_table`); every write
  that could insert a row updates it first, which is what makes two concurrent writers collide.
* **other indexes and foreign keys.** BigQuery has neither. A new table is clustered by its key instead
  (:func:`_clustering_columns`), which is what bounds a read by key.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Any, Final

from google.api_core import exceptions as google_exceptions
from google.cloud import bigquery

from threetears.core.backends import schema_sql
from threetears.core.backends.bigquery.errors import is_concurrent_abort, unique_violation_text
from threetears.core.backends.bigquery.statement import googlesql, quoted_name, string_literal
from threetears.core.backends.bigquery.values import column_type
from threetears.core.declared import whole_read
from threetears.observe import get_logger

if TYPE_CHECKING:
    from threetears.core.collections.schema_backed import Column, TableSchema

__all__ = [
    "BigQueryStoreFormatError",
    "declared_unique",
    "ensure_table",
    "lock_update",
    "refuse_unstorable",
]

log = get_logger(__name__)

_LOCK_SUFFIX: Final = "__tt3_lock"
_LOCK_COLUMN: Final = "n"
_PLAIN_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NOW_DEFAULTS: Final = frozenset({"now()", "current_timestamp", "clock_timestamp()", "transaction_timestamp()"})
_UUID_DEFAULT: Final = re.compile(r"gen_random_uuid\(\)\s*(?:::\s*(?:text|uuid|varchar))?", re.IGNORECASE)
_ARRAY: Final = re.compile(r"ARRAY<(.+)>")
_NUMERIC: Final = re.compile(r"NUMERIC\((\d+), (\d+)\)")
#: the names the tables API answers a type under, by the name GoogleSQL writes it with
_API_TYPES: Final = {"INT64": "INTEGER", "BOOL": "BOOLEAN", "FLOAT64": "FLOAT"}
#: the stored types BigQuery clusters a table by
_CLUSTERED_TYPES: Final = frozenset({"STRING", "INTEGER", "BOOLEAN", "TIMESTAMP", "NUMERIC", "DATE"})
_MOST_CLUSTERING_COLUMNS: Final = 4
#: the labels the store keeps on a table: a column whose stored rows still await its default, and a unique
#: constraint or index the stored rows were found to keep
_FILL_LABEL: Final = "tt3_fill_"
_UNIQUE_LABEL: Final = "tt3_unique_"
_LABEL_SET: Final = "1"
#: how often a change of a table's schema or labels is tried again when another store changed the table first
_TABLE_UPDATE_TRIES: Final = 5
#: how long the write of a new column's default waits for the table's other writers
_FILL_WAIT_SECONDS: Final = 120.0
_FIRST_FILL_RETRY_SECONDS: Final = 0.5
_MOST_FILL_RETRY_SECONDS: Final = 4.0


class BigQueryStoreFormatError(RuntimeError):
    """a table the BigQuery store cannot hold as declared, or holds in another shape than declared."""


def _lock_table(table: str) -> str:
    """the name of the one-row table a writer of ``table`` updates first.

    :param table: the table
    :ptype table: str
    :return: its lock table's name
    :rtype: str
    """
    return f"{table}{_LOCK_SUFFIX}"


def lock_update(table: str) -> str:
    """the statement a writer of ``table`` runs first in its transaction, so that two writers collide.

    :param table: the table
    :ptype table: str
    :return: the statement, without a terminator
    :rtype: str
    """
    return f"UPDATE {quoted_name(_lock_table(table))} SET {_LOCK_COLUMN} = {_LOCK_COLUMN} + 1 WHERE TRUE"  # noqa: S608 - a registered name


def _default_expression(column: Column) -> str | None:
    """``column``'s ``server_default`` as GoogleSQL writes it, or ``None`` when it declares none.

    :param column: the column
    :ptype column: Column
    :return: the expression, or ``None``
    :rtype: str | None
    :raises BigQueryStoreFormatError: when the default is one this store cannot spell
    """
    expression = column.server_default
    if expression is None:
        return None
    lowered = expression.strip().lower()
    if lowered in _NOW_DEFAULTS:
        return "CURRENT_TIMESTAMP()"
    if lowered in ("true", "false"):
        return lowered.upper()
    if _UUID_DEFAULT.fullmatch(expression.strip()) is not None:
        return "GENERATE_UUID()"
    text = schema_sql.default_literal(expression)
    if text is None:
        raise BigQueryStoreFormatError(
            f"column {column.name!r}: the BigQuery store cannot spell the default {expression!r} "
            "(it spells now(), true, false, gen_random_uuid() and a constant)"
        )
    try:
        return _constant_expression(column, text, schema_sql.default_value(column, text))
    except ValueError as exc:
        raise BigQueryStoreFormatError(
            f"column {column.name!r}: the BigQuery store cannot spell the default {expression!r}: {exc}"
        ) from exc


def _constant_expression(column: Column, text: str, value: Any) -> str | None:
    """a constant default as GoogleSQL writes it for ``column``'s stored type, or None for none to declare.

    WHY typed: BigQuery takes a default of the column's type, and a quoted literal is a ``STRING``; a date or an
    instant is written as its typed literal, a boolean as itself, a uuid as its canonical text (as the store binds
    one), so a row the default fills compares as one written with the value.

    :param column: the column
    :ptype column: Column
    :param text: the constant as the default writes it (:func:`~threetears.core.backends.schema_sql.default_literal`)
    :ptype text: str
    :param value: that constant read for the column (:func:`~threetears.core.backends.schema_sql.default_value`)
    :ptype value: Any
    :return: the expression; None for an empty array, which a row of an array column holds without a default
    :rtype: str | None
    :raises ValueError: for an array other than the empty one, or bytes, which this store spells no default of
    """
    kind = column.column_type
    if kind in ("string_list", "vector"):
        if value:
            raise ValueError("BigQuery keeps an array column with no default; only the empty array is taken")
        return None
    if kind == "bytes":
        raise ValueError("a bytes default is not spelled for BigQuery; supply the value")
    if kind == "date":
        return f"DATE {string_literal(value.isoformat())}"
    if kind == "datetimetz":
        return f"TIMESTAMP {string_literal(value.isoformat())}"
    if kind == "bool":
        return "TRUE" if value else "FALSE"
    if kind == "jsonb":
        return f"JSON {string_literal(text)}"
    if kind in ("int", "bigint"):
        return str(value)
    if kind == "numeric":
        return format(value, "f")
    if kind == "float":
        return repr(value)
    return string_literal(str(value))


def _field(column: Column, *, required: bool) -> bigquery.SchemaField:
    """the stored field of ``column``.

    :param column: the column
    :ptype column: Column
    :param required: whether a row must hold a value for it
    :ptype required: bool
    :return: the field
    :rtype: bigquery.SchemaField
    :raises BigQueryStoreFormatError: when BigQuery has no type for the column, or its default cannot be spelled
    """
    try:
        stored = column_type(column)
    except ValueError as exc:
        raise BigQueryStoreFormatError(str(exc)) from exc
    mode = "REQUIRED" if required else "NULLABLE"
    default = _default_expression(column)
    numeric = _NUMERIC.fullmatch(stored)
    if numeric is not None:
        return bigquery.SchemaField(
            column.name,
            "NUMERIC",
            mode=mode,
            precision=int(numeric.group(1)),
            scale=int(numeric.group(2)),
            default_value_expression=default,
        )
    array = _ARRAY.fullmatch(stored)
    if array is not None:
        # an array is never null in BigQuery: a row without one holds the empty array
        stored, mode = array.group(1), "REPEATED"
    return bigquery.SchemaField(
        column.name, _API_TYPES.get(stored, stored), mode=mode, default_value_expression=default
    )


def _declared_fields(schema: TableSchema) -> list[bigquery.SchemaField]:
    """the fields a table of ``schema`` is created with, in declared order.

    :param schema: the schema
    :ptype schema: TableSchema
    :return: the fields
    :rtype: list[bigquery.SchemaField]
    :raises BigQueryStoreFormatError: when BigQuery has no type for a column, or a default cannot be spelled
    """
    keys = set(schema.pk_columns)
    return [_field(column, required=column.name in keys or not column.nullable) for column in schema.columns]


def _clustering_columns(schema: TableSchema) -> list[str]:
    """the columns a new table of ``schema`` is clustered by: its key's, as far as BigQuery clusters.

    :param schema: the schema
    :ptype schema: TableSchema
    :return: the columns, at most four
    :rtype: list[str]
    """
    by_name = {field.name: field for field in _declared_fields(schema)}
    clustered = [
        name
        for name in schema.pk_columns
        if by_name[name].field_type in _CLUSTERED_TYPES and by_name[name].mode != "REPEATED"
    ]
    return clustered[:_MOST_CLUSTERING_COLUMNS]


def declared_unique(schema: TableSchema) -> list[tuple[str, tuple[str, ...], str | None, bool]]:
    """what ``schema`` declares unique: its unique constraints, then its unique indexes.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :return: for each, its name, its columns, the condition a row meets to be judged (a partial index's, in
        GoogleSQL; ``None`` when every row is judged), and whether two nulls count as one value
    :rtype: list[tuple[str, tuple[str, ...], str | None, bool]]
    :raises ValueError: when a partial index's condition has no GoogleSQL form
    """
    declared: list[tuple[str, tuple[str, ...], str | None, bool]] = [
        (constraint.name, tuple(constraint.columns), None, False) for constraint in schema.unique_constraints
    ]
    declared += [
        (
            index.name,
            tuple(index.columns),
            None if index.where is None else googlesql(index.where).sql,
            index.nulls_not_distinct,
        )
        for index in schema.indexes
        if index.unique
    ]
    return declared


def _label(prefix: str, *named: str) -> str:
    """the label the store keeps on a table for ``named``: a key BigQuery takes, whatever the names hold.

    :param prefix: the kind of label
    :ptype prefix: str
    :param named: what the label is for
    :ptype named: str
    :return: the label's key
    :rtype: str
    """
    return prefix + hashlib.sha256("\x1f".join(named).encode()).hexdigest()[:32]


def refuse_unstorable(table: str, schema: TableSchema) -> None:
    """refuse a table the BigQuery store cannot hold as declared; asks BigQuery nothing.

    :param table: the table's name
    :ptype table: str
    :param schema: its schema
    :ptype schema: TableSchema
    :return: nothing
    :rtype: None
    :raises ValueError: when the name is schema-qualified or not a plain name
    :raises BigQueryStoreFormatError: when the schema declares what BigQuery cannot keep and the store cannot do
    """
    if "." in table:
        raise ValueError(f"the BigQuery store holds one dataset: {table!r} is qualified")
    if _PLAIN_NAME.fullmatch(table) is None:
        raise ValueError(f"the BigQuery store names a table in letters, digits and underscores: {table!r}")
    refused = [
        what
        for held, what in (
            (schema.versioned, "keeps every version of a row"),
            (schema.stamps_epoch, "stamps its rows with an epoch"),
            (bool(schema.moveable), "declares moveable columns"),
        )
        if held
    ]
    if refused:
        raise BigQueryStoreFormatError(
            f"the BigQuery store cannot hold table {table!r}: it {' and '.join(refused)}, which only the Postgres "
            "store does"
        )
    _declared_fields(schema)
    for name in (f"{table}_pkey", *(constraint.name for constraint in schema.unique_constraints)):
        _refuse_unreadable(table, name)
    for index in schema.indexes:
        if not index.unique:
            continue
        _refuse_unreadable(table, index.name)
        if index.where is not None:
            try:
                googlesql(index.where)
            except ValueError as exc:
                raise BigQueryStoreFormatError(
                    f"the BigQuery store cannot check the unique index {index.name!r} of table {table!r}: {exc}"
                ) from exc


def _refuse_unreadable(table: str, constraint: str) -> None:
    """refuse a constraint whose name a violation could not be reported under.

    :param table: the table
    :ptype table: str
    :param constraint: the constraint's name
    :ptype constraint: str
    :return: nothing
    :rtype: None
    :raises BigQueryStoreFormatError: when the name is not a plain one
    """
    try:
        unique_violation_text(constraint)
    except ValueError as exc:
        raise BigQueryStoreFormatError(f"the BigQuery store cannot hold table {table!r}: {exc}") from exc


def _stored_shape(field: bigquery.SchemaField) -> tuple[str, bool, int | None, int | None]:
    """what of a field must match its declaration: type, whether it is an array, and a numeric's precision and scale.

    Whether it may be null is not compared: a table made elsewhere keeps its own, and BigQuery refuses a null in a
    required column either way.

    :param field: the field
    :ptype field: bigquery.SchemaField
    :return: its shape
    :rtype: tuple[str, bool, int | None, int | None]
    """
    kind = _API_TYPES.get(field.field_type, field.field_type)
    return (kind, field.mode == "REPEATED", field.precision, field.scale)


def _added_fields(
    table: str,
    schema: TableSchema,
    stored: Sequence[bigquery.SchemaField],
    *,
    filling: Collection[str] = (),
) -> list[bigquery.SchemaField]:
    """the declared fields the stored table lacks and can be given, as BigQuery adds them.

    BigQuery adds a column nullable and without a default, so that is how each is answered; a defaulted one is
    given its default, and its stored rows their value, afterwards (:func:`ensure_table`).

    :param table: the table
    :ptype table: str
    :param schema: its declared schema
    :ptype schema: TableSchema
    :param stored: the fields the dataset holds for it
    :ptype stored: Sequence[bigquery.SchemaField]
    :param filling: the stored columns a store is still giving their default, which may yet hold none
    :ptype filling: Collection[str]
    :return: the fields to add (none when the table is as declared)
    :rtype: list[bigquery.SchemaField]
    :raises BigQueryStoreFormatError: when the stored table holds a column the schema does not, one under another
        type, one without the default the schema declares, or lacks one that is required and has no default
    """
    declared = {field.name: field for field in _declared_fields(schema)}
    held = {field.name: field for field in stored}
    dropped = sorted(set(held) - set(declared))
    changed = sorted(
        name for name, field in declared.items() if name in held and _stored_shape(held[name]) != _stored_shape(field)
    )
    # an insert that leaves a defaulted column out relies on the stored default to fill it
    undefaulted = sorted(
        name
        for name, field in declared.items()
        if name in held
        and name not in filling
        and field.default_value_expression is not None
        and held[name].default_value_expression is None
    )
    added = [field for name, field in declared.items() if name not in held]
    unaddable = sorted(
        field.name for field in added if field.mode == "REQUIRED" and field.default_value_expression is None
    )
    if dropped or changed or undefaulted or unaddable:
        raise BigQueryStoreFormatError(
            f"the BigQuery store holds table {table!r} in another shape than declared: columns it holds and the "
            f"schema does not: {dropped}; columns whose type changed: {changed}; columns stored without the "
            f"default the schema declares: {undefaulted}; new columns that are required and have no default (the "
            f"rows already stored would hold no value for them): {unaddable}. Migrate the table"
        )
    return [
        bigquery.SchemaField(
            field.name,
            field.field_type,
            mode="REPEATED" if field.mode == "REPEATED" else "NULLABLE",
            precision=field.precision,
            scale=field.scale,
        )
        if field.precision is not None
        else bigquery.SchemaField(
            field.name, field.field_type, mode="REPEATED" if field.mode == "REPEATED" else "NULLABLE"
        )
        for field in added
    ]


def _ensure_lock(client: bigquery.Client, dataset: bigquery.DatasetReference, table: str) -> None:
    """create ``table``'s lock table when the dataset lacks it, and give it its row when it holds none.

    :param client: the client
    :ptype client: bigquery.Client
    :param dataset: the dataset
    :ptype dataset: bigquery.DatasetReference
    :param table: the table the lock is for
    :ptype table: str
    :return: nothing
    :rtype: None
    """
    reference = dataset.table(_lock_table(table))
    try:
        held = client.get_table(reference)
    except google_exceptions.NotFound:
        lock = bigquery.Table(reference, schema=[bigquery.SchemaField(_LOCK_COLUMN, "INTEGER", mode="REQUIRED")])
        held = client.create_table(lock, exists_ok=True)
    if held.num_rows:
        return
    # two stores that find the table empty at once may both insert; every row is updated by a writer, so a second
    # row changes nothing
    name = quoted_name(f"{reference.project}.{reference.dataset_id}.{reference.table_id}")
    client.query(
        f"INSERT {name} ({_LOCK_COLUMN}) SELECT 0 FROM (SELECT 1) WHERE NOT EXISTS (SELECT 1 FROM {name})",  # noqa: S608 - a registered name
        job_retry=None,
    ).result()


def ensure_table(client: bigquery.Client, dataset: bigquery.DatasetReference, table: str, schema: TableSchema) -> None:
    """create ``table`` as declared, or check the stored one and add what it may gain; then its lock table.

    Blocks on the network: run it off the event loop.

    :param client: the client
    :ptype client: bigquery.Client
    :param dataset: the dataset
    :ptype dataset: bigquery.DatasetReference
    :param table: the table's name
    :ptype table: str
    :param schema: its declared schema
    :ptype schema: TableSchema
    :return: nothing
    :rtype: None
    :raises BigQueryStoreFormatError: when the stored table cannot hold the declared columns
    :raises google.api_core.exceptions.GoogleAPICallError: when BigQuery refuses a call
    """
    reference = dataset.table(table)
    defaults = {
        column.name: expression for column in schema.columns if (expression := _default_expression(column)) is not None
    }
    fills = {_label(_FILL_LABEL, name): name for name in defaults}
    uniques = {
        _label(_UNIQUE_LABEL, name, *columns, where or "", str(nulls_not_distinct)): (
            name,
            columns,
            where,
            nulls_not_distinct,
        )
        for name, columns, where, nulls_not_distinct in declared_unique(schema)
    }
    try:
        held = client.get_table(reference)
    except google_exceptions.NotFound:
        made = bigquery.Table(reference, schema=_declared_fields(schema))
        made.clustering_fields = _clustering_columns(schema) or None
        # a table with no rows holds no value twice
        made.labels = dict.fromkeys(uniques, _LABEL_SET)
        try:
            client.create_table(made)
        except google_exceptions.Conflict:
            # another store created it between the two calls: check that one
            held = client.get_table(reference)
        else:
            log.info("BigQuery L3 store: created a table", extra={"extra_data": {"table": table}})
            _ensure_lock(client, dataset, table)
            return
    held = _add_columns(client, reference, table, schema, held, fills)
    _ensure_lock(client, dataset, table)
    for label, column in fills.items():
        if label in held.labels:
            _fill_default(client, dataset, table, column, defaults[column])
            _relabel(client, reference, label, None)
    for label, (name, columns, where, nulls_not_distinct) in uniques.items():
        if label in held.labels:
            continue
        _refuse_stored_duplicates(client, dataset, table, name, columns, where, nulls_not_distinct)
        _relabel(client, reference, label, _LABEL_SET)


def _refuse_stored_duplicates(
    client: bigquery.Client,
    dataset: bigquery.DatasetReference,
    table: str,
    name: str,
    columns: Sequence[str],
    where: str | None,
    nulls_not_distinct: bool,
) -> None:
    """refuse a stored table two of whose rows share a value the schema declares unique.

    Run once for a constraint or unique index the stored table has not been checked for: a write is held to it
    from then on, so rows stored before it was declared are the only ones that can break it.

    :param client: the client
    :ptype client: bigquery.Client
    :param dataset: the dataset
    :ptype dataset: bigquery.DatasetReference
    :param table: the table
    :ptype table: str
    :param name: the constraint's or unique index's name
    :ptype name: str
    :param columns: its columns
    :ptype columns: Sequence[str]
    :param where: the condition a row meets to be judged, in GoogleSQL, or ``None``
    :ptype where: str | None
    :param nulls_not_distinct: whether two nulls count as one value
    :ptype nulls_not_distinct: bool
    :return: nothing
    :rtype: None
    :raises BigQueryStoreFormatError: when two stored rows share a value
    """
    quoted = [quoted_name(column) for column in columns]
    conditions = [] if nulls_not_distinct else [f"{column} IS NOT NULL" for column in quoted]
    if where is not None:
        conditions.append(f"({where})")
    among = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    stored = quoted_name(table)
    grouped = f"SELECT 1 FROM {stored}{among} GROUP BY {', '.join(quoted)} HAVING COUNT(*) > 1 LIMIT 1"  # noqa: S608 - registered names
    shared = whole_read(
        _run(client, dataset, grouped),
        kind="schema_change",
        reason="a unique constraint or index the stored table was not yet checked for: its rows are grouped once to find a shared value",
        ruling="Pace 2026-11-12: a schema change may read whole; coordinator 2026-11-12: schema_change admits unknown-schema",
        proof="packages/core/tests/unit/backends/test_bigquery_ddl.py::test_refuse_stored_duplicates_reads_the_table_once_for_a_constraint",
        speed="packages/core/tests/live/test_bigquery_l3_store_live.py::test_ensure_table_speed_at_real_size",
    )
    if shared:
        raise BigQueryStoreFormatError(
            f"the BigQuery store cannot keep {name!r} unique in table {table!r}: two rows it already holds "
            "share a value. Remove the duplicates"
        )


def _run(client: bigquery.Client, dataset: bigquery.DatasetReference, sql: str) -> list[Any]:
    """run one statement in ``dataset`` and answer its rows; blocks.

    :param client: the client
    :ptype client: bigquery.Client
    :param dataset: the dataset an unqualified table name is looked up in
    :ptype dataset: bigquery.DatasetReference
    :param sql: the statement, in GoogleSQL
    :ptype sql: str
    :return: its rows
    :rtype: list[Any]
    """
    config = bigquery.QueryJobConfig(default_dataset=dataset)
    return list(client.query(sql, job_config=config, job_retry=None).result())


def _add_columns(
    client: bigquery.Client,
    reference: bigquery.TableReference,
    table: str,
    schema: TableSchema,
    held: bigquery.Table,
    fills: dict[str, str],
) -> bigquery.Table:
    """give the stored table the declared columns it lacks, each defaulted one with the label that it awaits its
    default, in the one change that adds it.

    :param client: the client
    :ptype client: bigquery.Client
    :param reference: the table
    :ptype reference: bigquery.TableReference
    :param table: its name
    :ptype table: str
    :param schema: its declared schema
    :ptype schema: TableSchema
    :param held: the table as the dataset holds it
    :ptype held: bigquery.Table
    :param fills: the defaulted columns, by the label of each
    :ptype fills: dict[str, str]
    :return: the table as the dataset holds it now
    :rtype: bigquery.Table
    :raises BigQueryStoreFormatError: when the stored table cannot hold the declared columns
    :raises google.api_core.exceptions.PreconditionFailed: when other stores kept changing the table first
    """
    for attempt in range(_TABLE_UPDATE_TRIES):
        filling = [column for label, column in fills.items() if label in held.labels]
        added = _added_fields(table, schema, held.schema, filling=filling)
        if not added:
            return held
        names = {field.name for field in added}
        for name in sorted(names):
            log.info(
                "BigQuery L3 store: adding a declared column", extra={"extra_data": {"table": table, "column": name}}
            )
        held.schema = [*held.schema, *added]
        held.labels = {
            **held.labels,
            **{label: _LABEL_SET for label, column in fills.items() if column in names},
        }
        try:
            return client.update_table(held, ["schema", "labels"])
        except google_exceptions.PreconditionFailed:
            # another store changed the table since it was read: read it again, it may hold the columns now
            if attempt == _TABLE_UPDATE_TRIES - 1:
                raise
            log.info(
                "BigQuery L3 store: a table another store changed first is read again to add its columns",
                extra={"extra_data": {"table": table, "attempt": attempt + 1}},
            )
            held = client.get_table(reference)
    return held


def _relabel(client: bigquery.Client, reference: bigquery.TableReference, label: str, value: str | None) -> None:
    """set the table's label ``label``, or remove it when ``value`` is ``None``.

    :param client: the client
    :ptype client: bigquery.Client
    :param reference: the table
    :ptype reference: bigquery.TableReference
    :param label: the label's key
    :ptype label: str
    :param value: its value, or ``None`` to remove it
    :ptype value: str | None
    :return: nothing
    :rtype: None
    :raises google.api_core.exceptions.PreconditionFailed: when other stores kept changing the table first
    """
    for attempt in range(_TABLE_UPDATE_TRIES):
        held = client.get_table(reference)
        # the tables API removes a label whose value is sent as null
        held.labels = {**held.labels, label: value}
        try:
            client.update_table(held, ["labels"])
        except google_exceptions.PreconditionFailed:
            if attempt == _TABLE_UPDATE_TRIES - 1:
                raise
            log.info(
                "BigQuery L3 store: a table another store changed first is read again to set its label",
                extra={"extra_data": {"table": reference.table_id, "label": label, "attempt": attempt + 1}},
            )
        else:
            return


def _fill_default(
    client: bigquery.Client, dataset: bigquery.DatasetReference, table: str, column: str, expression: str
) -> None:
    """give a column added to a stored table its default, and the rows already stored that value.

    Both statements may be run again: the default is set to what it is, and only rows still holding null are
    written. A row inserted between the two takes the default, so no row is left without one.

    :param client: the client
    :ptype client: bigquery.Client
    :param dataset: the dataset
    :ptype dataset: bigquery.DatasetReference
    :param table: the table
    :ptype table: str
    :param column: the column
    :ptype column: str
    :param expression: its default, in GoogleSQL
    :ptype expression: str
    :return: nothing
    :rtype: None
    :raises google.api_core.exceptions.GoogleAPICallError: when BigQuery refuses a statement, or other writers
        still held the table after the wait
    """
    name, quoted = quoted_name(table), quoted_name(column)
    log.info(
        "BigQuery L3 store: giving a new column its default", extra={"extra_data": {"table": table, "column": column}}
    )
    _run(client, dataset, f"ALTER TABLE {name} ALTER COLUMN {quoted} SET DEFAULT {expression}")
    fill = f"UPDATE {name} SET {quoted} = {expression} WHERE {quoted} IS NULL"  # noqa: S608 - registered names
    started = time.monotonic()
    pause = _FIRST_FILL_RETRY_SECONDS
    while True:
        try:
            whole_read(
                _run(client, dataset, fill),
                kind="schema_change",
                reason="a defaulted column added to a stored table: every row stored before it takes the default once",
                ruling="Pace 2026-11-12: a schema change may read whole; coordinator 2026-11-12: schema_change admits unknown-schema",
                proof="packages/core/tests/unit/backends/test_bigquery_ddl.py::test_fill_default_writes_only_the_rows_stored_before_the_column",
                speed="packages/core/tests/live/test_bigquery_l3_store_live.py::test_ensure_table_speed_at_real_size",
            )
        except google_exceptions.GoogleAPICallError as lost:
            waited = time.monotonic() - started
            if not is_concurrent_abort(lost) or waited + pause > _FILL_WAIT_SECONDS:
                raise
            log.info(
                "BigQuery L3 store: a default's fill other writers ended is sent again",
                extra={
                    "extra_data": {
                        "table": table,
                        "column": column,
                        "waited_seconds": round(waited, 3),
                        "pause_seconds": round(pause, 3),
                    }
                },
            )
        else:
            return
        # runs on a worker thread (ensure_table blocks), so this holds no event loop
        time.sleep(pause)
        pause = min(pause * 2, _MOST_FILL_RETRY_SECONDS)
