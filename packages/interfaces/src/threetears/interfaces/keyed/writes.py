"""keyed writes' statements: the rows a key names updated or deleted, never a table's rows by a scan.

A collection's targeted write (a status flip, a stamp, a fence-checked save, a delete of one row, of a parent's rows
or of a batch of keys) names its rows by a leading part of a key, as a keyed read does::

    UPDATE <table> SET "c1" = $1, "c2" = now() WHERE "k1" = $2 AND "k2" = ANY($3::uuid[]) AND <where> RETURNING ...
    DELETE FROM <table> WHERE ("k1", "k2") IN (SELECT unnest($1::text[]), unnest($2::text[]::bigint[])) AND ...

``by`` pins columns (a value, ``None`` for ``IS NULL``, or an :class:`~threetears.interfaces.keyed.AnyOf`) and
``keys`` names a batch of keys (a :class:`~threetears.interfaces.keyed.KeyBatch`, ``batch`` keys a statement);
``where`` adds the write's own guards, each a fragment written as ``"col"`` from ``$1``; a value set may be an
expression (a :class:`~threetears.interfaces.keyed.Fragment`: ``now()``) or an :class:`Increment`. A write names a
key: one with neither ``by``, ``keys`` nor ``prefix`` is refused, never a write of every row.

A write of a stamped L3 table (``ROW_STAMPED``) by key writes its live rows alone, as every shared keyed read reads
them: its live guard (``NOT "gone"``) is added beside ``where``, so an update never changes a row a delete marked gone.
A write meant for gone rows (a revive of a gone key, a migration's backfill of every row) says so (``with_gone=True``).

Pure: :func:`update_keyed_statements` and :func:`delete_keyed_statements` write each statement and its binds;
``threetears.core.keyed.update_keyed`` / ``delete_keyed`` run them, and a writer with no 3tears core runs them on its
own connection (``execute``; ``fetch`` for its ``RETURNING`` rows).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from threetears.interfaces.keyed.filters import (
    Fragment,
    Pin,
    assigned,
    by_conditions,
    narrowing,
    prefix_conditions,
    quote_identifier,
    quoted_table,
    renumbered,
)
from threetears.interfaces.keyed.keys import live_guard, stamped_table, stated_literals
from threetears.interfaces.keyed.rows import (
    DEFAULT_KEY_BATCH,
    PLAIN_KEYS,
    KeyBatch,
    KeyBinder,
    KeyChunk,
    _typed_array,
    null_split,
)

__all__ = [
    "Increment",
    "KeyedWrite",
    "StageMode",
    "StageWrite",
    "delete_keyed_statements",
    "live_written",
    "update_keyed_statements",
]


@dataclass(frozen=True)
class KeyedWrite:
    """what a keyed write did.

    :param count: the rows it wrote (the statements' own status, or their returned rows)
    :ptype count: int
    :param rows: the rows it returned (``returning``), in no promised order; empty when it returned none
    :ptype rows: list[dict[str, Any]]
    """

    count: int
    rows: list[dict[str, Any]]

    @property
    def row(self) -> dict[str, Any] | None:
        """the first row returned, or None when none was: what ``fetchrow`` answered of a one-statement write's
        ``RETURNING``.

        :return: the row, or None
        :rtype: dict[str, Any] | None
        """
        return self.rows[0] if self.rows else None

    @property
    def value(self) -> Any:
        """the first returned row's first column, or None when no row was returned: what ``fetchval`` answered of a
        one-statement write's ``RETURNING``.

        :return: the value, or None
        :rtype: Any
        """
        return next(iter(self.rows[0].values())) if self.rows else None


@dataclass(frozen=True)
class Increment:
    """a SET value adding to the column's own: ``"col" = "col" + $n``.

    :param amount: what is added (negative to subtract)
    :ptype amount: Any
    """

    amount: Any


def _named(keys: KeyBatch, chunk: KeyChunk, first: int, natively: bool, binder: KeyBinder) -> tuple[str, list[Any]]:
    """the condition naming ``chunk``'s keys in a write, placeholders from ``first``: ONE array a column (a plain
    column's list, of its type where the connection binds it natively, else of texts; an Arrow column's literal text),
    a list of placeholders for a database with none. A null-safe batch is named a NULL pattern at a time
    (:func:`~threetears.interfaces.keyed.rows.null_split`), never here.

    :param keys: the batch's shape
    :ptype keys: KeyBatch
    :param chunk: the keys of one statement, one sequence a key column
    :ptype chunk: KeyChunk
    :param first: the first placeholder's number
    :ptype first: int
    :param natively: whether the connection binds typed arrays natively
    :ptype natively: bool
    :param binder: how the key columns bind
    :ptype binder: KeyBinder
    :return: the condition and its parameters
    :rtype: tuple[str, list[Any]]
    """
    if keys.as_text:
        raise ValueError(
            "a key batch spelled as text is a read's (its texts are written over t): a write names its keys"
        )
    if keys.null_safe:
        raise ValueError("a null-safe batch is named a NULL pattern at a time (null_split), each by equality")
    columns = [quote_identifier(column) for column in keys.columns]
    width = len(columns)
    count = len(chunk[0])
    if keys.as_list:
        listed = [binder.listed(column) for column in chunk]
        if width == 1:
            marks = ", ".join(f"${first + place}" for place in range(count))
            return f"{columns[0]} IN ({marks})", listed[0]
        rows = ", ".join(
            "(" + ", ".join(f"${first + row * width + index}" for index in range(width)) + ")" for row in range(count)
        )
        return f"({', '.join(columns)}) IN ({rows})", [value for key in zip(*listed, strict=True) for value in key]
    arrays: list[Any] = []
    typed: list[str] = []
    for index, values in enumerate(chunk):
        cast = keys.cast(index)
        bound, kind = binder.array(values, cast, natively)
        arrays.append(bound)
        typed.append(_typed_array(first + index, cast, kind))
    if width == 1:
        return f"{columns[0]} = ANY({typed[0]})", arrays
    return f"({', '.join(columns)}) IN (SELECT {', '.join(f'unnest({array})' for array in typed)})", arrays


def _guarded(
    by: Mapping[str, Any],
    where: Sequence[Fragment],
    table: str,
    first: int,
    named: tuple[str, list[Any]] | None,
    alias: str | None = None,
    prefix: Mapping[str, str] | None = None,
) -> tuple[str, list[Any]]:
    """the conditions naming a write's rows (its ``WHERE``): its keys, ``by``, ``prefix``, then ``where``,
    placeholders from ``first``.

    :raises ValueError: when neither keys, ``by`` nor ``prefix`` name a column
    """
    if not by and named is None and not prefix:
        raise ValueError(f"a keyed write of {table} names the key of the rows it writes (by=, keys= or prefix=)")
    conditions: list[str] = []
    params: list[Any] = []
    if named is not None:
        conditions.append(named[0])
        params += named[1]
    # a text a declared partial index's predicate names is written as its literal, as a keyed read writes it
    # (keys.stated_literals; coordinator ruling 2026-11-14): ``status = $3`` cannot prove the reaper's ``WHERE status =
    # 'dispatching'`` under PostgreSQL's generic plan, which a write a timer runs reaches after five runs
    pinned, values = by_conditions(by, first=first + len(params), alias=alias, stated=stated_literals(table))
    conditions += pinned
    params += values
    if prefix:
        ranged, bounds = prefix_conditions(prefix, first=first + len(params), alias=alias)
        conditions += ranged
        params += bounds
    for fragment in where:
        conditions.append(narrowing(fragment, first - 1 + len(params)))
        params += list(fragment.params)
    return " AND ".join(conditions), params


def _returning(columns: Sequence[str]) -> str:
    return f" RETURNING {', '.join(quote_identifier(column) for column in columns)}" if columns else ""


def _chunks(keys: KeyBatch | None, batch: int, binder: KeyBinder) -> list[KeyChunk] | list[None]:
    if keys is None:
        return [None]
    if batch < 1:
        raise ValueError(f"a keyed write names at least one key a statement, got {batch}")
    if any(isinstance(column, Pin) for column in keys.columns):
        raise ValueError("a key batch by an expression (Pin) is a read's: a write names its rows by its key columns")
    unique = binder.distinct(keys)
    total = len(unique[0])
    return [tuple(column[start : start + batch] for column in unique) for start in range(0, total, batch)]


def _statements(
    table: str,
    assignments: Sequence[str] | None,
    head_params: Sequence[Any],
    *,
    keys: KeyBatch | None,
    by: Mapping[str, Any],
    where: Sequence[Fragment],
    returning: Sequence[str],
    batch: int,
    prefix: Mapping[str, str] | None,
    natively: bool,
    binder: KeyBinder,
) -> list[tuple[str, list[Any]]]:
    """an ``UPDATE ... SET <assignments>`` (a ``DELETE`` when None) once a batch of ``keys`` (once when None)."""
    statements: list[tuple[str, list[Any]]] = []
    first = len(head_params) + 1
    for chunk in _chunks(keys, batch, binder):
        if keys is not None and not chunk:
            continue
        for named_keys, pinned in _patterns(keys, chunk, by, binder):
            named = None if named_keys is None else _named(*named_keys, first, natively, binder)
            named_rows, params = _guarded(pinned, where, table, first, named, prefix=prefix)
            tail = _returning(returning)
            if assignments is None:
                sql = f"DELETE FROM {quoted_table(table)} WHERE {named_rows}{tail}"
            else:
                sql = f"UPDATE {quoted_table(table)} SET {', '.join(assignments)} WHERE {named_rows}{tail}"
            statements.append((sql, [*head_params, *params]))
    return statements


def _patterns(
    keys: KeyBatch | None, chunk: KeyChunk | None, by: Mapping[str, Any], binder: KeyBinder
) -> list[tuple[tuple[KeyBatch, KeyChunk] | None, Mapping[str, Any]]]:
    """the keys one statement names and the columns it pins: the chunk's keys and ``by``, or for a null-safe batch
    one statement a NULL pattern (:func:`null_split`: its NULL parts pinned ``IS NULL`` beside ``by``, the rest named
    by equality, so the key's index finds every row; never ``IS NOT DISTINCT FROM`` a key, which no index reads)."""
    if keys is None or chunk is None:
        return [(None, by)]
    if not keys.null_safe:
        return [((keys, chunk), by)]
    return [
        (None if group.keys is None else (group.keys, tuple(group.keys.keys)), {**by, **dict.fromkeys(group.nulled)})
        for group in null_split(keys, chunk, binder)
    ]


def live_written(
    table: str,
    values: Mapping[str, Any],
    where: Sequence[Fragment],
    *,
    with_gone: bool = False,
    l3: bool = True,
    row: str | None = None,
) -> tuple[Fragment, ...]:
    """a keyed update's guards, with a stamped L3 table's live guard beside them (``NOT "gone"``,
    :func:`~threetears.interfaces.keyed.keys.live_guard`): the update then writes live rows alone, never one a delete
    marked gone, as every shared keyed read reads them. Unchanged for a write ``with_gone`` (a revive, a backfill of
    every row), one that does not go to L3 (a local copy holds only live rows), or a table no stamped declaration names.

    WHY at the write, not at each caller: a write by key that names a gone row changes it in place (its epoch risen,
    its columns rewritten) and one setting the flag false revives it, so the guard is the write's own, as it is a read's
    (``threetears.core.keyed.live_only``); a guard the caller already states (``mark_gone_keyed``'s) is sent once.

    :param table: the table written, as its schema names it
    :ptype table: str
    :param values: the columns the update sets
    :ptype values: Mapping[str, Any]
    :param where: the update's own guards
    :ptype where: Sequence[Fragment]
    :param with_gone: the update writes gone rows too (a revive, a backfill of every row)
    :ptype with_gone: bool
    :param l3: whether the update goes to L3
    :ptype l3: bool
    :param row: how the statement names the row written (the quoted table, beside a joined source); None for its
        columns unqualified
    :ptype row: str | None
    :return: the guards to write by
    :rtype: tuple[Fragment, ...]
    :raises ValueError: when an update of a stamped table's live rows sets the gone flag false: a revive, which writes
        gone rows and says so (``with_gone=True``), never a no-op
    """
    declared = stamped_table(table, l3=l3)
    if declared is None or with_gone:
        return tuple(where)
    if declared.gone in values and values[declared.gone] is False:
        raise ValueError(
            f"an update of {table} sets {declared.gone!r} false: a revive of a gone row, which a write of live rows "
            "alone never finds; name it with_gone=True"
        )
    guard = live_guard(declared, row)
    if any(fragment.sql == guard and not fragment.params for fragment in where):
        return tuple(where)
    return (*where, Fragment(guard))


def update_keyed_statements(
    table: str,
    *,
    values: Mapping[str, Any],
    by: Mapping[str, Any] | None = None,
    keys: KeyBatch | None = None,
    where: Sequence[Fragment] = (),
    returning: Sequence[str] = (),
    batch: int = DEFAULT_KEY_BATCH,
    prefix: Mapping[str, str] | None = None,
    natively: bool = False,
    binder: KeyBinder = PLAIN_KEYS,
    with_gone: bool = False,
    l3: bool = True,
) -> list[tuple[str, list[Any]]]:
    """every statement setting ``values`` on the rows of ``table`` that ``keys`` and ``by`` (and ``where``) name, and
    its binds: what ``threetears.core.keyed.update_keyed`` sends.

    :param table: the table (``schema.table``), a TRUSTED identifier
    :ptype table: str
    :param values: column -> its new value (None written as the literal ``NULL``, binding nothing), an
        :class:`Increment`, or a :class:`Fragment` expression (``now()``, its
        placeholders from ``$1``); columns are TRUSTED identifiers
    :ptype values: Mapping[str, Any]
    :param by: columns pinned (a leading part of the table's key, or of an index declared for the write), each a
        value, ``None`` (``IS NULL``) or an ``AnyOf``
    :ptype by: Mapping[str, Any] | None
    :param keys: a batch of keys the rows are named by, ``batch`` keys a statement; none when None
    :ptype keys: KeyBatch | None
    :param where: guards beside the key, each a fragment written as ``"col"`` from ``$1``
    :ptype where: Sequence[Fragment]
    :param returning: the columns the written rows return; none when empty
    :ptype returning: Sequence[str]
    :param batch: the most keys a statement names
    :ptype batch: int
    :param prefix: text key columns -> the prefix the rows written start with, a range in ``COLLATE "C"`` order
    :ptype prefix: Mapping[str, str] | None
    :param natively: whether the connection binds typed arrays natively (asyncpg's own)
    :ptype natively: bool
    :param binder: how the key columns bind (``PLAIN_KEYS``, or ``threetears.core.keyed``'s Arrow binder)
    :ptype binder: KeyBinder
    :param with_gone: write a stamped table's gone rows too (a revive, a backfill of every row); its live rows alone
        when False (:func:`live_written`)
    :ptype with_gone: bool
    :param l3: whether the statements go to L3, where a stamped table's gone rows are (a local copy holds none)
    :ptype l3: bool
    :return: each statement and its binds, one a batch of keys (one for ``by`` alone); none for an empty batch
    :rtype: list[tuple[str, list[Any]]]
    :raises ValueError: when ``values`` is empty, neither ``by``, ``keys`` nor ``prefix`` names a column, a prefix is
        empty or not text, or an update of a stamped table's live rows sets its gone flag false (:func:`live_written`)
    """
    if not values:
        raise ValueError(f"an update of {table} sets at least one column")
    assignments: list[str] = []
    params: list[Any] = []
    for column, value in values.items():
        quoted = quote_identifier(column)
        if isinstance(value, Fragment):
            assignments.append(f"{quoted} = {renumbered(value, len(params))}")
            params += list(value.params)
        elif isinstance(value, Increment):
            params.append(value.amount)
            assignments.append(f"{quoted} = {quoted} + ${len(params)}")
        else:
            assignments.append(assigned(column, value, params))
    return _statements(
        table,
        assignments,
        params,
        keys=keys,
        by=by or {},
        where=live_written(table, values, where, with_gone=with_gone, l3=l3),
        returning=returning,
        batch=batch,
        prefix=prefix,
        natively=natively,
        binder=binder,
    )


def delete_keyed_statements(
    table: str,
    *,
    by: Mapping[str, Any] | None = None,
    keys: KeyBatch | None = None,
    where: Sequence[Fragment] = (),
    returning: Sequence[str] = (),
    batch: int = DEFAULT_KEY_BATCH,
    prefix: Mapping[str, str] | None = None,
    natively: bool = False,
    binder: KeyBinder = PLAIN_KEYS,
) -> list[tuple[str, list[Any]]]:
    """every statement deleting the rows of ``table`` that ``keys`` and ``by`` (and ``where``) name, and its binds:
    what ``threetears.core.keyed.delete_keyed`` sends.

    :param table: the table (``schema.table``), a TRUSTED identifier
    :ptype table: str
    :param by: columns pinned, as :func:`update_keyed_statements` takes them
    :ptype by: Mapping[str, Any] | None
    :param keys: a batch of keys the rows are named by, ``batch`` keys a statement; none when None
    :ptype keys: KeyBatch | None
    :param where: guards beside the key, each a fragment written as ``"col"`` from ``$1``
    :ptype where: Sequence[Fragment]
    :param returning: the columns the deleted rows return; none when empty
    :ptype returning: Sequence[str]
    :param batch: the most keys a statement names
    :ptype batch: int
    :param prefix: text key columns -> the prefix the rows deleted start with
    :ptype prefix: Mapping[str, str] | None
    :param natively: whether the connection binds typed arrays natively (asyncpg's own)
    :ptype natively: bool
    :param binder: how the key columns bind (``PLAIN_KEYS``, or ``threetears.core.keyed``'s Arrow binder)
    :ptype binder: KeyBinder
    :return: each statement and its binds
    :rtype: list[tuple[str, list[Any]]]
    :raises ValueError: when neither ``by``, ``keys`` nor ``prefix`` names a column, or a prefix is empty or not text
    """
    return _statements(
        table,
        None,
        [],
        keys=keys,
        by=by or {},
        where=where,
        returning=returning,
        batch=batch,
        prefix=prefix,
        natively=natively,
        binder=binder,
    )


class StageMode(StrEnum):
    """how :func:`apply_stage` writes a stage into its table."""

    #: the table's rows the stage's keys name are replaced by the stage's rows
    REPLACE = "replace"
    #: each stage row inserted, or the row of its key updated to it
    UPSERT = "upsert"
    #: only what differs: the table's rows the stage holds other values for are replaced, its new keys inserted,
    #: rows the stage holds as they are left untouched
    DIFFERENCE = "difference"
    #: each stage row inserted as it is: nothing deleted, a key staged again (or already held) kept twice; for a
    #: table whose key allows it (a log of keys, each pass's rows)
    APPEND = "append"


@dataclass(frozen=True)
class StageWrite:
    """what :func:`apply_stage` wrote.

    :param deleted: the table's rows deleted (replaced)
    :ptype deleted: int
    :param written: the stage's rows inserted or upserted
    :ptype written: int
    """

    deleted: int
    written: int
