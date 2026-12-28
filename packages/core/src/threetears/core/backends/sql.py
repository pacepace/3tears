"""``SqlL3Backend`` — the default L3 backend over an asyncpg-shaped pool.

Implements **both** L3-tier protocols:

- :class:`~threetears.core.backends.protocol.L3Backend` — the raw-SQL transport, by
  delegating to the wrapped pool (``fetch`` / ``fetchrow`` / ``execute`` / ``acquire`` /
  ``transaction``; ``execute_batch`` runs the batch in one pool transaction).
- :class:`~threetears.core.backends.protocol.DurableStore` — the structured ops, by
  *generating* parameterized SQL (``fetch_one`` → SELECT, ``upsert`` →
  INSERT…ON CONFLICT, ``delete`` → DELETE, ``scan`` → SELECT…WHERE). This is the
  reference SQL implementation of the same structured contract the git store (``GitDurableStore``)
  satisfies with file read/write/delete + commit.

**Schema awareness.** A :class:`~threetears.core.collections.schema_backed.SchemaBackedCollection`
registers its :class:`TableSchema` via :meth:`SqlL3Backend.register_schema`. Once a schema
is registered for a table, the structured ops generate **schema-aware** SQL (declared-
columns-only SELECT with ``VECTOR``/``TSVECTOR`` ``::text`` projection casts, ``::jsonb`` /
``::vector`` write casts, composite-PK WHERE, server-default column dropping, CAS fencing,
``on_conflict`` modes) + read/write codec — byte-identical to the hand-rolled collection
path it replaces. When **no** schema is registered for a table, the generic ``SELECT *`` /
INSERT path is used (the contract a non-collection caller of :class:`DurableStore` relies on).

The wrapped pool is the previously-untyped ``l3_pool`` (a bare asyncpg ``Pool`` or the
``NatsProxyL3Backend``); ``SqlL3Backend`` is the named, protocol-conformant wrapper the
``L3Backend``-retyped registry/base resolve to.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import operator
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal, TYPE_CHECKING
from urllib.parse import urlparse, urlsplit
from urllib.request import url2pathname

from threetears.interfaces.keyed.rows import DeclaredKey, KeyValues
from threetears.observe import get_logger, slow_path

import threetears.core.backends.schema_sql as schema_sql
from threetears.core.arrow_distinct import distinct_scopes
from threetears.core.backends.arrow_copy import (
    NO_JSON_VECTOR_DOOR,
    ArrowWriteDoorClosedError,
    arrow_copy_available,
    column_max,
    column_min,
    planned_write_table,
    text_cast_type,
    write_type,
)
from threetears.core.backends.broker_generation import StampedScopes, naming_commit_s_min, stamped_send, stamping_write
from threetears.core.backends.arrow_reply import l3_fetch_arrow
from threetears.core.backends.dialect import known_on_yugabyte
from threetears.core.backends.read_bounds import answers_directly, bounded_call, read_bounds
from threetears.core.backends.protocol import (
    L3_RAIL_ROW_CAP,
    ArrowWritePlan,
    Distance,
    L3AnswerCutError,
    L3Page,
    FileLoad,
    LoadFile,
    LoadingStore,
    LoadResult,
    TruncatingStore,
    parse_rowcount,
)
from threetears.core.backends.row_filter import (
    PostgresSpelling,
    RowFilter,
    conditions,
    delete_named,
    filters_to_delete,
    nearest_checked,
    projected,
    read_where,
)
from threetears.core.declared import whole_read
from threetears.core.loop_turns import STEP_ITEMS, LoopTurns, emptied, emptied_in_turns, stepped
from threetears.core.ddl.ddl_lock import database_ddl_lock
from threetears.core.ddl.row_epoch import (
    EPOCH_COLUMN,
    GONE_COLUMN,
    AppendOnlyWriteError,
    RowEpoch,
    UnstampedWriteError,
    lane_record,
    next_epoch,
    touch_lane_marks,
    touch_last_epoch_sql,
)
from threetears.core.ddl.run_markers import record_table_reset, run_markers_insert_sql, table_reset_marker_sql
from threetears.core.ddl.tenant_moves import moves_returned, note_moves
from threetears.core.ddl.session import ConnectionSession
from threetears.core.keyed._filters import binds_native_arrays
from threetears.core.keyed.binding import binder_for
from threetears.core.keyed.point import read_nearest, read_row
from threetears.core.keyed.rows import KeyBatch
from threetears.core.keyed.writes import delete_keyed, update_keyed
from threetears.interfaces.keyed.filters import Fragment, Selected
from threetears.interfaces.keyed.point import Nearest
from threetears.core.keyset import read_keyset_pages
from threetears.core.sql_fragments import as_written, quote_identifier
from threetears.core.utils._run_again import committing_in_parts, committing_in_parts_if_several
from threetears.core.utils.serialization_retry import retry_serialization_conflicts

try:
    import httpx

    _HTTPX = True
except ImportError:  # NOSILENT: the http extra is optional; a load naming an https file says so without it
    _HTTPX = False

try:
    import pyarrow.parquet as pq

    _PARQUET = True
except ImportError:  # NOSILENT: the snapshot extra is optional; a load of parquet files says so without it
    _PARQUET = False

if TYPE_CHECKING:
    from threetears.core.collections.schema_backed import Column, TableSchema

__all__ = ["SqlL3Backend", "bound_request_connection"]

_logger = get_logger(__name__)

_ON_CONFLICT_VALUES = frozenset({"update", "ignore", "raise"})

#: the asyncpg module whose release path raises the masking AttributeError.
_ASYNCPG_POOL_FILE = os.path.join("asyncpg", "pool.py")


def _is_asyncpg_release_race(exc: AttributeError) -> bool:
    """Whether ``exc`` is asyncpg's pool-release race masking the query's own error.

    asyncpg 0.31.0's ``PoolConnectionHolder.release`` waits for an in-flight cancellation
    after a query fails. If the server closes the connection during that wait, the holder's
    connection is cleared, and release then calls ``reset`` on ``None``. The resulting
    ``AttributeError`` escapes ``pool.acquire()``'s exit and replaces the error the query
    actually raised, which survives only as ``__context__``. Recognised by all three: raised
    inside asyncpg's ``pool.py``, on a ``None`` object, with an exception already in flight.

    :param exc: the AttributeError a pool call raised
    :ptype exc: AttributeError
    :return: whether it is the release race rather than a real attribute error
    :rtype: bool
    """
    tb = exc.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    raised_in_pool = tb is not None and tb.tb_frame.f_code.co_filename.endswith(_ASYNCPG_POOL_FILE)
    return raised_in_pool and exc.obj is None and exc.__context__ is not None


@contextmanager
def _unmask_asyncpg_release_race() -> Iterator[None]:
    """Re-raise the query's own error when asyncpg's release race has masked it.

    Any other ``AttributeError`` propagates unchanged.

    :return: context manager wrapping one pool call
    :rtype: Iterator[None]
    :raises BaseException: the exception the query raised, in place of the masking one
    """
    try:
        yield
    except AttributeError as exc:
        original = exc.__context__
        if not _is_asyncpg_release_race(exc) or original is None:
            raise
        _logger.warning(
            "asyncpg pool release raced a server-side close and masked the query's own "
            "error; raising the original %s instead of the release AttributeError",
            type(original).__name__,
        )
        raise original from None


# ── request-scoped L3 connection (per-request transaction; RLS session-GUC support) ─────────
# When a connection is bound here, every ``SqlL3Backend`` op in the async context runs ITS
# statements on that one connection -- so a hub request can open ONE transaction, set a
# txn-local session GUC (e.g. RLS's ``app.customer_ids``) on it, and have every collection
# read/write in the request share that transaction + GUC, instead of each statement taking a
# fresh autocommit connection from the pool. UNBOUND (the default) the behaviour is unchanged:
# ops go straight to the pool exactly as before. The binder owns the connection lifecycle +
# the transaction; ``SqlL3Backend`` only READS this var.
_request_l3_conn: ContextVar[Any | None] = ContextVar("threetears_request_l3_conn", default=None)


@asynccontextmanager
async def bound_request_connection(conn: Any) -> AsyncIterator[Any]:
    """Bind ``conn`` as the request-scoped L3 connection for the enclosing async context.

    Within the context, every :class:`SqlL3Backend` ``fetch`` / ``execute`` / ``transaction`` /
    ``acquire`` runs on ``conn`` (one transaction). The CALLER owns ``conn`` -- acquire it, open
    its transaction, set any session/txn GUCs, then enter this context; this helper only sets +
    resets the context variable. Nested binds restore the previous binding on exit.

    :param conn: an asyncpg-shaped connection already inside a transaction.
    :ptype conn: Any
    :return: async iterator yielding ``conn``.
    :rtype: AsyncIterator[Any]
    """
    token = _request_l3_conn.set(conn)
    try:
        yield conn
    finally:
        _request_l3_conn.reset(token)


class _BoundConnCM:
    """Async-CM yielding an already-bound request connection WITHOUT acquiring/releasing it.

    Returned by :meth:`SqlL3Backend.acquire` / :meth:`SqlL3Backend.transaction` when a request
    connection is bound, so explicit-connection / transactional code reuses the one request
    transaction instead of escaping to a fresh pooled connection (which would miss the request's
    session GUC and, under RLS ``FORCE``, see zero rows). Enter/exit are no-ops: the binder owns
    the connection's lifecycle and transaction.
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def __aenter__(self) -> Any:
        return self._conn

    async def __aexit__(self, *exc: object) -> None:
        return None


def _unstamped(table: str) -> UnstampedWriteError:
    """the refusal of a write to a table that declares a row epoch, of a row that carries none.

    :param table: the table
    :ptype table: str
    :return: the error
    :rtype: UnstampedWriteError
    """
    return UnstampedWriteError(
        f"{table} declares a row epoch: every row written carries the epoch of its write ({EPOCH_COLUMN!r}), and a row "
        f"of this write has none. Write it through its collection on a transaction that took its write's turn "
        f"(ScopeEpochs.touch), which stamps it; a load from files names its write's version (write_version)"
    )


def _refuse_unstamped_rows(schema: Any, table: str, rows: Iterable[Mapping[str, Any]]) -> None:
    """refuse rows of a table that declares a row epoch when any carries none: before anything is sent, so a write
    that would leave the newest version of a key unknowable never reaches L3.

    :param schema: the table's registered schema
    :ptype schema: TableSchema
    :param table: the table
    :ptype table: str
    :param rows: the rows
    :ptype rows: Iterable[Mapping[str, Any]]
    :return: nothing
    :rtype: None
    :raises UnstampedWriteError: when a row carries no epoch
    """
    if getattr(schema, "row_epoch", None) is not None and any(row.get(EPOCH_COLUMN) is None for row in rows):
        raise _unstamped(table)


def _refuse_unstamped_arrow(schema: Any, table: str, rows: Any) -> None:
    """:func:`_refuse_unstamped_rows` for rows in an Arrow table: its epoch column, read by Arrow's null count, never a
    Python value a row.

    :param schema: the table's registered schema
    :ptype schema: TableSchema
    :param table: the table
    :ptype table: str
    :param rows: the rows
    :ptype rows: pyarrow.Table
    :return: nothing
    :rtype: None
    :raises UnstampedWriteError: when the rows have no epoch column, or a row's is null
    """
    if getattr(schema, "row_epoch", None) is None:
        return
    if EPOCH_COLUMN not in rows.column_names or rows.column(EPOCH_COLUMN).null_count:
        raise _unstamped(table)


def _stamps(schema: Any) -> bool:
    """whether a write of ``schema``'s table stamps row epochs: it declares one (``TableSchema.stamps_epoch``,
    ``row_versions`` or ``ROW_STAMPED``). Read duck-typed, as this module reads a schema.

    :param schema: the table's registered schema, or None
    :ptype schema: TableSchema | None
    :return: whether it does
    :rtype: bool
    """
    return getattr(schema, "row_epoch", None) is not None


def _stamp_of(schema: Any, epoch: Any) -> int | None:
    """the lowest row epoch a write of ``schema``'s table sends as its stamp (``stamping_write``), from the one epoch
    its rows carry: None for a table that stamps none, whatever column of that name it holds (``scope_epochs``).

    :param schema: the table's registered schema, or None
    :ptype schema: TableSchema | None
    :param epoch: the rows' epoch
    :ptype epoch: Any
    :return: the stamp, or None
    :rtype: int | None
    """
    return int(epoch) if _stamps(schema) and epoch is not None else None


def _versions(schema: Any) -> RowEpoch | None:
    """``schema``'s row-epoch declaration when it is a versioned table's (``row_versions``): the scope column its rows
    name, and the scope epochs table and prefix those scopes are touched in. None for any other table.

    :param schema: the table's registered schema, or None
    :ptype schema: TableSchema | None
    :return: the declaration, or None
    :rtype: RowEpoch | None
    """
    declared = getattr(schema, "row_epoch", None)
    return declared if isinstance(declared, RowEpoch) and declared.versions else None


def _touched(declared: RowEpoch | None, values: Any, s_min: int | None, s_max: int | None) -> StampedScopes | None:
    """what a versioned write's rows touch (``stamped_send``): the distinct scopes of their scope column ``values``
    (:func:`~threetears.core.arrow_distinct.distinct_scopes`, by Arrow) and their stamps. None for a write of any
    other table, or one that stamps nothing. Pure, for the building thread.

    :param declared: the table's declaration, when versioned (:func:`_versions`)
    :ptype declared: RowEpoch | None
    :param values: the rows' scope column: an Arrow column, or the values as bound
    :ptype values: Any
    :param s_min: the rows' lowest stamp
    :ptype s_min: int | None
    :param s_max: their highest
    :ptype s_max: int | None
    :return: the scopes and stamps, or None
    :rtype: StampedScopes | None
    """
    if declared is None or declared.epochs is None or s_min is None or s_max is None:
        return None
    return StampedScopes(
        epochs=declared.epochs,
        scopes=distinct_scopes(values, declared.scope_prefix),
        s_min=int(s_min),
        s_max=int(s_max),
    )


def _row_touched(schema: Any, row: Mapping[str, Any]) -> StampedScopes | None:
    """:func:`_touched` of one row: its scope, as bound, and its one stamp.

    :param schema: the table's registered schema
    :ptype schema: TableSchema
    :param row: the row
    :ptype row: Mapping[str, Any]
    :return: the scopes and stamps, or None
    :rtype: StampedScopes | None
    """
    declared = _versions(schema)
    epoch = row.get(EPOCH_COLUMN)
    if declared is None or declared.scope is None or epoch is None:
        return None
    value = schema_sql.normalize_write_value(schema.column(declared.scope), row.get(declared.scope))
    return _touched(declared, [value], int(epoch), int(epoch))


def _bound_touched(
    schema: Any, names: Sequence[str], params: Sequence[Sequence[Any]], lowest: int | None, highest: int | None
) -> StampedScopes | None:
    """:func:`_touched` of a bulk write's bound rows: their scope column taken out of every row's parameters by the
    interpreter's C loop (``map`` and ``itemgetter``, no Python step a row) into one Arrow array. Pure, for the thread.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param names: the columns every row's parameters name, in order
    :ptype names: Sequence[str]
    :param params: each row's parameters
    :ptype params: Sequence[Sequence[Any]]
    :param lowest: the rows' lowest stamp
    :ptype lowest: int | None
    :param highest: their highest
    :ptype highest: int | None
    :return: the scopes and stamps, or None
    :rtype: StampedScopes | None
    :raises ValueError: when the rows of a versioned table do not name its scope column
    """
    declared = _versions(schema)
    if declared is None or declared.scope is None or not params:
        return None
    if declared.scope not in names:
        raise ValueError(f"{schema.name}: a versioned table's rows name its scope column {declared.scope!r}")
    position = list(names).index(declared.scope)
    return _touched(declared, list(map(operator.itemgetter(position), params)), lowest, highest)


def _loaded_touched(schema: Any, names: Sequence[str], records: Sequence[Any]) -> StampedScopes | None:
    """:func:`_bound_touched` of a loaded file's records, their stamps read by the interpreter's C loop (``map`` and
    ``itemgetter``, no Python step a row). Pure, for a thread.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param names: the columns each record holds, in order
    :ptype names: Sequence[str]
    :param records: the records; at least one
    :ptype records: Sequence[Any]
    :return: the scopes and stamps, or None
    :rtype: StampedScopes | None
    """
    epoch_at = list(names).index(EPOCH_COLUMN)
    lowest = min(map(operator.itemgetter(epoch_at), records))
    highest = max(map(operator.itemgetter(epoch_at), records))
    return _bound_touched(schema, names, records, int(lowest), int(highest))


def _planned_stamped(
    rows: Any, plan: ArrowWritePlan, stamps: bool, loop: asyncio.AbstractEventLoop | None = None
) -> tuple[Any, int | None]:
    """an Arrow write's request table (:func:`~threetears.core.backends.arrow_copy.planned_write_table`) and, for a
    table that stamps, the lowest epoch its rows carry, read by Arrow; pure, for a thread.

    :param rows: the rows
    :ptype rows: pyarrow.Table
    :param plan: the write's plan
    :ptype plan: ArrowWritePlan
    :param stamps: whether the table stamps row epochs
    :ptype stamps: bool
    :param loop: the caller's event loop, handed the turns of a jsonb or vector column converted a value at a time
        (:func:`~threetears.core.backends.arrow_copy.planned_write_table`); None off any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the request table, and the lowest stamp or None
    :rtype: tuple[pyarrow.Table, int | None]
    """
    planned = planned_write_table(rows, plan.columns, sort_by=plan.sort_by, text_cast=dict(plan.text_cast), loop=loop)
    lowest = column_min(rows, EPOCH_COLUMN) if stamps else None
    return planned, None if lowest is None else int(lowest)


def _planned_touched(
    schema: Any, rows: Any, plan: ArrowWritePlan, stamps: bool, loop: asyncio.AbstractEventLoop | None = None
) -> tuple[Any, int | None, StampedScopes | None]:
    """:func:`_planned_stamped`, and what a versioned table's rows touch (:func:`_arrow_touched`): pure, for a thread.

    :param schema: the table's registered schema, or None
    :ptype schema: TableSchema | None
    :param rows: the rows
    :ptype rows: pyarrow.Table
    :param plan: the write's plan
    :ptype plan: ArrowWritePlan
    :param stamps: whether the write stamps row epochs
    :ptype stamps: bool
    :param loop: the caller's event loop, handed the build's turns; None off any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the request table, the lowest stamp or None, and the scopes touched or None
    :rtype: tuple[pyarrow.Table, int | None, StampedScopes | None]
    """
    planned, lowest = _planned_stamped(rows, plan, stamps, loop)
    return planned, lowest, _arrow_touched(schema, rows, lowest)


def _arrow_touched(schema: Any, rows: Any, lowest: int | None) -> StampedScopes | None:
    """:func:`_touched` of an Arrow write's rows: their scope column and highest stamp, both read by Arrow. Pure, for
    the build thread.

    :param schema: the table's registered schema
    :ptype schema: TableSchema
    :param rows: the rows
    :ptype rows: pyarrow.Table
    :param lowest: their lowest stamp; None for a write that stamps none
    :ptype lowest: int | None
    :return: the scopes and stamps, or None
    :rtype: StampedScopes | None
    :raises ValueError: when the rows of a versioned table carry no scope column
    """
    declared = _versions(schema)
    if declared is None or declared.scope is None or lowest is None:
        return None
    if declared.scope not in rows.column_names:
        raise ValueError(f"{schema.name}: a versioned table's rows carry its scope column {declared.scope!r}")
    return _touched(declared, rows.column(declared.scope), lowest, int(column_max(rows, EPOCH_COLUMN)))


def _stamped_table(schema: Any) -> bool:
    """whether ``schema`` declares a stamped table (``ROW_STAMPED``: one row a key, updated in place). Read duck-typed,
    as this module reads a schema.

    :param schema: the table's registered schema, or None
    :ptype schema: TableSchema | None
    :return: whether it does
    :rtype: bool
    """
    return _stamps(schema) and not getattr(schema, "versioned", False)


#: pgvector's operator for each distance a nearest read orders by
_NEAREST_OPERATORS: Final[Mapping[str, str]] = MappingProxyType({"cosine": "<=>", "euclidean": "<->"})
#: the name a nearest read's rows carry one less their distance under, until the store answers the distance itself
_NEAREST_SIMILARITY: Final = "_tt3_nearness"
#: the column types asyncpg holds no codec for, read as their text
_READ_AS_TEXT: Final[frozenset[str]] = frozenset({"vector", "tsvector"})


def _as_read(column: Column) -> str | Selected:
    """a column as a nearest read selects it: by name, or as its text where asyncpg holds no codec for its type.

    :param column: the column
    :ptype column: Column
    :return: the column's name, or the expression reading its text under its name
    :rtype: str | Selected
    """
    if column.column_type in _READ_AS_TEXT:
        return Selected(f"t.{quote_identifier(column.name)}::text", column.name)
    return column.name


def _refuse_versioned_delete(schema: Any, table: str) -> None:
    """refuse a ``DELETE`` of a table that declares a row epoch before anything is sent. A versioned table
    (``TableSchema.versioned``) is append-only: a delete of a key is a "gone" marker (``SchemaBackedCollection.
    delete_rows``, :meth:`SqlL3Backend.mark_gone`), a whole run's one run marker (:meth:`SqlL3Backend.delete_prefixes`
    with its ``epoch``). A stamped one (``ROW_STAMPED``) marks a key's row gone in place (:meth:`SqlL3Backend.mark_gone`
    too): a real delete leaves nothing for a restore of a lost change log to find (append-only L3, decision 2). Only
    quiet-time cleanup deletes from it, below the restore window
    (:func:`~threetears.core.collections.stamped_cleanup.clear_stamped_gone`).

    :param schema: the table's registered schema, or None
    :ptype schema: TableSchema | None
    :param table: the table
    :ptype table: str
    :return: nothing
    :rtype: None
    :raises AppendOnlyWriteError: when the table is versioned or stamped
    """
    if getattr(schema, "versioned", False):
        raise AppendOnlyWriteError(
            f"{table} is versioned (row_versions): append-only, never deleted from. Delete its keys through the "
            f"collection's delete_rows / delete_arrow (each a gone marker at the delete's epoch), or a whole run "
            f"through delete_prefixes (one run marker)"
        )
    if _stamped_table(schema):
        raise AppendOnlyWriteError(
            f"{table} is stamped (ROW_STAMPED): a delete marks a key's row gone in place, so a restore hears it; never "
            f"a DELETE. Delete its keys through the collection's delete_rows / delete_arrow (the store's mark_gone)"
        )


def _gone_marker_rows(
    schema: TableSchema, keys: Sequence[Sequence[Any]], *, scope: Any, epoch: int
) -> tuple[list[Column], list[list[Any]]]:
    """the "gone" markers of ``keys`` as rows of :meth:`SqlL3Backend.mark_gone`'s statements: the marker's columns
    (``TableSchema.gone_marker_columns``) and each key's values bound as they are written; pure, for a thread.

    :param schema: the versioned table's schema
    :ptype schema: TableSchema
    :param keys: each key's values, in the schema's key order
    :ptype keys: Sequence[Sequence[Any]]
    :param scope: the scope column's value for every marker, when the key does not name it; None when it does
    :ptype scope: Any
    :param epoch: the delete's epoch
    :ptype epoch: int
    :return: the columns, and each marker's values in their order
    :rtype: tuple[list[Column], list[list[Any]]]
    :raises ValueError: when a key is not as wide as the table's key, or the key names no scope and none is given
    """
    columns = [schema.column(name) for name in schema.gone_marker_columns]
    width = len(schema.pk_columns)
    tail: list[Any] = []
    if len(columns) - width == 3:
        if scope is None:
            raise ValueError(
                f"{schema.name}: its key does not name its scope column {columns[width].name!r}, and a gone marker "
                f"carries it (a restore finds the marker by it): name the deletes' scope"
            )
        tail.append(schema_sql.normalize_write_value(columns[width], scope))
    tail += [epoch, True]
    rows: list[list[Any]] = []
    for key in keys:
        if len(key) != width:
            raise ValueError(f"{schema.name}: key {tuple(key)!r} has {len(key)} values where the key has {width}")
        rows.append([*(schema_sql.normalize_write_value(columns[i], key[i]) for i in range(width)), *tail])
    return columns, rows


def _gone_markers(
    schema: TableSchema, keys: Sequence[Sequence[Any]], *, scope: Any, epoch: int
) -> tuple[list[Column], list[list[Any]], StampedScopes | None]:
    """:func:`_gone_marker_rows`, and the scopes the markers touch (:func:`_bound_touched`); pure, for a thread.

    :param schema: the versioned table's schema
    :ptype schema: TableSchema
    :param keys: each key's values, in the schema's key order
    :ptype keys: Sequence[Sequence[Any]]
    :param scope: the scope column's value for every marker, when the key does not name it; None when it does
    :ptype scope: Any
    :param epoch: the delete's epoch
    :ptype epoch: int
    :return: the columns, each marker's values in their order, and the scopes touched
    :rtype: tuple[list[Column], list[list[Any]], StampedScopes | None]
    :raises ValueError: as :func:`_gone_marker_rows`
    """
    columns, rows = _gone_marker_rows(schema, keys, scope=scope, epoch=epoch)
    return columns, rows, _bound_touched(schema, [column.name for column in columns], rows, epoch, epoch)


def _prefixes_touched(
    schema: TableSchema, table: str, prefixes: Sequence[Mapping[str, Any]], epoch: int
) -> StampedScopes | None:
    """the scopes a versioned table's run markers touch: each prefix's scope value (every run marker's prefix names
    it), as bound. A count of prefixes, never of rows.

    :param schema: the versioned table's schema
    :ptype schema: TableSchema
    :param table: the table, for the refusal
    :ptype table: str
    :param prefixes: each prefix, the key's leading columns and their values
    :ptype prefixes: Sequence[Mapping[str, Any]]
    :param epoch: the delete's epoch
    :ptype epoch: int
    :return: the scopes and the stamp, or None for no prefix
    :rtype: StampedScopes | None
    :raises ValueError: when a prefix does not name the scope column
    """
    declared = _versions(schema)
    if declared is None or declared.scope is None or not prefixes:
        return None
    column = schema.column(declared.scope)
    unnamed = [dict(prefix) for prefix in prefixes if declared.scope not in prefix][:1]
    if unnamed:
        raise ValueError(
            f"{table}: a run marker is found by the table's scope {declared.scope!r}, and the prefix {unnamed[0]} "
            f"does not name it"
        )
    values = [schema_sql.normalize_write_value(column, prefix[declared.scope]) for prefix in prefixes]
    return _touched(declared, values, epoch, epoch)


def _reset_prefixes(table: str, prefixes: Sequence[Mapping[str, Any]], *, versioned: bool) -> bool:
    """whether a key-prefix delete is a versioned table's reset: its one empty prefix, the whole table
    (:func:`~threetears.core.ddl.run_markers.table_reset_marker_sql`).

    :param table: the table, for the refusal
    :ptype table: str
    :param prefixes: the delete's prefixes
    :ptype prefixes: Sequence[Mapping[str, Any]]
    :param versioned: whether the table is versioned
    :ptype versioned: bool
    :return: whether it is a reset
    :rtype: bool
    :raises ValueError: when an empty prefix is named beside others, or for a table that is not versioned
    """
    empty = sum(1 for prefix in prefixes if not prefix)
    if not empty:
        return False
    if not versioned:
        raise ValueError(
            f"{table}: an empty key prefix is a versioned table's reset (its reset marker); {table} is not versioned"
        )
    if len(prefixes) != 1:
        raise ValueError(
            f"{table}: a reset (the empty key prefix, the whole table) is named alone, never beside others"
        )
    return True


def _quote_ident(name: str) -> str:
    """Double-quote a SQL identifier, rejecting embedded quotes (no injection via column names).

    :param name: a table or column identifier.
    :ptype name: str
    :return: the double-quoted identifier.
    :rtype: str
    :raises ValueError: if ``name`` contains a double-quote.
    """
    if '"' in name:
        raise ValueError(f"illegal SQL identifier {name!r}")
    return f'"{name}"'


def _plain_identifier(name: str) -> str:
    """``name`` when it is a plain, optionally schema-qualified SQL identifier; refused otherwise.

    For a statement that interpolates a table name it cannot bind, as the generated SQL elsewhere
    does (unquoted, so it folds case as they do).

    :param name: a table name, ``table`` or ``schema.table``
    :ptype name: str
    :return: the name unchanged
    :rtype: str
    :raises ValueError: when any part is not a plain identifier
    """
    if not all(part.isidentifier() and part.isascii() for part in name.split(".")) or name.count(".") > 1:
        raise ValueError(f"illegal table name {name!r}")
    return name


#: the hosts a direct load may fetch plain ``http`` from: a bucket served on this machine (a local
#: MinIO, a test's server), never one across a network
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _check_load_url(url: str) -> None:
    """refuse a URL a direct load would not fetch.

    A direct load runs in a process that already holds the database's own credentials, so it gains
    no reach by fetching; still it fetches only what its callers legitimately hand it: a presigned
    ``https`` GET (S3), a presigned ``http`` GET of a bucket on this machine (a local MinIO, whose
    presign is ``http://localhost:9000/...``), or a ``file://`` URL, which is how a
    :class:`~threetears.object_store.FilesystemObjectStore` presigns. The broker, which fetches with
    the hub's network position for a pod, admits far less: an ``https`` URL of the caller's own
    recorded export only (``l3.load_files``, :meth:`NatsProxyL3Backend.load_files
    <threetears.core.backends.nats_proxy.NatsProxyL3Backend.load_files>`).

    :param url: the file's URL
    :ptype url: str
    :return: nothing
    :rtype: None
    :raises ValueError: for any other scheme, or plain ``http`` to a host not on this machine
    """
    parts = urlsplit(url)
    if parts.scheme in ("https", "file"):
        return
    if parts.scheme == "http":
        if (parts.hostname or "").lower() not in _LOOPBACK_HOSTS:
            raise ValueError(f"a load fetches plain http only from this machine, not from {parts.hostname!r}")
        return
    raise ValueError(f"a load fetches https, local http and file URLs, not {parts.scheme!r}")


async def _fetch_load_file(url: str) -> bytes:
    """the bytes of one file a load names, once :func:`_check_load_url` admitted its URL.

    :param url: the file's URL
    :ptype url: str
    :return: its bytes
    :rtype: bytes
    :raises ValueError: for a URL :func:`_check_load_url` refuses
    """
    _check_load_url(url)
    parsed = urlparse(url)
    if parsed.scheme == "file":
        path = url2pathname(parsed.path)

        def read() -> bytes:
            with open(path, "rb") as handle:
                return handle.read()

        return await asyncio.to_thread(read)
    if not _HTTPX:
        raise ImportError("fetching a load's file over https needs httpx: install 3tears[http]")
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0), follow_redirects=False) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.content


def _parquet_columns(data: bytes, columns: Sequence[str]) -> tuple[int, list[list[Any]]]:
    """one parquet file's row count and the values of ``columns``, each column's in file order.

    :param data: the file
    :ptype data: bytes
    :param columns: the columns to read
    :ptype columns: Sequence[str]
    :return: the file's rows, and each column's values
    :rtype: tuple[int, list[list[Any]]]
    :raises ValueError: when the file lacks one of ``columns``
    """
    if not _PARQUET:
        raise ImportError("reading a load's parquet file needs pyarrow: install 3tears[snapshot]")
    table = pq.read_table(io.BytesIO(data))
    missing = [column for column in columns if column not in table.column_names]
    if missing:
        raise ValueError(f"the file holds no column {missing[0]!r}; it holds {table.column_names}")
    return table.num_rows, [table.column(column).to_pylist() for column in columns]


def _request_measure(transport: Any) -> Callable[[str, list[Any]], int | None] | None:
    """the transport's measure of the message it sends for a statement, or None when it has none.

    ``NatsProxyL3Backend`` and its connections measure their own requests
    (``statement_request_bytes``); a direct asyncpg pool sends no message and has none. An answer
    that is not a count (a mock's auto-attribute) is no measure, and the statement is sized by its
    text and parameters alone.

    :param transport: the pool or connection the statements go to
    :ptype transport: Any
    :return: the measure, or None
    :rtype: Callable[[str, list[Any]], int | None] | None
    """
    stated = getattr(transport, "statement_request_bytes", None)
    if not callable(stated):
        return None

    def measure(query: str, params: list[Any]) -> int | None:
        size = stated(query, params)
        return size if isinstance(size, int) and not isinstance(size, bool) else None

    return measure


def _bulk_params(
    schema: TableSchema, table: str, rows: Sequence[Mapping[str, Any]], form: str, turns: LoopTurns | None = None
) -> tuple[list[Any], list[list[Any]], int | None, StampedScopes | None]:
    """the columns a bulk write names, every row's parameters for them, in the rows' order, and the lowest row epoch
    the rows carry, for a table that stamps (``stamping_write``).

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param table: the table, for the refusal
    :ptype table: str
    :param rows: the rows, each keyed by column; at least one
    :ptype rows: Sequence[Mapping[str, Any]]
    :param form: ``upsert`` or ``copy``, for the refusal
    :ptype form: str
    :param turns: the building thread's turns with the caller's loop, taken a row at a time; None to take none
    :ptype turns: LoopTurns | None
    :return: the columns, each row's parameters, the rows' lowest stamp (None for a table that stamps none), and what
        a versioned table's rows touch (:func:`_bound_touched`; None for any other)
    :rtype: tuple[list[Any], list[list[Any]], int | None, StampedScopes | None]
    :raises ValueError: when the rows disagree on which columns they supply
    :raises UnstampedWriteError: when the table declares a row epoch and a row carries none
    """
    columns = schema_sql.insert_columns_for_data(schema, dict(rows[0]))
    names = [c.name for c in columns]
    params: list[list[Any]] = []
    # checked here, a row at a time on the building thread, never in a pass of its own on the loop; the lowest stamp
    # read in the same pass
    stamped = _stamps(schema)
    lowest: int | None = None
    highest: int | None = None
    for row in rows:
        if turns is not None:
            turns.take()
        data = dict(row)
        if stamped:
            epoch = data.get(EPOCH_COLUMN)
            if epoch is None:
                raise _unstamped(table)
            lowest = int(epoch) if lowest is None else min(lowest, int(epoch))
            highest = int(epoch) if highest is None else max(highest, int(epoch))
        if [c.name for c in schema_sql.insert_columns_for_data(schema, data)] != names:
            raise ValueError(
                f"{table}: rows of one bulk {form} must supply the same columns; "
                f"a server-default column is supplied by some rows and not others"
            )
        params.append(schema_sql.build_insert_params(schema, data))
    return list(columns), params, lowest, _bound_touched(schema, names, params, lowest, highest)


def _upsert_batches(
    schema: TableSchema,
    table: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    max_rows: int,
    max_bytes: int,
    measure: Callable[[str, list[Any]], int | None] | None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> tuple[list[Any], list[list[list[Any]]], int | None, StampedScopes | None]:
    """:meth:`SqlBackend.upsert_many`'s columns, statement batches, lowest stamp and touched scopes (:func:`_bulk_params`): the CPU
    half of the write, run off the loop.

    Every row's parameters are built and each candidate statement is measured as the transport sends it,
    which for a page of a thousand rows is tens of milliseconds of Python: on the event loop it held every
    call the process answers for that long, a page after a page.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param table: the table
    :ptype table: str
    :param rows: the rows; at least one
    :ptype rows: Sequence[Mapping[str, Any]]
    :param max_rows: the most rows one statement writes
    :ptype max_rows: int
    :param max_bytes: the most bytes one statement's request comes to
    :ptype max_bytes: int
    :param measure: the transport's measure of a statement's request, or None
    :ptype measure: Callable[[str, list[Any]], int | None] | None
    :param loop: the caller's event loop, handed the thread's turns (:class:`LoopTurns`): every row's parameters
        built and measured a row at a time, 33,786 rows of 179 columns a second of Python that held the loop 15 ms at
        a time under the default switch interval (the WD2 bench, 2026-11-16); None off any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the columns, the batches of rows' parameters, the rows' lowest stamp, and what they touch
    :rtype: tuple[list[Any], list[list[list[Any]]], int | None, StampedScopes | None]
    :raises ValueError: when the rows disagree on which columns they supply
    """
    turns = LoopTurns(loop)
    columns, params, lowest, touched = _bulk_params(schema, table, rows, "upsert", turns)
    # measured as sent: each statement says whether its rows stamp, with their lowest stamp (stamping_write)
    with stamping_write(lowest):
        batches = list(
            schema_sql.bulk_insert_batches(
                schema, columns, params, max_rows=max_rows, max_bytes=max_bytes, request_bytes=measure, turns=turns
            )
        )
    return columns, batches, lowest, touched


def _load_groups(files: Sequence[LoadFile], rows_per_transaction: int) -> list[range]:
    """a load's files cut into transaction groups: each run of consecutive files whose declared rows total at most
    ``rows_per_transaction`` is one group, committed in one transaction; a file larger than that is a group alone,
    split into transactions of ``rows_per_transaction`` rows. The broker cuts a request the same way
    (``transaction_groups``): WHY whole files, so a stopped load's outcome still falls at a file's edge or inside
    one large file, as :class:`LoadOutcome` reads it, and a request of many small files commits once, not once a file.

    :param files: the load's files, in order
    :ptype files: Sequence[LoadFile]
    :param rows_per_transaction: the most rows one committed transaction writes; at least one
    :ptype rows_per_transaction: int
    :return: each group's file indexes, in order
    :rtype: list[range]
    """
    groups: list[range] = []
    start = 0
    rows = 0
    for index, file in enumerate(files):
        if index > start and rows + file.rows > rows_per_transaction:
            groups.append(range(start, index))
            start, rows = index, 0
        rows += file.rows
    if start < len(files):
        groups.append(range(start, len(files)))
    return groups


#: the most scopes one touch of a loaded file's scopes names (:meth:`SqlL3Backend._touch_loaded_scopes`), as a
#: transaction's own touch batches them (``CallerTransaction``)
_TOUCH_BATCH: Final = 500

#: the runs of one of a direct pool's load transactions before YugabyteDB's conflict is raised, and the wait before the
#: second, in seconds (doubled each time). A load touches its scopes' rows just before its COMMIT, and every other
#: writer of those scopes locks the same rows: each commit wakes every waiter to a conflict, YugabyteDB re-runs the
#: statement itself, and a waiter that loses 60 times running (``yb_max_query_layer_retries``) is refused with 40001.
#: 1 to 5 of 600 to 2,400 transactions of 4 to 16 sessions stamping the same four scopes met it (2026-12-24, YugabyteDB
#: 2026.1.0.0-b118). Run again whole after a wait, all of 5,600 transactions committed, by the second run; and all of
#: 2,800 by the fifth with the database held to 3 re-runs, where a first wait of 20 ms left 28 of 1,600 refused.
#: PostgreSQL never refuses the touch: one run. Each run keeps the load's stamp, minted before the first: runs that each
#: take most of a long ``timeout_ms`` and are then refused can commit it past the age a ``CallerTransaction`` refuses
#: (``MAX_TRANSACTION_AGE_MS``), as a load of many transactions already may
_LOAD_CONFLICT_ATTEMPTS: Final = 5
_LOAD_CONFLICT_FIRST_WAIT: Final = 0.1


#: a bulk statement binding more parameters than this has its text and parameters laid out on a thread
#: (:func:`_bulk_statement`), as the rail's connection builds and encodes its request (``_OFFLOAD_PARAMS``)
_STATEMENT_ON_THREAD_PARAMS: Final = 256


def _bulk_statement(
    schema: TableSchema,
    columns: list[Any],
    batch: Sequence[Sequence[Any]],
    texts: dict[int, str],
    loop: asyncio.AbstractEventLoop | None = None,
) -> tuple[str, tuple[Any, ...]]:
    """one batch's bulk INSERT (:func:`schema_sql.build_bulk_insert_sql`) and its parameters, flattened in row order.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param columns: the columns every row supplies
    :ptype columns: list[Any]
    :param batch: each row's parameters, in the order of ``columns``
    :ptype batch: Sequence[Sequence[Any]]
    :param texts: the statements' texts made so far, by their row count; this one's added when new
    :ptype texts: dict[int, str]
    :param loop: the caller's event loop, handed the thread's turns a row at a time; None on the loop itself
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the statement's text and its parameters
    :rtype: tuple[str, tuple[Any, ...]]
    """
    sql = texts.get(len(batch))
    if sql is None:
        sql = texts[len(batch)] = schema_sql.build_bulk_insert_sql(schema, rows=len(batch), columns=columns)
    rows = batch if loop is None else stepped(batch, LoopTurns(loop), every=1)
    return sql, tuple(value for row in rows for value in row)


def _copy_batches(
    schema: TableSchema,
    table: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    max_rows: int,
    max_bytes: int,
    conn: Any,
    loop: asyncio.AbstractEventLoop | None = None,
    by_key: bool = True,
    form: str = "copy",
) -> tuple[list[str], list[list[tuple[Any, ...]]], int | None, StampedScopes | None]:
    """:meth:`SqlBackend.copy_many`'s column names, copy batches, lowest stamp and touched scopes (:func:`_bulk_params`): the CPU
    half of the copy, run off the loop.

    As :func:`_upsert_batches`: every row's values built, ordered by key and each sized as the request
    sends it, which on the event loop held the process's every call a page at a time.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param table: the table
    :ptype table: str
    :param rows: the rows; at least one
    :ptype rows: Sequence[Mapping[str, Any]]
    :param max_rows: the most rows one copy carries
    :ptype max_rows: int
    :param max_bytes: the most bytes one copy's request comes to
    :ptype max_bytes: int
    :param conn: the connection the copies go to, whose ``copy_request_bytes`` measures a request
    :ptype conn: Any
    :param loop: the caller's event loop, handed the thread's turns as :func:`_upsert_batches` hands them; None off
        any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :param by_key: order the rows by key, the order a bulk load into YugabyteDB wants; False keeps the caller's
        order, an upsert's, whose rows the database locks in the order sent
    :ptype by_key: bool
    :param form: ``copy`` or ``upsert``, for the refusal
    :ptype form: str
    :return: the column names, the batches of records, the rows' lowest stamp, and what they touch
    :rtype: tuple[list[str], list[list[tuple[Any, ...]]], int | None, StampedScopes | None]
    :raises ValueError: when the rows disagree on which columns they supply, or a column is one a
        copy cannot write
    """
    turns = LoopTurns(loop)
    columns, params, lowest, touched = _bulk_params(schema, table, rows, form, turns)
    names = [c.name for c in columns]
    # a jsonb or a vector is copied as the text the hub casts, by a hub that announced it (write_arrow_json_vector)
    unwritable = [] if _json_vector_door(conn) else [c for c in columns if not schema_sql.copy_writes(c)]
    if unwritable:
        raise ValueError(
            f"{table}: a copy cannot write the {unwritable[0].column_type} column {unwritable[0].name!r}; "
            f"save the rows with an upsert"
        )
    if by_key:
        key_positions = [names.index(name) for name in schema.pk_columns]
        params.sort(key=lambda values: tuple(values[position] for position in key_positions))
    measure = getattr(conn, "copy_request_bytes", None)
    if not callable(measure):
        # a direct connection streams a copy, so nothing bounds its bytes: rows alone cut it, and no row is
        # encoded only to be measured (a third of a 50,000-row copy's preparation)
        return (
            names,
            [
                [tuple(values) for values in params[start : start + max_rows]]
                for start in range(0, len(params), max_rows)
            ],
            lowest,
            touched,
        )
    # measured as sent: each copy says whether its rows stamp, with their lowest stamp (stamping_write)
    with stamping_write(lowest):
        measured = measure(table, names, [])
    base = measured if isinstance(measured, int) and not isinstance(measured, bool) else 0
    batches = schema_sql.bulk_batches(
        params,
        max_rows=max_rows,
        max_bytes=max_bytes,
        # a copy binds no parameters, so only the row and byte bounds cut it
        max_params=max_rows * len(names),
        base_bytes=base,
        # each row after the first follows a ", " in the request's list of rows
        position_bytes=lambda position: 2 if position else 0,
        turns=turns,
    )
    return names, [[tuple(values) for values in batch] for batch in batches], lowest, touched


#: the slow-path site (:func:`threetears.observe.slow_path`) of a bulk upsert on the L3 rail sent as a multi-row
#: ``INSERT`` rather than through the hub's Arrow write door (:meth:`SqlL3Backend.upsert_many`)
SLOW_UPSERT_STATEMENT: Final = "sql.upsert_many_statement"

#: the slow-path site of a versioned table's "gone" markers on the L3 rail sent as a multi-row ``INSERT`` rather than
#: a copy that appends through the hub's Arrow write door (:meth:`SqlL3Backend.mark_gone`)
SLOW_GONE_STATEMENT: Final = "sql.mark_gone_statement"

#: the slow-path site of a bulk copy's rows on the L3 rail sent as an ``INSERT`` rather than through the hub's Arrow
#: write door: one row whose Arrow alone is past one request (:meth:`SqlL3Backend.copy_many`)
SLOW_COPY_STATEMENT: Final = "sql.copy_many_statement"


@dataclass(frozen=True, slots=True)
class _UpsertDoor:
    """how a bulk upsert's rows go through the hub's Arrow write door (:func:`_upsert_door`): the copy's keyword
    arguments, an upsert's conflict target and ``DO UPDATE`` list (empty: ``DO NOTHING``), an append, or none (a
    ``raise`` table's plain copy: a held key fails it as it failed the ``INSERT``).

    :ivar fields: the keyword arguments ``copy_records_to_table`` is called with
    """

    fields: Mapping[str, Any]


def _text_cast(columns: Iterable[Column]) -> dict[str, str]:
    """the jsonb and vector columns among ``columns``, each to its type tag: the columns an Arrow write sends as the
    text the hub casts (:data:`~threetears.core.backends.arrow_copy.WRITE_ARROW_JSON_VECTOR_FIELD`), the two a binary
    ``COPY`` cannot write (:func:`schema_sql.copy_writes`).

    :param columns: the columns sent
    :ptype columns: Iterable[Column]
    :return: their names, each to ``"jsonb"`` or ``"vector"``
    :rtype: dict[str, str]
    """
    return {column.name: column.column_type for column in columns if not schema_sql.copy_writes(column)}


def _json_vector_door(conn: Any) -> bool:
    """whether the hub holding ``conn``'s transaction announced that its Arrow writes carry jsonb and vector columns
    (``write_arrow_json_vector`` in its ``tx.begin`` reply, read at each begin; missing is false), and this process can
    send Arrow.

    :param conn: the caller's connection
    :ptype conn: Any
    :return: whether
    :rtype: bool
    """
    return getattr(conn, "write_arrow_json_vector", False) is True and arrow_copy_available()


def _door_declines(
    schema: TableSchema, emitted: Sequence[Column], update: Sequence[str] | None, json_vector: bool | None
) -> str | None:
    """why the hub's Arrow write door does not carry rows of ``emitted`` columns updating ``update``, or None when it
    does: the one rule :meth:`SqlL3Backend.arrow_write_plan` and :meth:`SqlL3Backend.upsert_many` decline by.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param emitted: the columns sent
    :ptype emitted: Sequence[Column]
    :param update: the columns an upsert's ``DO UPDATE`` sets; None for no conflict clause
    :ptype update: Sequence[str] | None
    :param json_vector: whether the hub holding the transaction carries jsonb and vector columns
        (:func:`_json_vector_door`); None before any hub is asked (a write about to open a transaction of its own),
        when only its ``tx.begin`` reply will say, so such a column is not declined here
    :ptype json_vector: bool | None
    :return: the reason, short, or None
    :rtype: str | None
    """
    if json_vector is not None and not json_vector and _text_cast(emitted):
        # a jsonb or a vector goes through the door as the text the hub casts, to a hub that announced it; an older
        # hub's copy refuses them (an insert binds them with a cast)
        return NO_JSON_VECTOR_DOOR
    if set(update or ()) & set(getattr(schema, "moveable", ())):
        # the door's upsert sets only the columns it is sent; a moveable column's move is recorded by the
        # statement's own SET terms (tenant_moves), which the bulk statement with VALUES writes and the door does not
        return "the update moves a row between tenants"
    return None


def _upsert_door(schema: TableSchema, row: Mapping[str, Any], conn: Any) -> _UpsertDoor | str:
    """how :meth:`SqlL3Backend.upsert_many` sends rows shaped like ``row`` through the hub's Arrow write door on
    ``conn``, or why it does not (and they go as today's multi-row ``INSERT``).

    The door is taken whenever the hub holding ``conn``'s transaction announced it (``write_arrow``), for the
    statement the ``INSERT`` stands for: its conflict clause (:func:`schema_sql.bulk_update_columns`: ``DO UPDATE``
    of the mutable columns sent, the hub rising a stamped table's epoch as the ``INSERT`` does; ``DO NOTHING``; or none
    for a ``raise`` table, a plain copy), and a versioned table's rows as an append; a jsonb or vector column named
    (``text_cast``) to go as the text the hub casts. Declined as
    :meth:`SqlL3Backend.arrow_write_plan` declines (:func:`_door_declines`), outside a transaction, without pyarrow, and
    by a hub without the door.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param row: the first row; every row supplies its columns (:func:`_bulk_params` refuses one that does not)
    :ptype row: Mapping[str, Any]
    :param conn: the caller's connection, or None for the store's pool
    :ptype conn: Any
    :return: the door's form, or the reason, short, for the slow-path count
    :rtype: _UpsertDoor | str
    :raises KeyError: when the row lacks a required column, as the ``INSERT`` refuses it
    """
    if conn is None:
        return "a write outside a transaction"
    if getattr(conn, "write_arrow", False) is not True:
        return "the hub announced no arrow write door"
    return _upsert_form(schema, row, json_vector=_json_vector_door(conn))


def _upsert_form(schema: TableSchema, row: Mapping[str, Any], *, json_vector: bool | None) -> _UpsertDoor | str:
    """:func:`_upsert_door`'s answer past the hub's door itself: the door's form, or why rows shaped like ``row`` do
    not go through it (no pyarrow, or :func:`_door_declines`). With ``json_vector`` None, before any hub is asked, it
    declines only what no hub carries (no pyarrow, a tenant move): a jsonb or vector column waits for the hub's word.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param row: the first row
    :ptype row: Mapping[str, Any]
    :param json_vector: whether the hub carries jsonb and vector columns (:func:`_json_vector_door`); None before
        any hub is asked
    :ptype json_vector: bool | None
    :return: the door's form, or the reason, short, for the slow-path count
    :rtype: _UpsertDoor | str
    :raises KeyError: when the row lacks a required column, as the ``INSERT`` refuses it
    """
    if not arrow_copy_available():
        return "pyarrow is not installed"
    emitted = schema_sql.insert_columns_for_data(schema, dict(row))
    appends = bool(getattr(schema, "versioned", False))
    update = None if appends else schema_sql.bulk_update_columns(schema, emitted)
    declined = _door_declines(schema, emitted, update, json_vector)
    if declined is not None:
        return declined
    # a jsonb or vector column goes as the text the hub casts (write_arrow_json_vector); named only then
    cast = _text_cast(emitted)
    texts: dict[str, Any] = {"text_cast": MappingProxyType(cast)} if cast else {}
    if appends:
        return _UpsertDoor(MappingProxyType({"append": True, **texts}))
    if update is None:
        return _UpsertDoor(MappingProxyType(texts))
    return _UpsertDoor(
        MappingProxyType({"conflict_columns": tuple(schema.pk_columns), "update_columns": tuple(update), **texts})
    )


def _gone_declines(columns: Sequence[Column], conn: Any) -> str | None:
    """why a versioned table's "gone" markers of ``columns`` do not go as a copy that appends through the Arrow write
    door of the hub holding ``conn``'s transaction (one that announced ``write_arrow``), or None when they do: no
    pyarrow, or a jsonb or vector key column to a hub that did not announce ``write_arrow_json_vector``
    (:data:`~threetears.core.backends.arrow_copy.NO_JSON_VECTOR_DOOR`).

    :param columns: the markers' columns
    :ptype columns: Sequence[Column]
    :param conn: the caller's connection, whose hub announced what its door carries
    :ptype conn: Any
    :return: the reason, short, for the slow-path count, or None
    :rtype: str | None
    """
    if not arrow_copy_available():
        return "pyarrow is not installed"
    if _text_cast(columns) and not _json_vector_door(conn):
        return NO_JSON_VECTOR_DOOR
    return None


def _on_the_rail(transport: Any) -> bool:
    """whether ``transport`` sends its statements over the L3 rail (it measures its own requests), where a multi-row
    ``INSERT`` is a slow path; a direct pool's has no hub to spare.

    :param transport: the pool or connection
    :ptype transport: Any
    :return: whether it does
    :rtype: bool
    """
    return callable(getattr(transport, "statement_request_bytes", None))


def _insert_batches_of(
    schema: TableSchema,
    columns: list[Column],
    records: Sequence[Sequence[Any]],
    *,
    max_rows: int,
    max_bytes: int,
    measure: Callable[[str, list[Any]], int | None] | None,
    lowest: int | None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> list[list[list[Any]]]:
    """the multi-row ``INSERT`` batches of one copy batch the hub's door did not take (:func:`_upsert_batches`'s
    statements of the rows already built); pure, for a thread.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param columns: the columns every row supplies
    :ptype columns: list[Column]
    :param records: each row's values, in the order of ``columns``
    :ptype records: Sequence[Sequence[Any]]
    :param max_rows: the most rows one statement writes
    :ptype max_rows: int
    :param max_bytes: the most bytes one statement's request comes to
    :ptype max_bytes: int
    :param measure: the transport's measure of a statement's request, or None
    :ptype measure: Callable[[str, list[Any]], int | None] | None
    :param lowest: the rows' lowest stamp, each statement measured inside it as it is sent
    :ptype lowest: int | None
    :param loop: the caller's event loop, handed the thread's turns; None off any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the batches of rows' parameters
    :rtype: list[list[list[Any]]]
    """
    turns = LoopTurns(loop)
    params = [list(record) for record in stepped(records, turns, every=1)]
    with stamping_write(lowest):
        return list(
            schema_sql.bulk_insert_batches(
                schema, columns, params, max_rows=max_rows, max_bytes=max_bytes, request_bytes=measure, turns=turns
            )
        )


def _key_led_deletes(
    schema: TableSchema, named: list[tuple[Any, ...]], *, max_rows: int, turns: LoopTurns | None = None
) -> list[tuple[str, list[Any]]]:
    """:meth:`SqlBackend.delete_many`'s statements for ``named`` keys, each with its arguments.

    Two key-led forms, whichever needs fewer statements (the second on a tie): whole keys, ``max_rows`` a
    statement, one array a key column; or the keys grouped by all but one key column, ``max_rows`` values of
    the varying one a statement.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param named: the keys, as a statement binds them
    :ptype named: list[tuple[Any, ...]]
    :param max_rows: the most keys one statement names
    :ptype max_rows: int
    :param turns: the building thread's turns with the caller's loop, taken a key at a time; None to take none
    :ptype turns: LoopTurns | None
    :return: each statement and its arguments
    :rtype: list[tuple[str, list[Any]]]
    """
    if not named:
        return []
    varying, groups = _key_led_groups(schema, named, turns)
    # the groups counted, and let go of once their statements are made, in turns: keys that share no value are a
    # group each, and 33,786 of them counted then dropped on the thread with no turn between held the interpreter
    # lock, and so the loop, 1.3 ms on a 10-core Apple host (2026-12-19)
    grouped = sum(-(-len(values) // max_rows) for _, values in (groups if turns is None else stepped(groups, turns)))
    whole = -(-len(named) // max_rows)
    statements: list[tuple[str, list[Any]]] = []
    if len(schema.pk_columns) > 1 and whole < grouped and _every_key_column_has_an_array(schema):
        sql = schema_sql.build_whole_key_delete_sql(schema)
        for start in range(0, len(named), max_rows):
            statements.append((sql, [list(column) for column in zip(*named[start : start + max_rows], strict=True)]))
            if turns is not None:
                turns.take()
    else:
        sql = schema_sql.build_key_led_delete_sql(schema, varying=schema.pk_columns[varying])
        statements = [
            (sql, [values[start : start + max_rows], *fixed])
            for fixed, values in (groups if turns is None else stepped(groups, turns))
            for start in range(0, len(values), max_rows)
        ]
    if turns is not None:
        emptied_in_turns([groups], turns)
    return statements


def _callers_by_bound(
    named: Sequence[tuple[Any, ...]], keys: Sequence[Sequence[Any]], loop: asyncio.AbstractEventLoop | None = None
) -> dict[tuple[Any, ...], tuple[Any, ...]]:
    """each key as the caller named it, under the key as the delete bound it (:meth:`SqlL3Backend._keys_to_delete`);
    pure, for a thread.

    :param named: each key as bound, in ``keys``' order
    :ptype named: Sequence[tuple[Any, ...]]
    :param keys: each key as the caller named it
    :ptype keys: Sequence[Sequence[Any]]
    :param loop: the caller's event loop, handed the thread's turns (:class:`LoopTurns`); None on the loop itself
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the caller's keys by their bound keys
    :rtype: dict[tuple[Any, ...], tuple[Any, ...]]
    """
    pairs = zip(named, keys, strict=True)
    return {bound: tuple(key) for bound, key in (pairs if loop is None else stepped(pairs, LoopTurns(loop)))}


def _returned_rows(
    schema: TableSchema,
    rows: Sequence[Mapping[str, Any]],
    callers: Mapping[tuple[Any, ...], tuple[Any, ...]],
    found: dict[tuple[Any, ...], dict[str, Any]],
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """read the rows a ``DELETE ... RETURNING`` returned into ``found``, each under its key as the caller named it and
    read as :meth:`SqlL3Backend.fetch_many` reads it; a row whose key the caller did not name left out. Pure but for
    ``found``, for a thread.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param rows: the returned rows, in the order returned
    :ptype rows: Sequence[Mapping[str, Any]]
    :param callers: each key as the caller named it, under the key as bound (:func:`_callers_by_bound`)
    :ptype callers: Mapping[tuple[Any, ...], tuple[Any, ...]]
    :param found: the rows read so far, by the caller's key; added to in order
    :ptype found: dict[tuple[Any, ...], dict[str, Any]]
    :param loop: the caller's event loop, handed the thread's turns (:class:`LoopTurns`); None on the loop itself
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: nothing
    :rtype: None
    """
    key_columns = [schema.column(name) for name in schema.pk_columns]
    # a turn looked at every STEP_ITEMS values, not rows: a row of 49 columns read in 10 us here, 128 of them past
    # the half millisecond a turn allows
    every = max(1, STEP_ITEMS // max(1, len(schema.columns)))
    for row in rows if loop is None else stepped(rows, LoopTurns(loop), every):
        read = dict(row)
        bound = tuple(schema_sql.normalize_write_value(column, read[column.name]) for column in key_columns)
        if bound in callers:
            found[callers[bound]] = schema_sql.coerce_row(schema, read)


def _returned_rows_emptied(
    schema: TableSchema,
    rows: Sequence[Mapping[str, Any]],
    callers: Mapping[tuple[Any, ...], tuple[Any, ...]],
    found: dict[tuple[Any, ...], dict[str, Any]],
    loop: asyncio.AbstractEventLoop,
) -> None:
    """:func:`_returned_rows` on a thread, then ``rows`` emptied there too when a list (:func:`emptied`): a statement's
    1,000 returned rows of 49 columns, dropped on the loop as the next statement's replaced them, held it 0.4-0.6 ms a
    statement (a 10-core Apple host, 2026-12-19). Their values read into ``found`` are copies, so nothing it holds
    goes. Blocking: run it on a thread.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param rows: the returned rows, in the order returned; this delete's own, emptied when a list
    :ptype rows: Sequence[Mapping[str, Any]]
    :param callers: each key as the caller named it, under the key as bound (:func:`_callers_by_bound`)
    :ptype callers: Mapping[tuple[Any, ...], tuple[Any, ...]]
    :param found: the rows read so far, by the caller's key; added to in order
    :ptype found: dict[tuple[Any, ...], dict[str, Any]]
    :param loop: the caller's event loop, handed the thread's turns (:class:`LoopTurns`)
    :ptype loop: asyncio.AbstractEventLoop
    :return: nothing
    :rtype: None
    """
    _returned_rows(schema, rows, callers, found, loop)
    if isinstance(rows, list):
        emptied([rows], loop)


def _delete_plan_parts(
    named: list[tuple[Any, ...]],
    callers: dict[tuple[Any, ...], tuple[Any, ...]],
    statements: list[tuple[str, list[Any]]],
) -> list[list[Any] | dict[Any, Any]]:
    """what a returning delete alone holds once its statements ran, for :func:`emptied`: its callers' keys by bound
    key, its bound keys, each statement's key arrays, their argument lists and the statements; the caller's own keys,
    and the rows read, are not among them.

    :param named: the bound keys (:meth:`SqlL3Backend._planned_delete`)
    :ptype named: list[tuple[Any, ...]]
    :param callers: the callers' keys by bound key (:func:`_callers_by_bound`)
    :ptype callers: dict[tuple[Any, ...], tuple[Any, ...]]
    :param statements: the statements with their arguments
    :ptype statements: list[tuple[str, list[Any]]]
    :return: the lists and dicts, the innermost first
    :rtype: list[list[Any] | dict[Any, Any]]
    """
    arrays: list[list[Any] | dict[Any, Any]] = [arg for _, args in statements for arg in args if isinstance(arg, list)]
    return [callers, named, *arrays, *(args for _, args in statements), statements]


def _key_led_groups(
    schema: TableSchema, keys: list[tuple[Any, ...]], turns: LoopTurns | None = None
) -> tuple[int, list[tuple[tuple[Any, ...], list[Any]]]]:
    """group whole keys for key-led deletes: one key column varies in an array, the rest are fixed.

    The varying column is the one leaving the fewest groups, the leading column on a tie, among the
    key columns with an array form. Each group is the fixed columns' values, in key order, and the
    varying column's values, in the order the keys came. Keys are told apart by their values' JSON
    form, so a fixed jsonb key column (a dict, which cannot key a dict) groups like any other.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param keys: whole keys, write-coerced, in the schema's key order
    :ptype keys: list[tuple[Any, ...]]
    :param turns: the building thread's turns with the caller's loop, taken a key at a time: a JSON text a key a
        key column, 33,786 keys of seven columns, held the loop a quarter of a second (2026-11-16); None to take none
    :ptype turns: LoopTurns | None
    :return: the varying column's index in the key, and the groups
    :rtype: tuple[int, list[tuple[tuple[Any, ...], list[Any]]]]
    :raises ValueError: when no key column has an array form
    """
    best: tuple[int, list[tuple[tuple[Any, ...], list[Any]]]] | None = None
    for index, name in enumerate(schema.pk_columns):
        if schema_sql.key_array_type(schema, name) is None:
            continue
        groups: dict[str, tuple[tuple[Any, ...], list[Any]]] = {}
        for key in keys if turns is None else stepped(keys, turns):
            fixed = key[:index] + key[index + 1 :]
            token = json.dumps(list(fixed), default=schema_sql.json_default, sort_keys=True)
            groups.setdefault(token, (fixed, []))[1].append(key[index])
        if best is None or len(groups) < len(best[1]):
            if best is not None and turns is not None:
                emptied_in_turns([best[1]], turns)
            best = (index, list(groups.values()))
        if turns is not None:
            # the column's grouping let go of a slice at a time: its texts (and, for a column not kept, its groups)
            # are this pass's alone, and dropped whole at the next column 33,786 keys' held the loop 6 ms on a busy
            # host (2026-12-02)
            emptied_in_turns([groups], turns)
    if best is None:
        raise ValueError(f"{schema.name}: no key column of {schema.pk_columns} has an array form to delete by")
    return best


def _every_key_column_has_an_array(schema: TableSchema) -> bool:
    """whether every key column can be named as an array, so whole keys can go one array a column.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :return: True when each has an array form
    :rtype: bool
    """
    return all(schema_sql.key_array_type(schema, name) is not None for name in schema.pk_columns)


@dataclass
class _LedRead:
    """one key-led read: its statement, the transport's cap, and a tally of what it took.

    :param schema: the table's schema
    :ptype schema: TableSchema
    :param sql: the batch statement (:func:`~threetears.core.backends.schema_sql.build_led_by_select_sql`)
    :ptype sql: str
    :param columns: the columns read, the key's among them
    :ptype columns: tuple[str, ...]
    :param row_cap: the most rows the transport answers a statement, or None when it never cuts
    :ptype row_cap: int | None
    :param reader: what the statements run on: the caller's connection, or the backend
    :ptype reader: Any
    """

    schema: TableSchema
    sql: str
    columns: tuple[str, ...]
    row_cap: int | None
    reader: Any
    statements: int = 0
    splits: int = 0
    paged_values: int = 0

    async def batch(self, values: list[Any]) -> list[dict[str, Any]]:
        """the rows a batch of leading-key values holds: in halves while an answer reaches the cap, then by pages.

        :param values: the batch's leading-key values, write-coerced
        :ptype values: list[Any]
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        self.statements += 1
        try:
            rows = [dict(row) for row in await self.reader.fetch(self.sql, values)]
        except L3AnswerCutError:
            # the rail said it cut the answer: read as an answer that reached the cap is, in halves then by pages
            rows = None
        if rows is not None and (self.row_cap is None or len(rows) < self.row_cap):
            return rows
        if self.row_cap is None:
            raise L3AnswerCutError(f"{self.schema.name}: a transport that states no cap cut a key-led answer", rows=0)
        if len(values) > 1:
            self.splits += 1
            half = len(values) // 2
            return await self.batch(values[:half]) + await self.batch(values[half:])
        return await self._paged(values[0], self.row_cap)

    async def _paged(self, value: Any, row_cap: int) -> list[dict[str, Any]]:
        """every row one leading-key value holds, paged by the rest of its key under the cap.

        :param value: the leading-key value, write-coerced
        :ptype value: Any
        :param row_cap: the transport's cap
        :ptype row_cap: int
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        lead, *rest = self.schema.pk_columns
        self.paged_values += 1
        select_from = f"SELECT {schema_sql.build_select_column_list(self.schema, self.columns)} FROM {self.schema.name}"
        read = await read_keyset_pages(
            self.reader,
            select_from,
            rest,
            where={lead: value},
            page_size=row_cap - 1,
            quote=as_written,
            mark=lambda column, index: schema_sql.render_param(self.schema.column(column), index),
            # a versioned table's newest live versions, a stamped one's live rows alone (the pager's table=)
            table=self.schema.name,
        )
        self.statements += read.statements
        return read.rows


def _in_parts(what: str, statements: int, conn: Any) -> AbstractContextManager[None]:
    """the context of a bulk write of ``statements`` statements: :func:`committing_in_parts` when each commits by itself
    (more than one, on no caller's connection and no request's), else none: one statement, or a transaction, landed
    nothing when it was refused, and says so with the database's own error.

    :param what: the write, for the message
    :ptype what: str
    :param statements: the statements it sends
    :ptype statements: int
    :param conn: the caller's connection; None for the pool
    :ptype conn: Any
    :return: the context
    :rtype: AbstractContextManager[None]
    """
    alone = conn is None and _request_l3_conn.get() is None
    return committing_in_parts_if_several(what, statements) if alone else nullcontext()


class SqlL3Backend:
    """An :class:`L3Backend` + :class:`DurableStore` over an asyncpg-shaped pool.

    :param pool: the underlying durable handle — an asyncpg ``Pool`` (or anything with
        the same ``fetch`` / ``fetchrow`` / ``execute`` / ``acquire`` surface, e.g. the
        ``NatsProxyL3Backend``). Lifecycle (open/close) is owned by the caller.
    :ptype pool: Any
    """

    def __init__(self, pool: Any) -> None:
        self._pool = pool
        # table name -> TableSchema. when a schema is registered for a table the
        # structured DurableStore ops generate schema-aware SQL + run the per-column
        # read/write codec; otherwise the generic SELECT */INSERT path is used.
        self._schemas: Mapping[str, TableSchema] = MappingProxyType({})
        # capability sniff (mirrors the ``hasattr(self._pool, "transaction")`` check in
        # ``transaction`` below): a namespace-aware transport such as
        # ``NatsProxyL3Backend`` carries ``accepts_scoped_reads = True`` and routes
        # ``namespace`` + ``customer_scope`` to the broker, so the raw-SQL transport
        # methods forward those kwargs instead of dropping them. NOT an isinstance gate
        # -- NatsProxyL3Backend omits ``fetchval`` so it fails the L3Backend protocol
        # check, which would silently leave forwarding off. a bare asyncpg pool lacks
        # the marker, so its behaviour is unchanged (kwargs dropped).
        #
        # identity (``is True``), not truthiness: the marker is the literal ``True`` on the
        # transport class. ``bool(getattr(...))`` would be fooled by a ``MagicMock`` pool,
        # whose auto-created attribute is a truthy mock object, flipping forwarding on and
        # pushing ``namespace=`` into a mock signature that rejects it.
        self._scope_aware: bool = getattr(pool, "accepts_scoped_reads", False) is True

    def __getattr__(self, name: str) -> Any:
        """Delegate any unlisted attribute to the wrapped pool (the raw-SQL escape hatch).

        ``L3Backend`` formalizes the common transport surface (``fetch`` / ``fetchrow`` /
        ``execute`` / ``execute_batch`` / ``acquire`` / ``transaction``), but the
        ``l3_pool`` ivar is also the documented ad-hoc-SQL escape hatch — product code
        reaches for the full asyncpg pool surface through it (e.g. ``fetchval``,
        ``copy_records_to_table``). Forwarding the long tail keeps the wrapper a
        transparent superset of the pool it wraps, so wrapping never removes a method a
        caller already relied on. Invoked only for attributes not found normally
        (``_pool`` / ``_schemas`` and every defined method resolve before this).

        :param name: the missing attribute name.
        :ptype name: str
        :return: the corresponding attribute on the wrapped pool.
        :rtype: Any
        :raises AttributeError: if the wrapped pool has no such attribute.
        """
        return getattr(self._pool, name)

    async def answers_from_yugabyte(self) -> bool:
        """whether the reader behind this backend answers from YugabyteDB, asked of that reader
        (:func:`~threetears.core.backends.dialect.known_on_yugabyte`): this wrapper sends no ``SELECT version()``.

        WHY: a collection's ``l3_pool`` is this wrapper around a bare pool or the rail's proxy. Asked as a pool, it sent
        ``version()`` through the rail, which the hub's broker refuses (a pod's keyed read with an index hint failed),
        and over a bare pool it was a second question beside the pool's own (test_known_dialect).

        :return: whether the database behind it is YugabyteDB
        :rtype: bool
        """
        return await known_on_yugabyte(self._pool)

    def register_schema(self, table: str, schema: TableSchema) -> None:
        """Register a :class:`TableSchema` so the structured ops emit schema-aware SQL for ``table``.

        Idempotent — re-registering the same table overwrites the prior schema (a
        Collection registers its schema on construction; reconstruction is harmless).

        :param table: target table name (matches ``schema.name``).
        :ptype table: str
        :param schema: the table schema driving SQL generation + value coercion.
        :ptype schema: TableSchema
        :return: nothing
        :rtype: None
        """
        self._schemas = MappingProxyType({**self._schemas, table: schema})

    # ── L3Backend: raw-SQL transport (delegate to the pool) ─────────────────────────
    # ``namespace`` + extra ``**kwargs`` (e.g. NatsProxy's ``customer_scope``) are
    # forwarded to the pool ONLY when it declared ``accepts_scoped_reads`` (see
    # __init__): a namespace-aware transport routes them to the broker; a bare asyncpg
    # pool would TypeError on them, so they are dropped for it (the historical path).
    # generic by design -- the wrapper forwards opaque kwargs and stays ignorant of
    # NATS-specific concepts like ``customer_scope``.
    def _target(self) -> tuple[Any, bool]:
        """The handle to run a statement on, plus whether it forwards scoped-read kwargs.

        A request-scoped bound connection (a raw conn whose ``search_path`` + session GUCs the
        binder already set) takes precedence over the pool and is NOT scope-aware (``namespace``
        + ``customer_scope`` kwargs dropped -- routing is already pinned on the connection).
        UNBOUND, the pool is used with its declared scope-awareness -- the historical path,
        byte-for-byte unchanged.
        """
        bound = _request_l3_conn.get()
        if bound is not None:
            return bound, False
        return self._pool, self._scope_aware

    @property
    def binds_native_arrays(self) -> bool:
        """whether its pool binds typed arrays natively (asyncpg's own); the L3 rail's carries JSON and does not.

        :return: whether it does
        :rtype: bool
        """
        return binds_native_arrays(self._pool)

    async def fetch(
        self, query: str, *params: Any, namespace: str | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        """Run a SELECT and return all rows as dicts (bound request conn, else the pool); inside a
        :func:`~threetears.core.backends.read_bounds.bounded_read` block on a direct connection, in a transaction
        setting the read's bounds first (on the rail the proxy names them on the request)."""
        target, scope_aware = self._target()
        bounds = read_bounds()
        with _unmask_asyncpg_release_race():
            if bounds and answers_directly(target):
                rows = await bounded_call(target, bounds, lambda conn: conn.fetch(query, *params))
            elif scope_aware:
                rows = await target.fetch(query, *params, namespace=namespace, **kwargs)
            else:
                rows = await target.fetch(query, *params)
        return [dict(r) for r in rows]

    async def fetchrow(
        self, query: str, *params: Any, namespace: str | None = None, **kwargs: Any
    ) -> dict[str, Any] | None:
        """Run a SELECT and return the first row dict, or ``None`` (bound request conn, else pool); under a read's
        bounds as :meth:`fetch` runs one."""
        target, scope_aware = self._target()
        bounds = read_bounds()
        with _unmask_asyncpg_release_race():
            if bounds and answers_directly(target):
                row = await bounded_call(target, bounds, lambda conn: conn.fetchrow(query, *params))
            elif scope_aware:
                row = await target.fetchrow(query, *params, namespace=namespace, **kwargs)
            else:
                row = await target.fetchrow(query, *params)
        return dict(row) if row is not None else None

    async def fetchval(self, query: str, *params: Any, namespace: str | None = None, **kwargs: Any) -> Any:
        """Run a SELECT and return the first column of the first row (bound request conn, else pool); under a read's
        bounds as :meth:`fetch` runs one."""
        target, scope_aware = self._target()
        bounds = read_bounds()
        with _unmask_asyncpg_release_race():
            if bounds and answers_directly(target):
                value = await bounded_call(target, bounds, lambda conn: conn.fetchval(query, *params))
            elif scope_aware:
                value = await target.fetchval(query, *params, namespace=namespace, **kwargs)
            else:
                value = await target.fetchval(query, *params)
        return value

    async def execute(self, query: str, *params: Any, namespace: str | None = None, **kwargs: Any) -> str:
        """Run an INSERT/UPDATE/DELETE; return the command-tag (bound request conn, else pool)."""
        target, scope_aware = self._target()
        with _unmask_asyncpg_release_race():
            if scope_aware:
                result = await target.execute(query, *params, namespace=namespace, **kwargs)
            else:
                result = await target.execute(query, *params)
        return result if isinstance(result, str) else ""

    async def execute_batch(
        self, queries: list[dict[str, Any]], *, namespace: str | None = None, transaction: bool = True
    ) -> list[Any]:
        """Run ``{query, params}`` dicts atomically in one transaction when ``transaction``; else each commits as it
        runs, and a batch of more than one statement never raises an error that asks for it to be run again
        (:func:`committing_in_parts`). A batch of one keeps the database's own error: nothing of it landed.

        Under a request's bound connection the batch joins that request's transaction whichever ``transaction`` says:
        nothing of it commits by itself, so a refusal is raised as the database's own error.
        """
        bound = _request_l3_conn.get()
        if bound is not None:
            # already inside the request transaction; run every statement on the bound conn so
            # the batch shares the request's transaction + session GUC (no nested transaction).
            on_conn: list[Any] = []
            for q in queries:
                on_conn.append(await bound.execute(q["query"], *q.get("params", [])))
            return on_conn
        out: list[Any] = []
        with _unmask_asyncpg_release_race():
            if not transaction:
                with committing_in_parts_if_several("a batch run statement by statement", len(queries)):
                    for q in queries:
                        out.append(await self._pool.execute(q["query"], *q.get("params", [])))
            else:
                async with self._pool.acquire() as conn, conn.transaction():
                    for q in queries:
                        out.append(await conn.execute(q["query"], *q.get("params", [])))
        return out

    def acquire(self) -> Any:
        """Return an ``acquire()`` async-CM: the bound request conn when set, else a pooled one."""
        bound = _request_l3_conn.get()
        if bound is not None:
            return _BoundConnCM(bound)
        return self._pool.acquire()

    def transaction(self, namespace: str | None = None) -> Any:
        """Return a transaction async-CM: the bound request conn when set (reuse the request

        transaction, no nesting), else a fresh pool-level transaction.
        """
        bound = _request_l3_conn.get()
        if bound is not None:
            return _BoundConnCM(bound)
        if hasattr(self._pool, "transaction"):
            return self._pool.transaction(namespace=namespace)
        return _PoolTransactionCM(self._pool)

    # ── DurableStore: structured ops (generate SQL) ─────────────────────────────────
    async def fetch_one(self, table: str, pk: KeyValues, *, conn: Any = None) -> dict[str, Any] | None:
        """Fetch the row whose primary key equals ``pk`` via a generated SELECT, or ``None``.

        When a schema is registered for ``table`` the SELECT projects the schema's
        declared columns (``VECTOR``/``TSVECTOR`` cast ``::text``), the pk values are
        write-coerced, and the row is read-coerced — byte-identical to the collection's
        old ``fetch_from_store``. Otherwise a generic ``SELECT *`` is issued.
        """
        schema = self._schemas.get(table)
        if schema is None:
            _quote_ident(table)  # a name holding a quote is refused, as it always was
            return await read_row(self if conn is None else conn, table, by=dict(pk))
        coerced: list[Any] = [
            schema_sql.normalize_write_value(schema.column(name), pk[name]) for name in schema.pk_columns
        ]
        row = await self._fetchrow(schema_sql.build_fetch_sql(schema), *coerced, conn=conn)
        if row is None:
            return None
        return schema_sql.coerce_row(schema, dict(row))

    async def upsert(
        self,
        table: str,
        row: Mapping[str, Any],
        *,
        pk: Annotated[Sequence[str], DeclaredKey] | None = None,
        on_conflict: str = "update",
        cas: datetime | None = None,
        conn: Any = None,
    ) -> int:
        """Insert-or-update ``row`` via a generated INSERT…ON CONFLICT; return rows affected.

        When a schema is registered for ``table`` the INSERT / CAS-UPDATE SQL + params are
        generated from the schema (``on_conflict`` modes, server-default dropping, CAS
        fencing, ``::jsonb`` / ``::vector`` casts) — byte-identical to the collection's old
        ``save_to_store``; ``pk`` / ``on_conflict`` arguments are taken from the schema.
        Otherwise the generic INSERT path runs, honoring the ``pk`` / ``on_conflict`` / ``cas``
        arguments directly.

        :param conn: optional caller-supplied connection (a transaction handle) the write
            binds to instead of the pool, so it commits atomically with the caller's
            other operations. ``None`` uses the wrapped pool.
        :ptype conn: Any
        """
        schema = self._schemas.get(table)
        if schema is not None:
            _refuse_unstamped_rows(schema, table, (row,))
            # a stamped table's upsert or fenced update says so on its request, with its one stamp; a versioned table's
            # row hands its scope to the transaction that commits it
            with stamped_send(conn, _stamp_of(schema, row.get(EPOCH_COLUMN)), _row_touched(schema, row), table=table):
                return await self._upsert_schema(schema, dict(row), cas=cas, conn=conn)

        if pk is None:
            raise ValueError("upsert without a registered schema requires the pk argument")
        if on_conflict not in _ON_CONFLICT_VALUES:
            raise ValueError(f"on_conflict must be one of {sorted(_ON_CONFLICT_VALUES)!r}, got {on_conflict!r}")
        cols = list(row.keys())
        placeholders = ", ".join(f"${i}" for i in range(1, len(cols) + 1))
        col_sql = ", ".join(_quote_ident(c) for c in cols)
        pk_sql = ", ".join(_quote_ident(c) for c in pk)
        insert = f"INSERT INTO {_quote_ident(table)} ({col_sql}) VALUES ({placeholders})"
        params: list[Any] = [row[c] for c in cols]

        if on_conflict == "raise":
            return parse_rowcount(await self._execute(insert, *params, conn=conn))
        if on_conflict == "ignore":
            return parse_rowcount(
                await self._execute(f"{insert} ON CONFLICT ({pk_sql}) DO NOTHING", *params, conn=conn)
            )

        # "update": upsert the mutable (non-pk) columns.
        mutable = [c for c in cols if c not in set(pk)]
        if cas is not None and "date_updated" in row:
            # a fence value means the caller read the row as EXISTING, so this is an
            # update and never an insert. an upsert fenced in its DO UPDATE branch would
            # re-create a row deleted since that read, because a missing row reaches the
            # INSERT and the fence never runs.
            return await self._update_fenced(table, row, pk=pk, mutable=mutable, cas=cas, conn=conn)
        set_sql = (
            ", ".join(f"{_quote_ident(c)} = EXCLUDED.{_quote_ident(c)}" for c in mutable) or pk_sql + " = " + pk_sql
        )
        sql = f"{insert} ON CONFLICT ({pk_sql}) DO UPDATE SET {set_sql}"
        return parse_rowcount(await self._execute(sql, *params, conn=conn))

    async def upsert_many(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        max_rows: int,
        max_bytes: int,
        conn: Any = None,
    ) -> int:
        """Insert-or-update many rows of a schema-registered table in multi-row statements.

        The column list is derived once, from the rows (:func:`schema_sql.insert_columns_for_data`,
        which leaves out a server-default column a row omits), and both each statement's SQL and
        every row's parameters are built from it, so the two cannot disagree. Rows that disagree on
        which server-default columns they supply are refused: one statement names one column list.
        Batches split by :func:`schema_sql.bulk_insert_batches`, each statement's whole request
        (its text, its parameters and what the transport sends around them, measured by the
        transport that sends it) within ``max_bytes``. On ``conn`` a failing statement fails the
        caller's transaction, so every batch rolls back with it.

        **On the L3 rail, through the hub's Arrow write door.** When the hub holding ``conn``'s transaction announced
        its door (``write_arrow``), each batch goes as one Arrow ``l3.tx.copy`` that names the statement the ``INSERT``
        stands for (:func:`_upsert_door`): ``DO UPDATE`` of the mutable columns sent (a stamped table's epoch risen by
        the hub as the ``INSERT`` rises it), ``DO NOTHING``, a plain copy for a ``raise`` table, an append for a
        versioned one. Why: the ``INSERT`` of a thousand rows binds up to 32,000 parameters, and the hub's database
        driver prepares and encodes each value on its event loop, about 20 ms held a statement; through the door a
        worker process encodes the rows, and the staged write (2-3 statements at the hub against one) is even with the
        ``INSERT`` or faster from 64 rows up. The rows keep the caller's order (the database locks them in the order
        sent), are batched by the copy's measure, and become Arrow once, on the copy build thread, never on the loop.
        A jsonb or vector column goes through the door too, as the text the hub casts, to a hub that announced
        ``write_arrow_json_vector``. Declined, and sent as the ``INSERT`` counted as a slow path
        (:data:`SLOW_UPSERT_STATEMENT`), where :meth:`arrow_write_plan` declines: a jsonb or vector column to a hub
        without that announcement (:data:`~threetears.core.backends.arrow_copy.NO_JSON_VECTOR_DOOR`), an update moving
        a row between tenants, a hub without the door, no pyarrow, and one row whose Arrow alone is past one request
        (a batch past it is halved until its pieces fit, :meth:`_copy_halving`). A direct pool's ``INSERT`` is no slow
        path: it has no hub.

        **Handed no transaction on the rail**, the write runs in one of the store's own (:meth:`_in_its_own_transaction`),
        begun, every batch sent, committed, rolled back on a failure: the door is on ``l3.tx.copy`` alone. So a failure
        lands none of the rows, where each ``INSERT`` sent outside a transaction was its own commit and earlier ones
        stayed. Whether the hub carries a jsonb or vector column is known only from its ``tx.begin`` reply, so such
        rows open one too: through the door when it announced ``write_arrow_json_vector``, else the ``INSERT`` inside
        it, counted, as to a hub without the door. Rows the door declines whatever the hub (a tenant move, no pyarrow)
        open none, and go as before.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param rows: the rows, each keyed by column
        :ptype rows: Sequence[Mapping[str, Any]]
        :param max_rows: the most rows one statement writes
        :ptype max_rows: int
        :param max_bytes: the most bytes one statement's request comes to on the L3 rail
        :ptype max_bytes: int
        :param conn: the caller's transaction handle; ``None`` uses the pool (on the rail, a transaction of the
            store's own)
        :ptype conn: Any
        :return: rows written: through the door, the rows the hub's statements counted (inserted and updated, a held
            row ``DO NOTHING`` left alone not among them), as the ``INSERT``'s own command tag counts them; as the
            ``INSERT``, the rows sent
        :rtype: int
        :raises ValueError: when no schema is registered for ``table``, or the rows disagree on
            which columns they supply
        :raises DataLayerUnavailableError: when, on no transaction, one of several statements is refused with a
            conflict or a deadlock: those before it stay committed (:func:`committing_in_parts`)
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"upsert_many needs the schema of {table!r} registered")
        if not rows:
            return 0
        if (
            conn is None
            and self._opens_its_own_transaction(schema)
            and isinstance(_upsert_form(schema, rows[0], json_vector=None), _UpsertDoor)
        ):
            # no transaction around it on the rail: one of the store's own, the door being on l3.tx.copy alone (Pace
            # 2026-12-03: a big write outside a transaction left on the INSERT is a time bomb). A jsonb or vector
            # column opens one too: whether the hub carries it is in its tx.begin reply alone (write_arrow_json_vector),
            # and inside it the rows go through the door, or as the INSERT counted with that reason
            return await self._in_its_own_transaction(
                lambda own: self._upsert_rows(schema, table, rows, max_rows=max_rows, max_bytes=max_bytes, conn=own)
            )
        written, _lowest = await self._upsert_rows(
            schema, table, rows, max_rows=max_rows, max_bytes=max_bytes, conn=conn
        )
        return written

    def _opens_its_own_transaction(self, schema: TableSchema) -> bool:
        """whether a bulk write of ``schema``'s table handed no transaction runs in one this store opens: on the L3 rail
        (its pool measures its own requests), where the hub's Arrow write door is on ``l3.tx.copy`` alone, so only
        inside a session. Not under a request-bound connection (its transaction is the request's), nor for a versioned
        table that touches scope epochs: its rows' scopes are touched only in a ``CallerTransaction``, and its write
        with none is refused before anything is sent (``stamped_send``), as it always was.

        :param schema: the table's schema
        :ptype schema: TableSchema
        :return: whether it does
        :rtype: bool
        """
        declared = _versions(schema)
        return (
            _request_l3_conn.get() is None
            and _on_the_rail(self._pool)
            and (declared is None or declared.epochs is None)
        )

    async def _in_its_own_transaction(self, write: Callable[[Any], Awaitable[tuple[int, int | None]]]) -> int:
        """run ``write`` on a transaction of this store's own and commit it, its commit naming the rows' lowest stamp
        (``naming_commit_s_min``: the hub refuses a stamped transaction's commit that names none); rolled back when
        ``write`` raises, cancelled included.

        One transaction around every request of the write, under the backend's statement timeout (the one each
        ``l3.query`` statement of the write ran under before): a failure lands nothing of it, where each statement sent
        outside a transaction was its own commit. The one caller with no transaction, the L2-first saver
        (``save_many_to_store``), relies on no part landing: it saves the window again an epoch at a time, a carry
        being safe repeated (``l2_first._save_window_at_once``).

        :param write: the write, handed the transaction's connection; answers its rows written and lowest stamp
        :ptype write: Callable[[Any], Awaitable[tuple[int, int | None]]]
        :return: the rows written
        :rtype: int
        """
        transaction = self.transaction()
        own = await transaction.__aenter__()
        try:
            written, lowest = await write(own)
        except BaseException as error:
            await transaction.__aexit__(type(error), error, error.__traceback__)
            raise
        with naming_commit_s_min(lowest):
            await transaction.__aexit__(None, None, None)
        return written

    async def _upsert_rows(
        self,
        schema: TableSchema,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        max_rows: int,
        max_bytes: int,
        conn: Any,
    ) -> tuple[int, int | None]:
        """:meth:`upsert_many` of at least one row on ``conn``: through the hub's door, or as the ``INSERT``.

        :param schema: the table's schema
        :ptype schema: TableSchema
        :param table: the table
        :ptype table: str
        :param rows: the rows; at least one
        :ptype rows: Sequence[Mapping[str, Any]]
        :param max_rows: the most rows one statement writes
        :ptype max_rows: int
        :param max_bytes: the most bytes one statement's request comes to on the L3 rail
        :ptype max_bytes: int
        :param conn: the caller's transaction handle; None for the pool
        :ptype conn: Any
        :return: the rows written, and their lowest stamp (None for rows that stamp none)
        :rtype: tuple[int, int | None]
        """
        door = _upsert_door(schema, rows[0], conn)
        if isinstance(door, _UpsertDoor):
            return await self._upsert_through_door(
                schema, table, rows, door, max_rows=max_rows, max_bytes=max_bytes, conn=conn
            )
        if _on_the_rail(conn if conn is not None else self._pool):
            slow_path(SLOW_UPSERT_STATEMENT, len(rows), door)
        # the rows' parameters built and each statement measured on a thread: tens of milliseconds of
        # Python a page, which on the loop held every call the process answers (_upsert_batches)
        columns, batches, lowest, touched = await asyncio.to_thread(
            _upsert_batches,
            schema,
            table,
            rows,
            max_rows=max_rows,
            max_bytes=max_bytes,
            measure=_request_measure(conn if conn is not None else self._pool),
            loop=asyncio.get_running_loop(),
        )
        # each statement says whether its rows stamp, with the rows' lowest stamp, as it was measured; a versioned
        # table's rows hand their scopes to the transaction that commits them
        with stamped_send(conn, lowest, touched, table=table):
            written = await self._bulk_inserts(schema, columns, batches, conn=conn)
        # the rows' parameters are this call's alone: freed as it returned, 33,786 rows of 179 held the loop
        # 10-15 ms (the WD2 bench, 2026-11-16), so they are freed on a thread, taking turns with the loop
        await asyncio.to_thread(emptied, [*batches, batches], asyncio.get_running_loop())
        return written, lowest

    async def _bulk_inserts(
        self, schema: TableSchema, columns: list[Column], batches: Sequence[Sequence[Sequence[Any]]], *, conn: Any
    ) -> int:
        """send each of ``batches`` as one multi-row ``INSERT`` (:func:`_bulk_statement`), in order, inside the
        caller's :func:`stamped_send`.

        :param schema: the table's schema
        :ptype schema: TableSchema
        :param columns: the columns every row supplies
        :ptype columns: list[Column]
        :param batches: each statement's rows' parameters
        :ptype batches: Sequence[Sequence[Sequence[Any]]]
        :param conn: the caller's transaction handle; None for the pool
        :ptype conn: Any
        :return: the rows sent
        :rtype: int
        """
        # each statement's text and parameters laid out on a thread: a page's text names every parameter (32,000 of
        # them at 179 columns) and its parameters are flattened a value at a time, 7-8 ms a statement on the loop, 187
        # statements a 33,786-row write (the WD2 bench, 2026-11-16). One text a statement size
        texts: dict[int, str] = {}
        written = 0
        for batch in batches:
            sql, params = (
                await asyncio.to_thread(_bulk_statement, schema, columns, batch, texts, asyncio.get_running_loop())
                if len(batch) * len(columns) > _STATEMENT_ON_THREAD_PARAMS
                else _bulk_statement(schema, columns, batch, texts)
            )
            with _in_parts("a bulk upsert", len(batches), conn):
                await self._execute(sql, *params, conn=conn)
            written += len(batch)
        return written

    async def _upsert_through_door(
        self,
        schema: TableSchema,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        door: _UpsertDoor,
        *,
        max_rows: int,
        max_bytes: int,
        conn: Any,
    ) -> tuple[int, int | None]:
        """:meth:`upsert_many` through the hub's Arrow write door: the rows' values built and batched on a thread as a
        copy's are (:func:`_copy_batches`, the caller's order kept), each batch one ``copy_records_to_table`` naming
        ``door``'s statement, halved past one request (:meth:`_copy_halving`); a piece the door does not take goes as
        the ``INSERT``, counted (:data:`SLOW_UPSERT_STATEMENT`), nothing of it having been sent.

        :param schema: the table's schema
        :ptype schema: TableSchema
        :param table: the table
        :ptype table: str
        :param rows: the rows; at least one
        :ptype rows: Sequence[Mapping[str, Any]]
        :param door: the door's form (:func:`_upsert_door`)
        :ptype door: _UpsertDoor
        :param max_rows: the most rows one request (one statement at the hub) carries
        :ptype max_rows: int
        :param max_bytes: the most bytes one request comes to
        :ptype max_bytes: int
        :param conn: the caller's connection, its transaction open and its hub's door announced
        :ptype conn: Any
        :return: the rows the hub's statements counted (a batch sent as the ``INSERT``: its rows), and the rows' lowest
            stamp
        :rtype: tuple[int, int | None]
        """
        loop = asyncio.get_running_loop()
        names, batches, lowest, touched = await asyncio.to_thread(
            _copy_batches,
            schema,
            table,
            rows,
            max_rows=max_rows,
            max_bytes=max_bytes,
            conn=conn,
            loop=loop,
            by_key=False,
            form="upsert",
        )
        columns = [schema.column(name) for name in names]

        async def inserted(piece: Sequence[Sequence[Any]], closed: ArrowWriteDoorClosedError) -> int:
            # a piece the door does not take: the INSERT, built and measured on a thread, counted
            slow_path(SLOW_UPSERT_STATEMENT, len(piece), closed.reason)
            statements = await asyncio.to_thread(
                _insert_batches_of,
                schema,
                columns,
                piece,
                max_rows=max_rows,
                max_bytes=max_bytes,
                measure=_request_measure(conn),
                lowest=lowest,
                loop=loop,
            )
            return await self._bulk_inserts(schema, columns, statements, conn=conn)

        written = 0
        # every request says whether its rows stamp, with their lowest stamp, as it was measured; a versioned table's
        # rows hand their scopes to the transaction that commits them
        with stamped_send(conn, lowest, touched, table=table):
            for batch in batches:
                written += await self._copy_halving(table, names, batch, door.fields, closed_door=inserted, conn=conn)
        # the records are this call's alone, freed on a thread as the INSERT's parameters are
        await asyncio.to_thread(emptied, [*batches, batches], loop)
        _logger.debug("bulk upsert through the arrow door", extra={"extra_data": {"table": table, "rows": written}})
        return written, lowest

    async def _copy_halving(
        self,
        table: str,
        names: Sequence[str],
        batch: Sequence[Sequence[Any]],
        fields: Mapping[str, Any],
        *,
        closed_door: Callable[[Sequence[Sequence[Any]], ArrowWriteDoorClosedError], Awaitable[int]],
        conn: Any,
    ) -> int:
        """one batch through the hub's Arrow write door: one ``copy_records_to_table`` with ``fields`` (an upsert's
        conflict target, an append, the jsonb and vector columns' ``text_cast``). The one halving of every door write
        (:meth:`upsert_many`, :meth:`copy_many`, :meth:`mark_gone`): a batch whose Arrow is past one request (the
        batches are cut by the copy's JSON measure, and Arrow lays out some rows wider: small integers, nulls) is
        halved and each half sent in turn, in order, until a piece fits or one row remains. A piece the door does not
        take (one row past the request, or a door closed for another reason) goes to ``closed_door``, nothing of it
        having been sent: each caller's ``INSERT``, counted at its own site. At most one Arrow build of the batch's rows
        a halving, about ten for a thousand.

        Here and not in the connection: the connection answers for one request, so a batch it cut and then failed on
        part way would leave its first parts sent and the caller unable to send only the rest.

        :param table: the table
        :ptype table: str
        :param names: the columns each record holds, in order
        :ptype names: Sequence[str]
        :param batch: the records
        :ptype batch: Sequence[Sequence[Any]]
        :param fields: the keyword arguments of ``copy_records_to_table``
        :ptype fields: Mapping[str, Any]
        :param closed_door: writes a piece the door did not take, and answers its rows written
        :ptype closed_door: Callable[[Sequence[Sequence[Any]], ArrowWriteDoorClosedError], Awaitable[int]]
        :param conn: the transaction's connection
        :ptype conn: Any
        :return: the rows the hub's statements counted (a piece ``closed_door`` wrote: what it answered)
        :rtype: int
        """
        try:
            tag = await conn.copy_records_to_table(table, records=batch, columns=list(names), **fields)
        except ArrowWriteDoorClosedError as closed:
            if closed.past_budget and len(batch) > 1:
                half = len(batch) // 2
                first = await self._copy_halving(table, names, batch[:half], fields, closed_door=closed_door, conn=conn)
                return first + await self._copy_halving(
                    table, names, batch[half:], fields, closed_door=closed_door, conn=conn
                )
            return await closed_door(batch, closed)
        return parse_rowcount(tag)

    async def _plain_inserts(
        self, table: str, columns: Sequence[Column], rows: Sequence[Sequence[Any]], *, max_rows: int, conn: Any
    ) -> int:
        """``rows`` as multi-row ``INSERT`` statements with no conflict clause (a copy's and a gone marker's), ``max_rows``
        a statement within the bind-parameter limit, in order, inside the caller's :func:`stamped_send`.

        :param table: the table
        :ptype table: str
        :param columns: the columns each row holds, in order
        :ptype columns: Sequence[Column]
        :param rows: each row's values as bound
        :ptype rows: Sequence[Sequence[Any]]
        :param max_rows: the most rows one statement writes
        :ptype max_rows: int
        :param conn: the caller's transaction handle
        :ptype conn: Any
        :return: the rows sent
        :rtype: int
        """
        width = len(columns)
        per_statement = max(1, min(max_rows, schema_sql.MAX_STATEMENT_PARAMS // width))
        names = ", ".join(column.name for column in columns)
        for start in range(0, len(rows), per_statement):
            batch = rows[start : start + per_statement]
            values = ", ".join(
                "("
                + ", ".join(
                    schema_sql.render_param(column, row * width + place + 1) for place, column in enumerate(columns)
                )
                + ")"
                for row in range(len(batch))
            )
            await self._execute(
                f"INSERT INTO {table} ({names}) VALUES {values}",
                *(value for row in batch for value in row),
                conn=conn,
            )
        return len(rows)

    async def copy_many(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        max_rows: int,
        max_bytes: int,
        conn: Any,
        append: bool = False,
    ) -> int:
        """Insert many new rows of a schema-registered table with ``COPY``, on the caller's transaction.

        The bulk load's other form beside :meth:`upsert_many`: no conflict clause, so a key already
        held fails the copy and with it the caller's transaction. The rows are ordered by primary
        key first, the order a bulk load into YugabyteDB wants, and each copy goes to the
        connection's ``copy_records_to_table`` -- asyncpg's own on a direct connection, the
        ``l3.tx.copy`` request on the rail's. Columns and values are the ones :meth:`upsert_many`
        would bind (:func:`schema_sql.insert_columns_for_data`, :func:`schema_sql.build_insert_params`),
        so the two forms write the same row. Batches split by ``max_rows`` and, where the connection
        measures its request (``copy_request_bytes``: the rail's), by ``max_bytes`` of the whole request; a
        direct connection streams the copy, so its batches are cut by rows alone.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param rows: the rows, each keyed by column
        :ptype rows: Sequence[Mapping[str, Any]]
        :param max_rows: the most rows one copy carries; at least one
        :ptype max_rows: int
        :param max_bytes: the most bytes one copy's request comes to on the L3 rail
        :ptype max_bytes: int
        :param conn: the caller's connection, its transaction open
        :ptype conn: Any
        :param append: the rows are a versioned table's new versions (append-only L3); on the rail the request says
            so (``append``)
        :ptype append: bool
        :return: rows written
        :rtype: int
        :raises ValueError: when no schema is registered for ``table``, ``max_rows`` is under one,
            the rows disagree on which columns they supply, or a column is one a copy cannot write
            (:func:`schema_sql.copy_writes`: a jsonb or a vector, except to a hub that announced
            ``write_arrow_json_vector``, whose Arrow copy carries them as the text it casts)
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"copy_many needs the schema of {table!r} registered")
        if max_rows < 1:
            raise ValueError(f"{table}: max_rows must be at least 1, got {max_rows}")
        if not rows:
            return 0
        # the rows' values built, ordered and sized on a thread, as an upsert's are (_copy_batches)
        names, batches, lowest, touched = await asyncio.to_thread(
            _copy_batches,
            schema,
            table,
            rows,
            max_rows=max_rows,
            max_bytes=max_bytes,
            conn=conn,
            loop=asyncio.get_running_loop(),
        )
        rail = getattr(conn, "copy_request_bytes", None) is not None
        # on the rail an append says so, for the broker's own marking; a direct connection's copy takes no such word
        appending: dict[str, Any] = {"append": True} if append and rail else {}
        # a jsonb or vector column goes as the text the hub casts: _copy_batches let one through only to a hub that
        # announced it (write_arrow_json_vector)
        cast = _text_cast(schema.column(name) for name in names)
        if cast:
            appending["text_cast"] = cast
        written = 0
        # each copy says whether its rows stamp, with the rows' lowest stamp, as it was measured; a versioned table's
        # rows hand their scopes to the transaction that commits them
        columns = [schema.column(name) for name in names]

        async def inserted(piece: Sequence[Sequence[Any]], closed: ArrowWriteDoorClosedError) -> int:
            # one row whose Arrow alone is past one request to a hub with the door: the INSERT
            slow_path(SLOW_COPY_STATEMENT, len(piece), closed.reason)
            return await self._plain_inserts(table, columns, piece, max_rows=max_rows, conn=conn)

        with stamped_send(conn, lowest, touched, table=table):
            for batch in batches:
                await self._copy_halving(table, names, batch, appending, closed_door=inserted, conn=conn)
                written += len(batch)
        # the records are this call's alone, freed on a thread as an upsert's parameters are (upsert_many)
        await asyncio.to_thread(emptied, [*batches, batches], asyncio.get_running_loop())
        _logger.debug("bulk copy", extra={"extra_data": {"table": table, "rows": written}})
        return written

    def counts_slow_write(self, table: str, columns: Sequence[str], *, copy: bool, conn: Any) -> bool:
        """whether rows of ``columns`` written as Python values on ``conn`` (:meth:`upsert_many`, or with ``copy``
        :meth:`copy_many`) take a slow path that the write counts itself: the upsert's ``INSERT``
        (:data:`SLOW_UPSERT_STATEMENT`, :func:`_upsert_door` declining, with its reason: a hub without the door, or a
        jsonb or vector column to a hub without ``write_arrow_json_vector``,
        :data:`~threetears.core.backends.arrow_copy.NO_JSON_VECTOR_DOOR`), a copy's JSON rows
        (``nats_proxy.copy_json``: a hub that reads no Arrow copy, or no pyarrow). So a caller that falls back to that write counts nothing of
        its own: one slow path, counted once, where its cause is known.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param columns: the rows' columns
        :ptype columns: Sequence[str]
        :param copy: the rows go as a copy (new rows, or a versioned table's append), not an upsert
        :ptype copy: bool
        :param conn: the caller's connection, its transaction open
        :ptype conn: Any
        :return: whether it does
        :rtype: bool
        :raises ValueError: when no schema is registered for ``table``
        :raises KeyError: when the rows lack a required column, as the write refuses them
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"a bulk write needs the schema of {table!r} registered")
        if not _on_the_rail(conn if conn is not None else self._pool):
            return False
        if copy:
            return getattr(conn, "copy_arrow", False) is not True or not arrow_copy_available()
        return isinstance(_upsert_door(schema, dict.fromkeys(columns), conn), str)

    def arrow_write_plan(
        self,
        table: str,
        columns: Sequence[str],
        types: Sequence[Any],
        *,
        kind: Literal["upsert", "copy", "delete", "gone"],
        conn: Any,
    ) -> ArrowWritePlan | None:
        """how an Arrow table's rows are written to ``table`` through the hub's Arrow write door on ``conn``; None
        when they cannot be, and are written as Python values instead (:meth:`upsert_many`, :meth:`copy_many`,
        :meth:`delete_many`).

        The rows go as :meth:`upsert_many` or :meth:`copy_many` would send them: the columns
        :func:`schema_sql.insert_columns_for_data` emits for them (a server-default column they leave out is left
        out; a nullable one is sent all null; a required one is refused), an upsert's ``SET`` list the bulk
        statement's (:func:`schema_sql.bulk_update_columns`), a copy ordered by key. A delete sends the key's columns
        alone. None, the rows written as Python values: on a connection without the door (a direct connection, or a
        hub that announced no ``write_arrow``), without pyarrow, for an upsert into a table whose conflict clause is
        ``raise``, when a column sent is a jsonb or a vector and the hub did not announce ``write_arrow_json_vector``
        (:data:`NO_JSON_VECTOR_DOOR`), or the rows' type for any other column is one the door does not carry
        (:func:`~threetears.core.backends.arrow_copy.write_type`). A jsonb or vector column, to a hub that announced it,
        goes as the text the hub casts whatever its Arrow type (:attr:`ArrowWritePlan.text_cast`,
        :func:`~threetears.core.backends.arrow_copy.planned_write_table`).

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param columns: the rows' columns
        :ptype columns: Sequence[str]
        :param types: each column's Arrow type, in the order of ``columns``
        :ptype types: Sequence[pyarrow.DataType]
        :param kind: an upsert, a copy of new rows, a delete of keys, or a versioned table's "gone" markers (the rows
            its :attr:`~threetears.core.collections.schema_backed.TableSchema.gone_marker_columns`)
        :ptype kind: Literal["upsert", "copy", "delete", "gone"]
        :param conn: the caller's connection, its transaction open
        :ptype conn: Any
        **A versioned table** (``TableSchema.versioned``) is append-only: its upsert is planned as an ``"append"``
        (the rows inserted as the key's new versions, no conflict clause; the hub copies them into the table) and its
        "gone" markers likewise; a ``"delete"`` of it is refused.

        :return: the plan, or None
        :rtype: ArrowWritePlan | None
        :raises ValueError: when no schema is registered for ``table``, or the kind does not fit the table
            (:class:`~threetears.core.ddl.row_epoch.AppendOnlyWriteError` for a delete of a versioned table)
        :raises KeyError: when the rows lack a key column, a required column of an upsert or a copy, or a marker's
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"an Arrow write needs the schema of {table!r} registered")
        versioned = schema.versioned
        if kind == "delete":
            _refuse_versioned_delete(schema, table)
        if kind == "gone" and not versioned:
            raise ValueError(f"{table}: gone markers are a versioned table's; it is not one (row_versions)")
        given = dict(zip(columns, types, strict=True))
        missing_key = [name for name in schema.pk_columns if name not in given]
        if missing_key:
            raise KeyError(f"{table}: the rows have no key column {missing_key[0]!r}")
        if getattr(conn, "write_arrow", False) is not True or not arrow_copy_available():
            return None
        if kind == "delete":
            emitted = [column for name in schema.pk_columns if (column := schema.get_column(name)) is not None]
        elif kind == "gone":
            emitted = [schema.column(name) for name in schema.gone_marker_columns]
            unmarked = [column.name for column in emitted if column.name not in given]
            if unmarked:
                raise KeyError(f"{table}: a gone marker carries {unmarked[0]!r}, and the rows have none")
        else:
            emitted = schema_sql.insert_columns_for_data(schema, given)
        # a versioned table's write appends (no conflict clause, so no update list): its own epoch is a new version
        appends = versioned and kind in ("upsert", "gone")
        update = None if kind != "upsert" or appends else schema_sql.bulk_update_columns(schema, emitted)
        if (kind == "upsert" and not appends and update is None) or _door_declines(
            schema, emitted, update, _json_vector_door(conn)
        ) is not None:
            return None
        # a jsonb or vector column the rows supply goes as the text the hub casts, whatever its Arrow type: text, a
        # struct or list (jsonb), a list of floats (vector); converted on the build thread (planned_write_table)
        cast = {name: tag for name, tag in _text_cast(emitted).items() if name in given}
        sent: list[tuple[str, str | None, Any]] = []
        for column in emitted:
            if column.name in cast:
                sent.append((column.name, column.name, text_cast_type()))
            elif column.name in given:
                carried = write_type(given[column.name], as_utc=column.column_type == "datetimetz")
                if carried is None:
                    return None
                sent.append((column.name, column.name, carried))
            elif column.nullable:
                sent.append((column.name, None, None))
            else:
                raise KeyError(f"{table}.save_to_store: required column {column.name!r} missing from data")
        if appends or kind == "gone":
            # "gone" is a versioned table's alone (refused above otherwise), so it always appends
            return ArrowWritePlan(kind="append", columns=tuple(sent), text_cast=tuple(cast.items()))
        return ArrowWritePlan(
            kind=kind,
            columns=tuple(sent),
            conflict_columns=tuple(schema.pk_columns) if kind == "upsert" else (),
            update_columns=tuple(update or ()),
            sort_by=tuple(schema.pk_columns) if kind == "copy" else (),
            text_cast=tuple(cast.items()),
        )

    async def write_arrow(
        self, table: str, rows: Any, plan: ArrowWritePlan, *, conn: Any, max_rows: int | None = None
    ) -> int:
        """write an Arrow table's rows to ``table`` as :meth:`arrow_write_plan` planned, on the caller's transaction:
        the request's table built by Arrow on a thread (each column cast to the type the door carries, a copy ordered
        by key), then sent through the connection's write door (``write_arrow_rows``), cut by Arrow slices against the
        request budget and, given, ``max_rows``. A failing request fails the caller's transaction.

        :param table: the table
        :ptype table: str
        :param rows: the rows, of the columns and types the plan was made for
        :ptype rows: pyarrow.Table
        :param plan: the plan
        :ptype plan: ArrowWritePlan
        :param conn: the caller's connection, its transaction open and its hub's door announced
        :ptype conn: Any
        :param max_rows: the most rows one request (one statement at the hub) carries; None for the budget's bytes alone
        :ptype max_rows: int | None
        :return: the rows the hub's statements counted
        :rtype: int
        """
        if not rows.num_rows:
            return 0
        schema = self._schemas.get(table)
        if plan.kind != "delete":
            _refuse_unstamped_arrow(schema, table, rows)
        # the request's table, and the rows' lowest stamp for a table that stamps (a key delete carries none), by Arrow
        planned, lowest, touched = await asyncio.to_thread(
            _planned_touched,
            schema,
            rows,
            plan,
            plan.kind != "delete" and _stamps(schema),
            asyncio.get_running_loop(),
        )
        # an append (a versioned table's versions or gone markers) says so, so the hub copies the rows into the table
        # and notes them a row each, as the upsert they replace was noted; named only then, for a door that predates it
        appending: dict[str, bool] = {"append": True} if plan.kind == "append" else {}
        # every request of the write says whether its rows stamp: the hub reads it, never the table's catalog; a
        # versioned table's rows hand their scopes to the transaction that commits them
        with stamped_send(conn, lowest, touched, table=table):
            written: int = await conn.write_arrow_rows(
                table,
                planned,
                conflict_columns=plan.conflict_columns,
                update_columns=plan.update_columns,
                delete=plan.kind == "delete",
                max_rows=max_rows,
                **appending,
            )
        _logger.debug(
            "Arrow write", extra={"extra_data": {"table": table, "kind": plan.kind, "rows": int(rows.num_rows)}}
        )
        return written

    async def truncate(self, table: str, *, reason: str | None = None) -> None:
        """Empty ``table`` with ``TRUNCATE``, alone and outside any transaction. On a direct pool the collection
        records the epoch itself, ``reason`` with it.

        A table that carries an epoch (a restore reads it back from its rows) gets its reset marker first, on the same
        connection under the same lock (:func:`~threetears.core.ddl.run_markers.record_table_reset`): a ``TRUNCATE``
        leaves no row, so the marker is what a restore, the writers' backstop and a keys-unknown page hear the reset
        by. One in a schema without the run-marker table is refused before anything is emptied.

        On the rail the broker runs it (``NatsProxyL3Backend.truncate``, the ``l3.truncate``
        request), under the database's DDL lock and only for a table of the caller's own data
        space. On a direct pool it runs here, on one connection holding that same lock
        (:func:`~threetears.core.data.migrations.ddl_lock.database_ddl_lock`), so it never meets a
        migration's DDL halfway. ``TRUNCATE`` is not transactional, so it is refused inside a
        request's bound transaction (:func:`bound_request_connection`) rather than run beside it.

        :param table: the table, named as the store's other statements name it
        :ptype table: str
        :param reason: ``"reset"`` for an operator's reset; on the rail the request names it for the broker
        :ptype reason: str | None
        :return: nothing
        :rtype: None
        :raises ValueError: when a request-scoped connection is bound, or the name is not a plain
            identifier
        :raises TableResetUnrecordedError: when the table carries an epoch and its schema holds no run-marker table
        """
        if _request_l3_conn.get() is not None:
            raise ValueError(
                f"TRUNCATE of {table!r} runs alone, outside any transaction; a request's bound connection is open"
            )
        if isinstance(self._pool, TruncatingStore):
            await whole_read(
                self._pool.truncate(table, **({"reason": reason} if reason is not None else {})),
                kind="operator_reset",
                reason="an operator's reset empties the table with TRUNCATE; SchemaBackedCollection.reset is its one caller",
                ruling="Pace 2026-11-12: operator_reset declared in code; coordinator 2026-11-12: plain truncate() retired, reset() the one caller",
                proof="packages/core/tests/unit/collections/test_truncate.py::test_the_store_s_truncate_is_reached_only_from_an_operator_s_reset",
            )
            return
        name = as_written(_plain_identifier(table))
        with _unmask_asyncpg_release_race():
            async with self._pool.acquire() as conn, database_ddl_lock(ConnectionSession(conn)):
                # the reset's marker before the rows go, so a restore or the backstop never misses it
                await record_table_reset(conn, name, next_epoch())
                await whole_read(
                    conn.execute(f"TRUNCATE TABLE {name}"),
                    kind="operator_reset",
                    reason="an operator's reset empties the table with TRUNCATE; SchemaBackedCollection.reset is its one caller",
                    ruling="Pace 2026-11-12: operator_reset declared in code; coordinator 2026-11-12: plain truncate() retired, reset() the one caller",
                    proof="packages/core/tests/unit/collections/test_truncate.py::test_the_store_s_truncate_is_reached_only_from_an_operator_s_reset",
                )
        _logger.info("table truncated", extra={"extra_data": {"table": table}})

    async def analyze(self, table: str) -> None:
        """refresh ``table``'s planner statistics: ``ANALYZE`` on a direct connection; nothing on the L3 rail,
        whose broker analyses a loaded table itself once its loads settle (and refuses the statement from a pod).

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        if getattr(type(self._pool), "accepts_scoped_reads", False):
            return
        await whole_read(
            self.execute(f"ANALYZE {_quote_ident(table)}"),
            kind="cold_start",
            reason="a table a reload emptied and filled again is analysed once, so its first reads plan by its indexes",
            ruling="Pace 2026-11-12: a true cold start's fill reads whole; Pace 2026-11-15: a reload's one ANALYZE is part of its cold start",
            proof="packages/core/tests/unit/collections/test_load_files.py::test_the_store_s_analyze_is_reached_only_from_a_reload",
            speed="packages/core/tests/integration/test_reload_analyzed_live.py::test_a_reload_s_analyze_speed_at_real_size",
        )

    async def load_files(
        self,
        table: str,
        files: Sequence[LoadFile],
        *,
        columns: Sequence[str],
        constants: Mapping[str, Any],
        rows_per_transaction: int,
        timeout_ms: int,
        key_prefixes: Sequence[Mapping[str, Any]] | None = None,
        lane: str | None = None,
        write_version: int | None = None,
    ) -> LoadResult:
        """Insert every row of parquet ``files`` into ``table`` with ``COPY``, committing as it goes. On a direct pool
        the collection records the epoch itself, ``key_prefixes`` with it. On the rail the request names them for the
        broker.

        **Under a writer lane** (``lane``, with the lane's ``write_version``: ``ScopeEpochs``' "Lanes"), a versioned
        table's touch of each file's scopes names the lane's marks of them, pending by the write, instead of the
        scopes' own rows (:func:`~threetears.core.ddl.row_epoch.touch_lane_marks`): the lane's commit then moves every
        scope the load wrote, one with no row yet among them, and hears its stamp. The same statements as the default
        lane's touch, one a batch of scopes. On the rail the request names the lane (the broker touches the marks).

        The load's columns are checked against the table's registered schema first, on either path,
        so a caller's local run refuses what the rail would. On the rail the broker then does it
        (``NatsProxyL3Backend.load_files``, the ``l3.load_files`` request), fetching each file itself
        and admitting only an ``https`` URL of the caller's own export. On a direct pool -- a local
        run, a test -- it runs here the way the broker runs it: each URL admitted
        (:func:`_check_load_url`: ``https``, ``http`` on this machine, or ``file``), each file
        fetched (:func:`_fetch_load_file`) and read (pyarrow,
        off the loop), held to the row count its :class:`LoadFile` declares, its rows given the
        ``constants`` and ordered by primary key, and copied (``copy_records_to_table``) in transactions
        each bounded by ``timeout_ms``: consecutive whole files whose declared rows total at most
        ``rows_per_transaction`` in one (:func:`_load_groups`), a larger file alone in transactions of
        ``rows_per_transaction`` rows. A versioned table's scopes are touched in a group's first transaction,
        once each, after its copy (:meth:`_touch_loaded_scopes`).
        Values are written as an insert binds them (:func:`schema_sql.normalize_write_value`).
        Insert-only: a key already held fails that transaction, and the load stops there; the
        transactions before it stay committed. The load's own checks run before anything is
        written, and each group's files' before any of their rows are.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param files: the parquet files, in order
        :ptype files: Sequence[LoadFile]
        :param columns: the table's columns each file supplies
        :ptype columns: Sequence[str]
        :param constants: column -> the value every row takes for it
        :ptype constants: Mapping[str, Any]
        :param rows_per_transaction: the most rows one committed transaction writes; at least one
        :ptype rows_per_transaction: int
        :param timeout_ms: the most time one transaction may take, in milliseconds
        :ptype timeout_ms: int
        :param key_prefixes: the key prefixes the load's rows fall in, each the leading key columns and their values
        :ptype key_prefixes: Sequence[Mapping[str, Any]] | None
        :param lane: the writer lane the load writes in; None for the default lane, whose statements are today's
        :ptype lane: str | None
        :param write_version: the lane's write in progress (``ScopeEpochs.begin(lane=...)``); required with ``lane``
        :ptype write_version: int | None
        :return: the rows written, every file's and each file's
        :rtype: LoadResult
        :raises ValueError: when no schema is registered for ``table``, no column is named, a column
            is named twice, is not the table's or is one a copy cannot write, the key is not wholly supplied,
            ``rows_per_transaction`` or ``timeout_ms`` is under one, a request's bound connection is
            open, or a file lacks a column or holds a different number of rows than declared; when ``lane`` is not
            a lane's name or comes without ``write_version``
        :raises asyncpg.UniqueViolationError: when a row names a key the table already holds
        :raises DataLayerUnavailableError: when the database refuses one of the load's transactions with a conflict or
            a deadlock every time it is run: the transactions before it stay committed (:func:`committing_in_parts`)
        """
        if _request_l3_conn.get() is not None:
            raise ValueError(f"a load of {table!r} commits its own transactions; a request's bound connection is open")
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"load_files needs the schema of {table!r} registered")
        if rows_per_transaction < 1:
            raise ValueError(f"{table}: rows_per_transaction must be at least 1, got {rows_per_transaction}")
        if timeout_ms < 1:
            raise ValueError(f"{table}: timeout_ms must be at least 1, got {timeout_ms}")
        if not columns:
            raise ValueError(f"{table}: a load names the columns its files supply; none were named")
        names = [*columns, *constants]
        if len(set(names)) != len(names):
            raise ValueError(f"{table}: a column is named twice among the files' columns and the constants: {names}")
        declared = {column.name: column for column in schema.columns}
        unknown = [name for name in names if name not in declared]
        if unknown:
            raise ValueError(f"{table} has no column {unknown[0]!r}")
        unkeyed = [name for name in schema.pk_columns if name not in names]
        if unkeyed:
            raise ValueError(
                f"{table}: a load must supply every key column; {unkeyed[0]!r} is in no file and no constant"
            )
        if schema.row_epoch is not None and EPOCH_COLUMN not in columns and constants.get(EPOCH_COLUMN) is None:
            raise _unstamped(table)
        if lane is not None:
            lane_record(lane)
            if write_version is None:
                raise ValueError(
                    f"{table}: a load under lane {lane!r} names the lane's write in progress (write_version)"
                )
        if isinstance(self._pool, LoadingStore):
            # the checks above are the schema's, so both paths refuse alike; what follows is this
            # path's own: the broker copies parquet with its own codecs (so a column a binary copy
            # of bound values cannot write is for it to judge) and admits a URL by its own rule
            if _stamps(schema) and constants.get(EPOCH_COLUMN) is None:
                # the broker commits the load and names its lowest stamp on its records: a stamp read from files
                # only the broker sees is one this request cannot name
                raise UnstampedWriteError(
                    f"{table} declares a row epoch: a load through the broker stamps its rows with one epoch, named "
                    f"as a constant ({EPOCH_COLUMN!r}), so its request names its stamp; this one reads it from the files"
                )
            named: dict[str, Any] = {"key_prefixes": key_prefixes} if key_prefixes else {}
            if lane is not None:
                # named only under a lane: a default-lane request is exactly today's
                named = {**named, "lane": lane, "write_version": write_version}
            with stamping_write(_stamp_of(schema, constants.get(EPOCH_COLUMN)), table=table):
                return await self._pool.load_files(
                    table,
                    files,
                    columns=columns,
                    constants=constants,
                    rows_per_transaction=rows_per_transaction,
                    timeout_ms=timeout_ms,
                    **named,
                )
        unwritable = [declared[name] for name in names if not schema_sql.copy_writes(declared[name])]
        if unwritable:
            raise ValueError(
                f"{table}: a copy cannot write the {unwritable[0].column_type} column {unwritable[0].name!r}"
            )
        for file in files:
            _check_load_url(file.url)
        fixed = [schema_sql.normalize_write_value(declared[name], value) for name, value in constants.items()]
        key_positions = [names.index(name) for name in schema.pk_columns]
        loaded: list[FileLoad] = []
        for group in _load_groups(files, rows_per_transaction):
            counts: list[int] = []
            records: list[Any] = []
            for index in group:
                file = files[index]
                data = await _fetch_load_file(file.url)
                try:
                    held, values = await asyncio.to_thread(_parquet_columns, data, list(columns))
                except ValueError as exc:
                    raise ValueError(f"{table}: file {index}: {exc}") from exc
                if held != file.rows:
                    raise ValueError(f"{table}: file {index} holds {held} rows; the load declares {file.rows}")
                records.extend(
                    (
                        *(schema_sql.normalize_write_value(declared[name], value) for name, value in zip(columns, row)),
                        *fixed,
                    )
                    for row in zip(*values)
                )
                counts.append(held)
            records.sort(key=lambda record: tuple(record[position] for position in key_positions))
            with committing_in_parts(f"a load of {table!r}"):
                for start in range(0, len(records), rows_per_transaction):
                    # a transaction YugabyteDB refused with a conflict left nothing written, so the whole of it is run again
                    await retry_serialization_conflicts(
                        partial(
                            self._load_batch,
                            table,
                            records[start : start + rows_per_transaction],
                            names,
                            # a versioned table's group touches every scope its rows name in the transaction that first
                            # commits them
                            touching=records if start == 0 else (),
                            schema=schema,
                            timeout_ms=timeout_ms,
                            lane=lane,
                            version=write_version,
                        ),
                        attempts=_LOAD_CONFLICT_ATTEMPTS,
                        first_wait=_LOAD_CONFLICT_FIRST_WAIT,
                        what="a load's transaction",
                        extra={"table": table},
                    )
            loaded.extend(FileLoad(index=index, rows_loaded=count) for index, count in zip(group, counts))
        result = LoadResult(row_count=sum(file.rows_loaded for file in loaded), files=tuple(loaded))
        _logger.info(
            "table loaded from files",
            extra={"extra_data": {"table": table, "files": len(loaded), "rows": result.row_count}},
        )
        return result

    async def _load_batch(
        self,
        table: str,
        batch: Sequence[Any],
        names: Sequence[str],
        *,
        touching: Sequence[Any],
        schema: TableSchema,
        timeout_ms: int,
        lane: str | None,
        version: int | None,
    ) -> None:
        """copy one transaction's rows of a load on a direct pool and commit them, on a connection of its own: a unit
        safe to run again when the database refused it, since it opens the transaction and nothing it wrote outlives
        a refusal.

        :param table: the table
        :ptype table: str
        :param batch: the transaction's records
        :ptype batch: Sequence[Any]
        :param names: the columns each record holds, in order
        :ptype names: Sequence[str]
        :param touching: the records whose scopes the transaction touches, after the copy and before its COMMIT, as a
            pod's own transaction does: its whole group's in the group's first transaction, none in a later one
        :ptype touching: Sequence[Any]
        :param schema: the table's schema
        :ptype schema: TableSchema
        :param timeout_ms: the most time the transaction may take, in milliseconds
        :ptype timeout_ms: int
        :param lane: the writer lane; None the default one
        :ptype lane: str | None
        :param version: the lane's write in progress; required with ``lane``
        :ptype version: int | None
        :return: nothing
        :rtype: None
        """
        with _unmask_asyncpg_release_race():
            async with asyncio.timeout(timeout_ms / 1000), self._pool.acquire() as conn, conn.transaction():
                await conn.copy_records_to_table(table, records=batch, columns=names)
                await self._touch_loaded_scopes(conn, schema, names, touching, lane=lane, version=version)

    @staticmethod
    async def _touch_loaded_scopes(
        conn: Any,
        schema: TableSchema,
        names: Sequence[str],
        records: Sequence[Any],
        *,
        lane: str | None = None,
        version: int | None = None,
    ) -> None:
        """touch the scopes a versioned table's loaded file group names (``ddl.row_epoch``'s "Every scope a stamped
        write's rows name is touched"), with the group's highest stamp, on ``conn``: in the transaction that first
        commits the group's rows, after their copy and before its COMMIT, as the broker does
        (``touch_scopes_in``). WHY there: the touch and the rows commit together, so no row is ever committed
        without its touch and no touch lands for rows that did not; and the scopes are locked only for the
        COMMIT's last moment. (The touch once had a transaction of its own, so the change notes would not mark it
        with the load; the change-note ring is gone, and that transaction only cost a round trip a file.) Nothing
        for any other table. Under a writer lane, the lane's marks of the scopes, pending by its write
        (:func:`touch_lane_marks`), in as many statements.

        :param conn: the connection, in the group's first transaction
        :ptype conn: asyncpg.Connection
        :param schema: the table's schema
        :ptype schema: TableSchema
        :param names: the columns each record holds, in order
        :ptype names: Sequence[str]
        :param records: the file's records
        :ptype records: Sequence[Any]
        :param lane: the writer lane; None the default one
        :ptype lane: str | None
        :param version: the lane's write in progress; required with ``lane``
        :ptype version: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: when ``lane`` comes without ``version``
        """
        declared = _versions(schema)
        if declared is None or declared.epochs is None or not records:
            return
        touched = await asyncio.to_thread(_loaded_touched, schema, names, records)
        if touched is None or not touched.scopes:
            return
        quoted = quote_identifier(touched.epochs)
        if lane is not None:
            if version is None:
                raise ValueError(f"a load under lane {lane!r} names the lane's write in progress (write_version)")
            await touch_lane_marks(
                conn,
                quoted,
                lane=lane,
                version=version,
                scopes=touched.scopes,
                stamp=touched.s_max,
                batch=_TOUCH_BATCH,
            )
            return
        for start in range(0, len(touched.scopes), _TOUCH_BATCH):
            batch = touched.scopes[start : start + _TOUCH_BATCH]
            await conn.execute(touch_last_epoch_sql(quoted), touched.s_max, list(batch))

    async def fetch_page(self, query: str, *params: Any) -> L3Page:
        """a keyset page's SELECT through the transport that may cut it: its rows, whether it was cut, its bytes.

        On the rail, its own :meth:`NatsProxyL3Backend.fetch_page`; on a bound or direct connection, which cuts
        nothing, :meth:`fetch`'s rows, never cut, at no stated size.

        :param query: the SELECT
        :ptype query: str
        :param params: its parameters
        :ptype params: Any
        :return: the page
        :rtype: L3Page
        """
        target, _ = self._target()
        # looked up on the class: a mock pool's instance answers any name it is asked
        paged = getattr(target, "fetch_page") if target is self._pool and hasattr(type(target), "fetch_page") else None
        if paged is None:
            return L3Page(rows=await self.fetch(query, *params), truncated=False, reply_bytes=0)
        page: L3Page = await paged(query, *params)
        return page

    async def fetch_arrow_page(self, query: str, *params: Any, types: Mapping[str, Any]) -> L3Page:
        """:meth:`fetch_page`, its rows one Arrow table (:func:`~threetears.core.backends.arrow_reply.l3_fetch_arrow`).

        :param query: the SELECT
        :ptype query: str
        :param params: its parameters
        :ptype params: Any
        :param types: column name -> its Arrow type, every column selected, in order
        :ptype types: Mapping[str, pyarrow.DataType]
        :return: the page, its rows a ``pyarrow.Table``
        :rtype: L3Page
        """
        target, _ = self._target()
        paged = (
            getattr(target, "fetch_arrow_page")
            if target is self._pool and hasattr(type(target), "fetch_arrow_page")
            else None
        )
        if paged is None:
            rows = await l3_fetch_arrow(self, query, *params, types=types)
            return L3Page(rows=rows, truncated=False, reply_bytes=0)
        page: L3Page = await paged(query, *params, types=types)
        return page

    @property
    def rows_per_statement(self) -> int | None:
        """the most rows the wrapped transport answers one statement, or None when it never cuts.

        The transport says so as its own ``rows_per_statement`` (``NatsProxyL3Backend``: the rail's
        :data:`~threetears.core.backends.protocol.L3_RAIL_ROW_CAP`). One that says nothing, or
        says it in a form that is not a count (a mock's auto-attribute), is taken to be the rail:
        a needless split at worst, never a row lost to a cut nobody looked for.

        :return: the cap, or None
        :rtype: int | None
        """
        stated = getattr(self._pool, "rows_per_statement", L3_RAIL_ROW_CAP)
        if stated is None:
            return None
        if isinstance(stated, int) and not isinstance(stated, bool):
            return stated
        return L3_RAIL_ROW_CAP

    async def delete_many(
        self,
        table: str,
        keys: Sequence[Sequence[Any]],
        *,
        max_rows: int,
        conn: Any = None,
    ) -> int:
        """Delete the rows of a schema-registered table named by ``keys``, every statement led by the key.

        Two key-led forms, whichever needs fewer statements (the first on a tie):

        - the keys grouped by all but one key column, the varying one, chosen to make the fewest
          groups (the leading column on a tie), each group ``max_rows`` keys a statement as
          ``DELETE ... WHERE <varying> = ANY($1) AND <rest of the key> = ...``
          (:func:`~threetears.core.backends.schema_sql.build_key_led_delete_sql`): one statement for
          a generation retired, or one race's geographies;
        - whole keys, ``max_rows`` a statement, one array a key column
          (:func:`~threetears.core.backends.schema_sql.build_whole_key_delete_sql`): for keys that
          share no value, which grouped would take a statement each.

        Either way a statement names whole keys, so a hash-sharded table is looked up at each one
        and never read whole: at most ``ceil(len(keys) / max_rows)`` statements when every key
        column has an array form. On ``conn`` a failing statement fails the caller's transaction,
        so every batch rolls back with it.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param keys: each row's key values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one statement names; at least one
        :ptype max_rows: int
        :param conn: the caller's transaction handle; ``None`` uses the pool
        :ptype conn: Any
        :return: keys named
        :rtype: int
        :raises ValueError: when no schema is registered for ``table``, ``max_rows`` is under one,
            a key is not as wide as the table's key, or no key column has an array form
        :raises DataLayerUnavailableError: when, on no transaction, one of several statements is refused with a
            conflict or a deadlock: those before it stay committed (:func:`committing_in_parts`)
        """
        _, named, statements = await self._planned_delete(table, keys, max_rows=max_rows)
        with _in_parts("a bulk delete", len(statements), conn):
            for sql, args in statements:
                await self._execute(sql, *args, conn=conn)
        _logger.debug(
            "key-led delete",
            extra={"extra_data": {"table": table, "keys": len(named), "statements": len(statements)}},
        )
        return len(named)

    async def delete_many_returning(
        self,
        table: str,
        keys: Sequence[Sequence[Any]],
        *,
        max_rows: int,
        conn: Any = None,
    ) -> dict[tuple[Any, ...], dict[str, Any]]:
        """:meth:`delete_many`, each statement returning the rows it deleted (``DELETE ... RETURNING``).

        One statement a batch reads and deletes the rows, where :meth:`fetch_many` then :meth:`delete_many`
        took two: a 5,000-row delete read for its messages cost 2.7 times one keyed delete on YugabyteDB that
        way. The statements are :meth:`delete_many`'s, key-led, and the rows are read as :meth:`fetch_many`
        reads them.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param keys: each row's key values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one statement names; at least one
        :ptype max_rows: int
        :param conn: the caller's connection; ``None`` uses the backend's own
        :ptype conn: Any
        :return: each deleted row under its key as ``keys`` names it; a key no row held left out
        :rtype: dict[tuple[Any, ...], dict[str, Any]]
        :raises ValueError: when no schema is registered for ``table``, ``max_rows`` is under one, a key is
            not as wide as the table's key, or no key column has an array form
        :raises DataLayerUnavailableError: when, on no transaction, one of several statements is refused with a
            conflict or a deadlock: those before it stay committed, and the rows they returned are lost with the call
            (:func:`committing_in_parts`)
        """
        schema, named, statements = await self._planned_delete(table, keys, max_rows=max_rows)
        # each key as the caller named it under the key bound, and each statement's returned rows read, on a worker
        # thread taking turns with the loop past _STATEMENT_ON_THREAD_PARAMS values: on the loop a statement's 1,000
        # rows of 49 columns read in one stretch, 33,786 keys' rows held it 10 ms a statement (2026-11-16)
        loop = asyncio.get_running_loop() if len(named) * len(schema.pk_columns) > _STATEMENT_ON_THREAD_PARAMS else None
        callers = (
            await asyncio.to_thread(_callers_by_bound, named, keys, loop)
            if loop is not None
            else _callers_by_bound(named, keys)
        )
        found: dict[tuple[Any, ...], dict[str, Any]] = {}
        for sql, args in statements:
            with _in_parts("a bulk delete returning its rows", len(statements), conn):
                rows = await self._fetch(schema_sql.returning_rows_sql(schema, sql), *args, conn=conn)
            if len(rows) * len(schema.columns) > _STATEMENT_ON_THREAD_PARAMS:
                await asyncio.to_thread(
                    _returned_rows_emptied, schema, rows, callers, found, asyncio.get_running_loop()
                )
            else:
                _returned_rows(schema, rows, callers, found)
        _logger.debug(
            "key-led delete returning its rows",
            extra={"extra_data": {"table": table, "keys": len(named), "statements": len(statements)}},
        )
        if loop is not None:
            # the plan and the callers' keys are this call's alone: dropped as it returned, 33,786 keys' bound tuples,
            # their callers' keys and 34 statements' key arrays held the loop 1.5 ms in one turn on a 10-core Apple
            # host (2026-12-19; a CI runner's test timed 12.5 ms in one gap), so they are freed on a thread, taking
            # turns with the loop
            await asyncio.to_thread(emptied, _delete_plan_parts(named, callers, statements), loop)
        return found

    async def mark_gone(
        self,
        table: str,
        keys: Sequence[Sequence[Any]],
        *,
        epoch: int,
        scope: Any,
        max_rows: int,
        conn: Any,
    ) -> int:
        """Append a "gone" marker for each of ``keys`` of a versioned table at ``epoch``: its delete, never a
        ``DELETE``; for a stamped table (``ROW_STAMPED``), mark each key's row gone in place
        (:meth:`_mark_stamped_gone`). Each versioned marker is the key, the scope, the epoch and ``gone`` true
        (:attr:`~threetears.core.collections.schema_backed.TableSchema.gone_marker_columns`); the table's other columns
        are left out, required of a live version only (its ``CHECK``). ``max_rows`` markers a multi-row ``INSERT``
        with no conflict clause, each within the bind-parameter limit; on ``conn`` a failing statement fails the
        caller's transaction. On the L3 rail, to a hub that announced its Arrow write door (``write_arrow``), the
        markers go as a copy that appends instead (``copy_records_to_table(..., append=True)``, as :meth:`copy_many`
        appends a versioned table's versions), ``max_rows`` a request: never the ``INSERT``, whose parameters the
        hub's database driver binds a value at a time on its event loop.
        A jsonb or vector key column goes so too, as the text the hub casts, to a hub that announced
        ``write_arrow_json_vector``. A request whose Arrow is past its budget is halved (:meth:`_copy_halving`). The
        ``INSERT`` left on the rail (a hub without the door, no pyarrow, a jsonb or vector key column to a hub without
        ``write_arrow_json_vector``, one marker whose Arrow alone is past one request) is counted as a slow path
        (:data:`SLOW_GONE_STATEMENT`), with its reason; it needs no pyarrow. Handed no transaction, the markers are
        refused before anything is sent (``stamped_send``): their scopes are touched only in a ``CallerTransaction``.

        :param table: the versioned or stamped table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param keys: each key's values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param epoch: the delete's epoch
        :ptype epoch: int
        :param scope: the scope column's value of every key, when the key does not name it; None when it does (and
            always for a stamped table, which has no scope)
        :ptype scope: Any
        :param max_rows: the most markers one statement appends; at least one
        :ptype max_rows: int
        :param conn: the caller's transaction handle
        :ptype conn: Any
        :return: the markers appended (for a stamped table, the keys named)
        :rtype: int
        :raises ValueError: when no schema is registered, the table is neither versioned nor stamped, ``max_rows`` is
            under one, a key is not as wide as the table's key, or the key names no scope and none is given
        """
        schema = self._schemas.get(table)
        if schema is None or not (schema.versioned or _stamped_table(schema)):
            raise ValueError(f"mark_gone needs the schema of versioned or stamped table {table!r} registered")
        if max_rows < 1:
            raise ValueError(f"{table}: max_rows must be at least 1, got {max_rows}")
        if not keys:
            return 0
        if not schema.versioned:
            if scope is not None:
                raise ValueError(f"{table} is stamped (ROW_STAMPED): it has no scope; give none")
            return await self._mark_stamped_gone(schema, keys, epoch=epoch, max_rows=max_rows, conn=conn)
        # the markers' values bound on a thread past a few: a Python list a key, as a bulk upsert's parameters are
        columns, rows, touched = (
            await asyncio.to_thread(_gone_markers, schema, keys, scope=scope, epoch=epoch)
            if len(keys) * len(schema.pk_columns) > _STATEMENT_ON_THREAD_PARAMS
            else _gone_markers(schema, keys, scope=scope, epoch=epoch)
        )
        declined = (
            "a write outside a transaction"
            if conn is None
            else "the hub announced no arrow write door"
            if getattr(conn, "write_arrow", False) is not True
            else _gone_declines(columns, conn)
        )
        on_rail = _on_the_rail(conn if conn is not None else self._pool)

        async def inserted(piece: Sequence[Sequence[Any]], why: str) -> int:
            if on_rail:
                # the INSERT binds every marker's values as parameters, which the hub's database driver encodes a value
                # at a time on its event loop: a slower path, counted as the bulk upsert's INSERT is
                slow_path(SLOW_GONE_STATEMENT, len(piece), why)
            return await self._plain_inserts(table, columns, piece, max_rows=max_rows, conn=conn)

        # every marker carries the delete's one stamp, and each statement says so; their scopes are handed to the
        # transaction that commits them
        with stamped_send(conn, _stamp_of(schema, epoch), touched, table=table):
            if declined is not None:
                await inserted(rows, declined)
                _logger.debug("gone markers appended", extra={"extra_data": {"table": table, "keys": len(rows)}})
                return len(rows)
            cast = _text_cast(columns)
            # a jsonb or vector key column as the text the hub casts (write_arrow_json_vector)
            fields: dict[str, Any] = {"append": True, **({"text_cast": cast} if cast else {})}
            copied = [column.name for column in columns]
            for start in range(0, len(rows), max_rows):
                await self._copy_halving(
                    table,
                    copied,
                    rows[start : start + max_rows],
                    fields,
                    closed_door=lambda piece, closed: inserted(piece, closed.reason),
                    conn=conn,
                )
            _logger.debug("gone markers appended by copy", extra={"extra_data": {"table": table, "keys": len(rows)}})
            return len(rows)

    async def _mark_stamped_gone(
        self, schema: TableSchema, keys: Sequence[Sequence[Any]], *, epoch: int, max_rows: int, conn: Any
    ) -> int:
        """mark each of ``keys`` of a stamped table gone in place: one keyed ``UPDATE`` a batch of ``max_rows`` keys,
        each key's row its ``gone`` flag set and its epoch risen past its own (``GREATEST(epoch + 1, <the delete's
        stamp>)``, as a stamped upsert's), so the restore's bucket read (``epoch >= X``) hears the delete. One row a
        key, as before; a row already gone is left as it is (``NOT gone``). Never a ``DELETE``
        (:func:`_refuse_versioned_delete`).

        :param schema: the stamped table's schema
        :ptype schema: TableSchema
        :param keys: each key's values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param epoch: the delete's stamp
        :ptype epoch: int
        :param max_rows: the most keys one statement names
        :ptype max_rows: int
        :param conn: the caller's transaction handle; a failing statement fails it whole
        :ptype conn: Any
        :return: the keys named
        :rtype: int
        :raises ValueError: when a key is not as wide as the table's key, or a key column has no array type a batch
            binds it by
        """
        table = schema.name
        casts = self._gone_casts(schema)
        # the keys bound as a delete binds them and laid out a column each, on a thread past a few (as _planned_delete
        # binds them): never on the loop for a large delete
        columns = (
            await asyncio.to_thread(self._gone_key_columns, table, keys, max_rows)
            if len(keys) * len(schema.pk_columns) > _STATEMENT_ON_THREAD_PARAMS
            else self._gone_key_columns(table, keys, max_rows)
        )
        await self._update_stamped_gone(schema, columns, casts, epoch=epoch, max_rows=max_rows, conn=conn)
        _logger.debug("stamped rows marked gone", extra={"extra_data": {"table": table, "keys": len(keys)}})
        return len(keys)

    async def mark_gone_arrow(self, table: str, keys: Any, *, epoch: int, max_rows: int, conn: Any) -> int:
        """:meth:`mark_gone` of a stamped table's keys held as Arrow (``SchemaBackedCollection.delete_arrow``): each
        key column handed to the keyed ``UPDATE`` as its Arrow array, bound as one text a column in Arrow's kernels
        (``threetears.core.keyed.binding``), never a Python object a key.

        :param table: the stamped table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param keys: the keys, a column for each of the table's key columns (others are not sent)
        :ptype keys: pyarrow.Table
        :param epoch: the delete's stamp
        :ptype epoch: int
        :param max_rows: the most keys one statement names; at least one
        :ptype max_rows: int
        :param conn: the caller's transaction handle
        :ptype conn: Any
        :return: the keys named
        :rtype: int
        :raises ValueError: when no stamped schema is registered, ``max_rows`` is under one, the keys lack a key
            column, or a key column has no array type a batch binds it by
        """
        schema = self._schemas.get(table)
        if schema is None or not _stamped_table(schema):
            raise ValueError(f"mark_gone_arrow needs the schema of stamped table {table!r} registered")
        if max_rows < 1:
            raise ValueError(f"{table}: max_rows must be at least 1, got {max_rows}")
        missing = [name for name in schema.pk_columns if name not in keys.column_names]
        if missing:
            raise ValueError(f"{table}: the keys have no key column {missing[0]!r}")
        if not keys.num_rows:
            return 0
        columns = [keys.column(name).combine_chunks() for name in schema.pk_columns]
        await self._update_stamped_gone(
            schema, columns, self._gone_casts(schema), epoch=epoch, max_rows=max_rows, conn=conn
        )
        _logger.debug("stamped rows marked gone", extra={"extra_data": {"table": table, "keys": keys.num_rows}})
        return int(keys.num_rows)

    @staticmethod
    def _gone_casts(schema: TableSchema) -> list[str]:
        """each key column's SQL type, a stamped gone mark's key batch cast back to it.

        :param schema: the stamped table's schema
        :ptype schema: TableSchema
        :return: the types, in key order
        :rtype: list[str]
        :raises ValueError: when a key column has no array type a batch binds it by
        """
        casts: list[str] = []
        for name in schema.pk_columns:
            kind = schema_sql.key_array_type(schema, name)
            if kind is None:
                raise ValueError(
                    f"{schema.name}: key column {name!r} has no array type a gone mark binds a batch of keys by"
                )
            casts.append(kind.removesuffix("[]"))
        return casts

    async def _update_stamped_gone(
        self, schema: TableSchema, columns: Sequence[Any], casts: Sequence[str], *, epoch: int, max_rows: int, conn: Any
    ) -> None:
        """the keyed ``UPDATE`` marking a stamped table's keys gone: the flag set and the epoch risen past the
        delete's stamp, a row already gone left as it is, ``max_rows`` keys a statement.

        :param schema: the stamped table's schema
        :ptype schema: TableSchema
        :param columns: each key column's values (a list, or an Arrow array), in key order
        :ptype columns: Sequence[Any]
        :param casts: each key column's SQL type
        :ptype casts: Sequence[str]
        :param epoch: the delete's stamp
        :ptype epoch: int
        :param max_rows: the most keys one statement names
        :ptype max_rows: int
        :param conn: the caller's transaction handle, or None for the pool
        :ptype conn: Any
        :return: nothing
        :rtype: None
        """
        epoch_column = quote_identifier(EPOCH_COLUMN)
        gone = quote_identifier(GONE_COLUMN)
        # on the pool with no caller's connection, a request's bound one or not, each statement commits by itself.
        # More than one is sent only for more than max_rows distinct keys: a key named twice is one key of a statement
        in_parts = conn is None and len(columns[0]) > max_rows
        if in_parts:
            named = KeyBatch(tuple(schema.pk_columns), keys=list(columns), casts=tuple(casts))
            in_parts = len(binder_for(self._pool, named).distinct(named)[0]) > max_rows
        # every row carries the delete's one stamp, and each statement says so
        with (
            committing_in_parts("a bulk gone mark") if in_parts else nullcontext(),
            stamping_write(_stamp_of(schema, epoch), table=schema.name),
        ):
            await update_keyed(
                self._pool if conn is None else conn,
                schema.name,
                values={
                    GONE_COLUMN: True,
                    EPOCH_COLUMN: Fragment(f"GREATEST({epoch_column} + 1, $1::bigint)", (epoch,)),
                },
                # the table's own key, written where the statement is so the key it binds is the one read
                keys=KeyBatch(tuple(schema.pk_columns), keys=list(columns), casts=tuple(casts)),
                where=[Fragment(f"NOT {gone}")],
                batch=max_rows,
            )

    def _gone_key_columns(self, table: str, keys: Sequence[Sequence[Any]], max_rows: int) -> list[list[Any]]:
        """:meth:`_mark_stamped_gone`'s keys bound as a delete binds them (:meth:`_keys_to_delete`), one list a key
        column (a key batch is column-major); pure, for a thread.

        :param table: the table
        :ptype table: str
        :param keys: each key's values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one statement names
        :ptype max_rows: int
        :return: each key column's values, in ``keys``' order
        :rtype: list[list[Any]]
        :raises ValueError: as :meth:`_keys_to_delete`
        """
        schema, named = self._keys_to_delete(table, keys, max_rows=max_rows)
        return [list(column) for column in zip(*named, strict=True)] if named else [[] for _ in schema.pk_columns]

    async def delete_prefixes(
        self,
        table: str,
        prefixes: Sequence[Mapping[str, Any]],
        *,
        conn: Any,
        epoch: int | None = None,
        source_version: int | None = None,
    ) -> int:
        """Delete every row of a schema-registered table whose key leads with one of ``prefixes``, on ``conn``'s
        transaction, in statements whose count is the prefixes' and never the rows': nothing is read back.

        The prefixes are grouped by their columns and by every value but the last column's, and each group is one
        key-led ``DELETE`` (:func:`~threetears.core.backends.schema_sql.build_prefix_delete_sql`), its last column an
        array when that column has an array form, else one statement a prefix. A state's gone runs, ``(state,
        run_id)``, are one statement however many rows they hold.

        A versioned table's runs deleted are their run markers, stamped at the delete's epoch: a restore, the
        writers' backstop and a keys-unknown page read each one back by its key (:mod:`~threetears.core.collections
        .epoch_reads`), so nothing else marks the transaction (until 0.95 its statements were marked whole for the
        change-note ring, two statements more and a no-row delete to fire its trigger).

        **A versioned table's one empty prefix is the whole table**: its reset marker
        (:func:`~threetears.core.ddl.run_markers.table_reset_marker_sql`, ``SchemaBackedCollection.reset_table``), at the
        delete's epoch; every read then hides each version older than it. It goes alone: no other prefix beside it.

        On the L3 rail the broker runs the delete itself: the connection's ``delete_prefixes`` (the
        ``l3.tx.delete_prefixes`` request), whose commit the broker then records by the prefixes (by the whole table,
        a reset, for the empty prefix).

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param prefixes: each prefix, the key's leading columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :param conn: the caller's connection, its transaction open
        :ptype conn: Any
        :param epoch: a versioned table's delete epoch: each prefix is then ONE run marker
            (:mod:`~threetears.core.ddl.run_markers`) and nothing is deleted. Required for a versioned table, refused for
            any other
        :ptype epoch: int | None
        :param source_version: the write's version, stamped on each run marker and on a reset marker
            (``RUN_MARKER_VERSION``: a reader judging which writes count judges the marker by it); None leaves it NULL,
            as before. On the L3 rail it rides the request, for a broker that writes it
        :ptype source_version: int | None
        :return: the rows deleted; for a versioned table, the run markers written
        :rtype: int
        :raises ValueError: when no schema is registered for ``table``, or a prefix is not a leading part of the key;
            when ``epoch`` does not fit the table; when a versioned table's prefix does not name its scope column
        :raises AppendOnlyWriteError: for a stamped table, whose keys are marked gone (:meth:`mark_gone`)
        """
        schema = self._schemas.get(table)
        versioned = schema is not None and schema.versioned
        if versioned and epoch is None:
            raise UnstampedWriteError(
                f"{table} is versioned (row_versions): a whole run deleted is a run marker at the delete's epoch; "
                f"name it (epoch)"
            )
        if not versioned and epoch is not None:
            raise ValueError(f"{table}: a run marker's epoch is a versioned table's; it is not one (row_versions)")
        if _stamped_table(schema):
            # a prefix's rows deleted would leave nothing for a restore to find: a stamped table's keys are marked gone
            _refuse_versioned_delete(schema, table)
        reset = _reset_prefixes(table, prefixes, versioned=versioned)
        # a versioned table's run markers touch the scopes their prefixes name, in the transaction that commits them; a
        # reset marker names no scope (a restore reads it by its own key, table_restore.table_resets)
        touched = (
            None
            if not versioned or epoch is None or schema is None or reset
            else _prefixes_touched(schema, table, prefixes, epoch)
        )
        if self._scope_aware:
            # the broker runs it, writing the run markers for a versioned table (the request names the epoch)
            marking: dict[str, Any] = (
                {}
                if epoch is None or schema is None or schema.row_epoch is None
                else {"epoch": epoch, "scope": schema.row_epoch.scope}
            )
            if marking and source_version is not None:
                marking["source_version"] = source_version
            # a versioned table's run markers carry the delete's stamp, and the request says so
            with stamped_send(conn, _stamp_of(schema, epoch), touched, table=table):
                deleted = await conn.delete_prefixes(table, [dict(prefix) for prefix in prefixes], **marking)
            return int(deleted)
        if reset and epoch is not None:
            # the reset marker stamped with the write's version as a run marker is, so a reader judges it alike
            stamped = source_version is not None
            statements = [
                (table_reset_marker_sql(stamped=stamped), [table, epoch, *([source_version] if stamped else [])])
            ]
        elif versioned and epoch is not None:
            statements = self._run_marker_statements(table, prefixes, epoch, source_version)
        else:
            statements = self._prefix_deletes(table, prefixes)
        if not statements:
            return 0
        deleted = 0
        # a versioned table's run markers carry the delete's stamp, and their scopes go to the transaction
        with stamped_send(conn, _stamp_of(schema, epoch), touched):
            for sql, args in statements:
                deleted += parse_rowcount(await self._execute(sql, *args, conn=conn))
        _logger.debug(
            "key-prefix delete",
            extra={
                "extra_data": {
                    "table": table,
                    "prefixes": len(prefixes),
                    "statements": len(statements),
                    "rows": deleted,
                }
            },
        )
        return deleted

    def _run_marker_statements(
        self, table: str, prefixes: Sequence[Mapping[str, Any]], epoch: int, source_version: int | None = None
    ) -> list[tuple[str, list[Any]]]:
        """:meth:`delete_prefixes`' run markers of a versioned table, each prefix once, in ONE statement for every
        prefix of the same columns (:func:`~threetears.core.ddl.run_markers.run_markers_insert_sql`): one array a
        prefix column, its values bound with their columns' write forms and cast to text by the database. A call whose
        prefixes all name the same columns (a load's replaced runs) sends one statement, whatever their number.

        WHY one statement and not one ``INSERT`` a prefix: on prod (2026-12-20) a load replacing 1,400 prefixes (35
        states x 40 runs) sent 1,400 single-row INSERTs, about 4.5 ms each, 2.2-6.4 s of database time in one
        transaction, which ran past its 7 s (the serving deadline's 5 s and the reply's 2 s grace) and was abandoned.

        :param table: the versioned table
        :ptype table: str
        :param prefixes: each prefix, the key's leading columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :param epoch: the delete's epoch
        :ptype epoch: int
        :param source_version: the write's version stamped on each marker; None leaves it NULL
        :ptype source_version: int | None
        :return: one statement and its arguments a prefix shape (the prefix's columns), in first-seen order
        :rtype: list[tuple[str, list[Any]]]
        :raises ValueError: when a prefix is not a leading part of the key, names no scope column, or a key column has
            no type a marker can cast
        """
        schema = self._schemas[table]
        assert schema.row_epoch is not None  # noqa: S101 -- a versioned table's
        scope = schema.row_epoch.scope
        # function-local: the prefix's columns -> one array of values a column, the arrays the statement binds
        shapes: dict[tuple[str, ...], list[list[Any]]] = {}
        for prefix in prefixes:
            columns = tuple(schema.pk_columns[: len(prefix)])
            if not prefix or set(columns) != set(prefix):
                raise ValueError(
                    f"{table}: {dict(prefix)} is not a key prefix (the leading columns of {list(schema.pk_columns)})"
                )
            if scope not in columns:
                raise ValueError(
                    f"{table}: a run marker is found by the table's scope {scope!r}, and the prefix {dict(prefix)} "
                    f"does not name it"
                )
            arrays = shapes.setdefault(columns, [[] for _ in columns])
            for array, name in zip(arrays, columns, strict=True):
                array.append(schema_sql.normalize_write_value(schema.column(name), prefix[name]))
        stamped = source_version is not None
        statements: list[tuple[str, list[Any]]] = []
        for columns, arrays in shapes.items():
            declared = []
            for name in columns:
                kind = schema_sql.key_array_type(schema, name)
                if kind is None:
                    raise ValueError(f"{table}: key column {name!r} has no type a run marker's prefix can cast")
                declared.append(kind.removesuffix("[]"))
            # a prefix named twice is written once: the statement's DISTINCT
            statements.append(
                (
                    run_markers_insert_sql(declared, columns.index(scope), stamped=stamped),
                    [table, epoch, *arrays, *([source_version] if stamped else [])],
                )
            )
        return statements

    def _prefix_deletes(self, table: str, prefixes: Sequence[Mapping[str, Any]]) -> list[tuple[str, list[Any]]]:
        """:meth:`delete_prefixes`' statements, each with its arguments: the prefixes grouped by their columns and
        every value but the last column's, each value bound with its column's write form.

        :param table: the table
        :ptype table: str
        :param prefixes: each prefix, the key's leading columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :return: each statement and its arguments, in the prefixes' first-seen order
        :rtype: list[tuple[str, list[Any]]]
        :raises ValueError: when no schema is registered, or a prefix is not a leading part of the key
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"delete_prefixes needs the schema of {table!r} registered")
        groups: dict[tuple[tuple[str, ...], tuple[Any, ...]], list[Any]] = {}
        for prefix in prefixes:
            columns = tuple(schema.pk_columns[: len(prefix)])
            if not prefix or set(columns) != set(prefix):
                raise ValueError(
                    f"{table}: {dict(prefix)} is not a key prefix (the leading columns of {list(schema.pk_columns)})"
                )
            values = [schema_sql.normalize_write_value(schema.column(name), prefix[name]) for name in columns]
            last = groups.setdefault((columns, tuple(values[:-1])), [])
            if values[-1] not in last:
                last.append(values[-1])
        statements: list[tuple[str, list[Any]]] = []
        for (columns, lead), lasts in groups.items():
            if schema_sql.key_array_type(schema, columns[-1]) is not None:
                sql = schema_sql.build_prefix_delete_sql(schema, columns, last_as_array=True)
                statements.append((sql, [*lead, lasts]))
            else:
                sql = schema_sql.build_prefix_delete_sql(schema, columns, last_as_array=False)
                statements += [(sql, [*lead, value]) for value in lasts]
        return statements

    async def _planned_delete(
        self, table: str, keys: Sequence[Sequence[Any]], *, max_rows: int
    ) -> tuple[TableSchema, list[tuple[Any, ...]], list[tuple[str, list[Any]]]]:
        """:meth:`_delete_plan`, on a worker thread taking turns with the loop for a delete binding more than
        :data:`_STATEMENT_ON_THREAD_PARAMS` key values: on the loop, 33,786 keys of seven columns, each value bound
        and the keys grouped by a JSON text a key a key column, held it 250 ms (2026-11-16).

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param keys: each row's key values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one statement names; at least one
        :ptype max_rows: int
        :return: the schema, each key's bound values in ``keys``' order, and each statement with its arguments
        :rtype: tuple[TableSchema, list[tuple[Any, ...]], list[tuple[str, list[Any]]]]
        :raises ValueError: as :meth:`_keys_to_delete`, and when no key column has an array form
        """
        schema = self._schemas.get(table)
        _refuse_versioned_delete(schema, table)
        if schema is not None and len(keys) * len(schema.pk_columns) > _STATEMENT_ON_THREAD_PARAMS:
            return await asyncio.to_thread(
                self._delete_plan, table, keys, max_rows=max_rows, loop=asyncio.get_running_loop()
            )
        return self._delete_plan(table, keys, max_rows=max_rows)

    def _delete_plan(
        self,
        table: str,
        keys: Sequence[Sequence[Any]],
        *,
        max_rows: int,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> tuple[TableSchema, list[tuple[Any, ...]], list[tuple[str, list[Any]]]]:
        """the delete's keys checked and bound (:meth:`_keys_to_delete`) and its key-led statements
        (:func:`_key_led_deletes`); pure, for a thread (:meth:`_planned_delete`).

        :param table: the table
        :ptype table: str
        :param keys: each row's key values
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one statement names
        :ptype max_rows: int
        :param loop: the caller's event loop, handed the thread's turns (:class:`LoopTurns`); None on the loop itself
        :ptype loop: asyncio.AbstractEventLoop | None
        :return: the schema, the bound keys, and the statements with their arguments
        :rtype: tuple[TableSchema, list[tuple[Any, ...]], list[tuple[str, list[Any]]]]
        """
        turns = LoopTurns(loop) if loop is not None else None
        schema, named = self._keys_to_delete(table, keys, max_rows=max_rows, turns=turns)
        return schema, named, _key_led_deletes(schema, named, max_rows=max_rows, turns=turns)

    def _keys_to_delete(
        self, table: str, keys: Sequence[Sequence[Any]], *, max_rows: int, turns: LoopTurns | None = None
    ) -> tuple[TableSchema, list[tuple[Any, ...]]]:
        """the table's schema and ``keys`` as a delete binds them, checked.

        :param table: the table
        :ptype table: str
        :param keys: each row's key values
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one statement names
        :ptype max_rows: int
        :param turns: the binding thread's turns with the caller's loop, taken a key at a time; None to take none
        :ptype turns: LoopTurns | None
        :return: the schema, and each key's bound values in ``keys``' order
        :rtype: tuple[TableSchema, list[tuple[Any, ...]]]
        :raises ValueError: when no schema is registered, ``max_rows`` is under one, or a key is not as wide
            as the table's key
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"delete_many needs the schema of {table!r} registered")
        if max_rows < 1:
            raise ValueError(f"{table}: max_rows must be at least 1, got {max_rows}")
        key_columns = [schema.column(name) for name in schema.pk_columns]
        named: list[tuple[Any, ...]] = []
        for key in keys if turns is None else stepped(keys, turns):
            if len(key) != len(key_columns):
                raise ValueError(
                    f"{table}: a key to delete has {len(key)} values where the table's key has {len(key_columns)}"
                )
            named.append(
                tuple(
                    schema_sql.normalize_write_value(column, value)
                    for column, value in zip(key_columns, key, strict=True)
                )
            )
        return schema, named

    async def fetch_many(
        self,
        table: str,
        keys: Sequence[Sequence[Any]],
        *,
        max_rows: int,
        conn: Any = None,
    ) -> dict[tuple[Any, ...], dict[str, Any]]:
        """the rows of a schema-registered table named by whole ``keys``, each read as :meth:`fetch_one` reads it.

        ``max_rows`` keys a statement (:func:`~threetears.core.backends.schema_sql.build_whole_key_select_sql`),
        led by the key: not a statement a key. A key no row holds is left out.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param keys: each row's key values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one statement names; at least one
        :ptype max_rows: int
        :param conn: the caller's transaction handle; ``None`` uses the pool
        :ptype conn: Any
        :return: each held row, under its key as ``keys`` names it
        :rtype: dict[tuple[Any, ...], dict[str, Any]]
        :raises ValueError: when no schema is registered for ``table``, ``max_rows`` is under one, a key is not
            as wide as the table's key, or a key column has no array form
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"fetch_many needs the schema of {table!r} registered")
        if max_rows < 1:
            raise ValueError(f"{table}: max_rows must be at least 1, got {max_rows}")
        key_columns = [schema.column(name) for name in schema.pk_columns]
        # each key as the statement binds it, and as the caller named it
        named: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        for key in keys:
            if len(key) != len(key_columns):
                raise ValueError(
                    f"{table}: a key to read has {len(key)} values where the table's key has {len(key_columns)}"
                )
            bound = tuple(
                schema_sql.normalize_write_value(column, value) for column, value in zip(key_columns, key, strict=True)
            )
            named[bound] = tuple(key)
        found: dict[tuple[Any, ...], dict[str, Any]] = {}
        sql = schema_sql.build_whole_key_select_sql(schema)
        bounds = list(named)
        for start in range(0, len(bounds), max_rows):
            batch = bounds[start : start + max_rows]
            for row in await self._fetch(sql, *(list(column) for column in zip(*batch, strict=True)), conn=conn):
                read = dict(row)
                bound = tuple(schema_sql.normalize_write_value(column, read[column.name]) for column in key_columns)
                if bound in named:
                    found[named[bound]] = schema_sql.coerce_row(schema, read)
        return found

    async def fetch_led_by(
        self,
        table: str,
        values: Sequence[Any],
        *,
        columns: Sequence[str],
        max_values: int,
        conn: Any = None,
    ) -> list[dict[str, Any]]:
        """Read ``columns`` of the rows whose leading key column is one of ``values``, every statement led by the key.

        ``max_values`` values a statement, ``WHERE <lead> = ANY($1)``. A transport that cuts answers
        (:attr:`rows_per_statement`) may cut one without saying so, so an answer that reaches the
        cap is read again in halves, and a single value that alone reaches it is paged by the rest
        of its key through :func:`~threetears.core.keyset.read_keyset_pages`
        (``WHERE <lead> = $1 AND (<rest>) > (...) ORDER BY <rest> LIMIT``), which is the key's own
        order inside one hash bucket. No statement reads or sorts the whole table. A read that had
        to split or page says so once at INFO, with its statement count: the sign that
        ``max_values`` is too many for the table.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param values: the leading key column's values, each named once
        :ptype values: Sequence[Any]
        :param columns: the columns to read, the key's among them
        :ptype columns: Sequence[str]
        :param max_values: the most values one statement names; at least one
        :ptype max_values: int
        :param conn: the caller's connection; ``None`` uses the pool
        :ptype conn: Any
        :return: the rows, read-coerced
        :rtype: list[dict[str, Any]]
        :raises ValueError: when no schema is registered for ``table``, ``max_values`` is under
            one, or the transport's row cap is under two
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"fetch_led_by needs the schema of {table!r} registered")
        if max_values < 1:
            raise ValueError(f"{table}: max_values must be at least 1, got {max_values}")
        row_cap = self.rows_per_statement
        if row_cap is not None and row_cap < 2:
            raise ValueError(f"{table}: a row cap of {row_cap} leaves no room to tell a full answer from a cut one")
        lead = schema.column(schema.pk_columns[0])
        normalized = [schema_sql.normalize_write_value(lead, value) for value in values]
        sql = schema_sql.build_led_by_select_sql(schema, columns)
        read = _LedRead(
            schema=schema, sql=sql, columns=tuple(columns), row_cap=row_cap, reader=conn if conn is not None else self
        )
        rows: list[dict[str, Any]] = []
        for start in range(0, len(normalized), max_values):
            rows += await read.batch(normalized[start : start + max_values])
        if read.splits or read.paged_values:
            _logger.info(
                "key-led read split or paged to stay under the transport's row cap",
                extra={
                    "extra_data": {
                        "table": table,
                        "values": len(normalized),
                        "rows": len(rows),
                        "statements": read.statements,
                        "splits": read.splits,
                        "paged_values": read.paged_values,
                        "row_cap": row_cap,
                    }
                },
            )
        return [schema_sql.coerce_row(schema, row) for row in rows]

    async def fetch_where(
        self,
        table: str,
        where: RowFilter,
        *,
        columns: Sequence[str] | None = None,
        newest_by: str | None = None,
        limit: int | None = None,
        conn: Any = None,
    ) -> list[dict[str, Any]]:
        """the rows of ``table`` that ``where`` names, read-coerced
        (:class:`~threetears.core.backends.protocol.FilteredReadingStore`).

        In key order the read is paged as :meth:`scan` is, by the declared index the filter's equality conditions
        lead (:meth:`TableSchema.keyset_order`), under the transport's row cap (:attr:`rows_per_statement`). With ``newest_by`` it is one statement, newest first,
        a row holding no value last.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param where: the rows to read
        :ptype where: RowFilter
        :param columns: the columns each row answers; every declared column when None
        :ptype columns: Sequence[str] | None
        :param newest_by: the column to order by, newest first; key order when None
        :ptype newest_by: str | None
        :param limit: the most rows to answer; required with ``newest_by``
        :ptype limit: int | None
        :param conn: the caller's connection the read runs on; ``None`` uses the pool
        :ptype conn: Any
        :return: the rows, in the order read
        :rtype: list[dict[str, Any]]
        :raises ValueError: when the table is not registered, the filter or ``columns`` names what the store does
            not hold, ``limit`` is under one, or ``newest_by`` is given without a limit or with one past a page
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"fetch_where needs the schema of {table!r} registered")
        cap = self.rows_per_statement
        return await read_where(
            self if conn is None else conn,
            schema,
            self._schemas.get,
            where,
            spelling=PostgresSpelling,
            columns=columns,
            newest_by=newest_by,
            limit=limit,
            # a page asks one row past its size to see the next page (keyset.py), so it stays under the cap
            page_size=max((L3_RAIL_ROW_CAP if cap is None else cap) - 1, 1),
            table=table,
        )

    async def fetch_nearest(
        self,
        table: str,
        column: str,
        vector: Sequence[float],
        where: RowFilter,
        *,
        limit: int,
        distance: Distance = "cosine",
        columns: Sequence[str] | None = None,
        conn: Any = None,
    ) -> list[tuple[dict[str, Any], float]]:
        """the ``limit`` rows ``where`` names whose ``column`` is nearest ``vector``, each with its distance, nearest
        first (:class:`~threetears.core.backends.protocol.NearestReadingStore`).

        The read is :func:`~threetears.core.keyed.point.read_nearest`'s: the filter's equality conditions are its
        pins, the rest its guards, and the order is pgvector's distance alone under the limit, so an
        approximate-nearest-neighbour index of the column answers it. pgvector answers no distance (NaN) for a row
        of zeros under cosine; such a row is left out of the rows ranked.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param column: the vector column the rows are ranked by
        :ptype column: str
        :param vector: the vector the rows are nearest to, as wide as the column
        :ptype vector: Sequence[float]
        :param where: the rows to rank; it pins at least one column by a value in ``equals``
        :ptype where: RowFilter
        :param limit: the most rows to answer, at least one and at most a page of the transport
        :ptype limit: int
        :param distance: ``cosine`` or ``euclidean``
        :ptype distance: Distance
        :param columns: the columns each row answers; every declared column when None
        :ptype columns: Sequence[str] | None
        :param conn: the caller's connection whose transaction the read binds to; ``None`` uses the pool
        :ptype conn: Any
        :return: each row, read-coerced, and its distance from ``vector``
        :rtype: list[tuple[dict[str, Any], float]]
        :raises ValueError: when the table is not registered or the read is refused
            (:func:`~threetears.core.backends.row_filter.nearest_checked`)
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"fetch_nearest needs the schema of {table!r} registered")
        cap = self.rows_per_statement
        query = nearest_checked(
            schema,
            self._schemas.get,
            column,
            vector,
            where,
            limit=limit,
            distance=distance,
            most=max((L3_RAIL_ROW_CAP if cap is None else cap) - 1, 1),
        )
        names = projected(schema, columns)
        pinned = {
            name: schema_sql.normalize_write_value(schema.column(name), value)
            for name, value in where.equals.items()
            if value is not None
        }
        rest = PostgresSpelling()
        written = [f"{rest.name(name)} IS NULL" for name, value in where.equals.items() if value is None]
        written += conditions(where, schema, self._schemas.get, rest, with_equals=False)
        written.append(f"{rest.name(column)} IS NOT NULL")
        if distance == "cosine":
            # a row of zeros has no cosine distance: left out before the limit, so it never takes a nearer row's place
            written.append(f"public.vector_norm({rest.name(column)}) > 0")
        rows = await read_nearest(
            self if conn is None else conn,
            table,
            by=pinned,
            nearest=Nearest(
                column,
                schema_sql.encode_vector(query),
                operator=_NEAREST_OPERATORS[distance],
                similarity=_NEAREST_SIMILARITY,
            ),
            limit=limit,
            columns=[_as_read(schema.column(name)) for name in names],
            where=[Fragment(sql="(" + " AND ".join(written) + ")", params=rest.params)],
        )
        near: list[tuple[dict[str, Any], float]] = []
        for row in rows:
            # the helper answers one less the distance under the name asked; the distance is that again
            away = 1.0 - float(row[_NEAREST_SIMILARITY])
            if not math.isnan(away):
                near.append((schema_sql.coerce_row(schema, {name: row[name] for name in names}), away))
        return near

    async def delete_where(self, table: str, where: RowFilter | Sequence[RowFilter], *, conn: Any = None) -> int:
        """delete every row of ``table`` that ``where`` names; the rows deleted
        (:class:`~threetears.core.backends.protocol.FilterDeletingStore`).

        Each filter judges the rows as they were before the delete began: the keys of every row a filter the delete
        can change names (a membership in the table itself) are read first, a page a statement, and the other filters
        are read a page of keys at a time; the rows are deleted by key, a page a statement, so every statement is led
        by the key and bounded by a page. All of it runs in one transaction: the caller's, or one opened here.

        :param table: the table; its schema must be registered (:meth:`register_schema`)
        :ptype table: str
        :param where: the rows to delete: one filter, or several whose rows all go
        :ptype where: RowFilter | Sequence[RowFilter]
        :param conn: the caller's connection whose transaction the delete binds to; ``None`` uses one of the store's
        :ptype conn: Any
        :return: the rows deleted
        :rtype: int
        :raises ValueError: when the table is not registered, a filter is refused, or a filter holds no condition
        :raises AppendOnlyWriteError: for a versioned or stamped table, which is never deleted from
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"delete_where needs the schema of {table!r} registered")
        _refuse_versioned_delete(schema, table)
        filters = filters_to_delete(where, schema, self._schemas.get)
        if not filters:
            return 0
        if conn is not None:
            return await self._delete_named(table, schema, filters, conn)
        async with self.transaction() as own:
            return await self._delete_named(table, schema, filters, own)

    async def _delete_named(self, table: str, schema: TableSchema, filters: Sequence[RowFilter], conn: Any) -> int:
        """delete the rows ``filters`` name on ``conn`` by key, a page a statement
        (:func:`~threetears.core.backends.row_filter.delete_named`).

        :param table: the table
        :ptype table: str
        :param schema: its schema
        :ptype schema: TableSchema
        :param filters: the filters, each checked and holding a condition
        :ptype filters: Sequence[RowFilter]
        :param conn: the connection whose transaction holds the delete
        :ptype conn: Any
        :return: the rows deleted
        :rtype: int
        """
        cap = self.rows_per_statement
        page = max((L3_RAIL_ROW_CAP if cap is None else cap) - 1, 1)

        async def delete_keys(keys: list[tuple[Any, ...]]) -> int:
            _, _, statements = await self._planned_delete(table, keys, max_rows=page)
            deleted = 0
            for sql, args in statements:
                deleted += parse_rowcount(await self._execute(sql, *args, conn=conn))
            return deleted

        return await delete_named(
            self,
            table,
            schema.pk_columns,
            filters,
            conn,
            page=page,
            schema_of=self._schemas.get,
            delete_keys=delete_keys,
        )

    async def _update_fenced(
        self,
        table: str,
        row: Mapping[str, Any],
        *,
        pk: Annotated[Sequence[str], DeclaredKey],
        mutable: Sequence[str],
        cas: datetime,
        conn: Any,
    ) -> int:
        """Update one existing row only while its ``date_updated`` still equals ``cas``.

        The generic (schema-less) half of the update-only rule: 0 rows when the row
        changed OR no longer exists, never an insert.

        :param table: table name
        :ptype table: str
        :param row: the row, pk columns included
        :ptype row: Mapping[str, Any]
        :param pk: the pk column names
        :ptype pk: Sequence[str]
        :param mutable: the non-pk columns to write
        :ptype mutable: Sequence[str]
        :param cas: the ``date_updated`` value the caller read
        :ptype cas: datetime
        :param conn: optional caller-supplied connection
        :ptype conn: Any
        :return: rows affected, 0 on a fence miss or a vanished row
        :rtype: int
        """
        params: list[Any] = [row[c] for c in mutable]
        set_sql = ", ".join(f"{_quote_ident(c)} = ${i + 1}" for i, c in enumerate(mutable))
        pk_where: list[str] = []
        for c in pk:
            params.append(row[c])
            pk_where.append(f"{_quote_ident(c)} = ${len(params)}")
        params.append(cas)
        pk_where.append(f"{_quote_ident('date_updated')} = ${len(params)}")
        sql = f"UPDATE {_quote_ident(table)} SET {set_sql} WHERE {' AND '.join(pk_where)}"
        return parse_rowcount(await self._execute(sql, *params, conn=conn))

    async def _upsert_schema(
        self,
        schema: TableSchema,
        data: dict[str, Any],
        *,
        cas: datetime | None,
        conn: Any,
    ) -> int:
        """Schema-aware upsert: byte-identical to the collection's old ``save_to_store``.

        Three generated shapes, selected by the schema and by whether the caller
        read a version (a non-``None`` ``cas``):

        * ``cas_column`` set, ``on_conflict='update'`` and a non-``None`` ``cas``
          -- the fenced ``UPDATE ... WHERE pk AND <cas> = $N``, on EVERY such
          schema, ``cas_null_safe`` included. a fence value means the caller read
          the row as existing, so the write is update-only: a row deleted since
          that read (a respondent erasure, a relocation retire) affects 0 rows and
          the caller gets ``ConcurrentModificationError``. the NULL-safe upsert
          used to serve this case too, and because a missing row reaches its
          INSERT with the fence never evaluated, a save racing a delete
          re-created the row the delete had just removed.
        * ``cas_null_safe=True`` and ``cas=None`` -- ONE statement:
          ``INSERT ... ON CONFLICT (pk) DO UPDATE SET ... WHERE t.<cas> IS NOT
          DISTINCT FROM $N``. ``cas=None`` is FENCE-ELIGIBLE here, which is the
          whole point: a derived (non-random) primary key means two concurrent
          FIRST writers compute the same id, and NULL-safe equality is what lets
          the loser affect 0 rows instead of silently overwriting the winner.
        * everything else -- the unfenced ``INSERT ... ON CONFLICT`` from
          ``build_insert_sql``. Unchanged, and still what ``cas=None`` selects on
          every schema that has not opted in.

        The choice is :func:`~threetears.core.backends.schema_sql.build_upsert_statement`'s, the one rule
        every SQL store (this one and the SQLite store) writes by.
        """
        sql, params = schema_sql.build_upsert_statement(schema, data, cas)
        # the fenced UPDATE is the shape build_upsert_statement picks for a declared fence with a value read
        fenced = schema.cas_column is not None and schema.on_conflict == "update" and cas is not None
        return await self._write_noting_moves(schema, data, sql, params, fenced=fenced, conn=conn)

    async def _write_noting_moves(
        self, schema: TableSchema, data: Mapping[str, Any], sql: str, params: Sequence[Any], *, fenced: bool, conn: Any
    ) -> int:
        """run a single-row write of ``schema``'s table and return the rows it affected; when it sets a moveable
        column (``TableSchema.moveable``, :mod:`~threetears.core.ddl.tenant_moves`), return the row's move from the
        statement itself (``RETURNING``, no second read) and note it for the collection that asked for the write
        (:func:`~threetears.core.ddl.tenant_moves.note_moves`), which names the tenant the row left in its record.

        :param schema: the table's schema
        :ptype schema: TableSchema
        :param data: the row as written
        :ptype data: Mapping[str, Any]
        :param sql: the write
        :ptype sql: str
        :param params: its parameters
        :ptype params: Sequence[Any]
        :param fenced: the write is the fenced ``UPDATE``
        :ptype fenced: bool
        :param conn: the caller's connection; ``None`` uses the pool
        :ptype conn: Any
        :return: the rows affected
        :rtype: int
        """
        moving = schema_sql.moving_columns(schema, data, fenced=fenced)
        if not moving:
            return parse_rowcount(await self._execute(sql, *params, conn=conn))
        record = schema.move_record
        # each move appended to the moves table in this same statement, so a restore reads every one (tenant_moves)
        sql = (
            sql + schema_sql.moving_returning(moving)
            if record is None
            else schema_sql.with_moves_returning(sql, record, moving)
        )
        rows = await self._fetch(sql, *params, conn=conn)
        note_moves(schema.name, moves_returned(rows[0], moving) if rows else ())
        return len(rows)

    async def upsert_ordered(self, table: str, row: Mapping[str, Any], *, conn: Any = None) -> int:
        """Insert ``row``, or update the stored row only when its compare-and-swap order is older.

        :class:`~threetears.core.backends.protocol.OrderedDurableStore`'s one operation. The SQL
        is generated from the registered schema by
        :func:`~threetears.core.backends.schema_sql.build_ordered_upsert_sql`, so the table must
        have one: without it neither the key nor the mutable columns are known.

        :param table: the table, whose schema is registered
        :ptype table: str
        :param row: the row, ``l2_epoch`` / ``l2_revision`` included
        :ptype row: Mapping[str, Any]
        :param conn: optional caller-supplied connection (a transaction handle) the write binds to
        :ptype conn: Any
        :return: ``1`` when written, ``0`` when the stored order is newer or equal
        :rtype: int
        :raises ValueError: when no schema is registered for ``table``
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(f"upsert_ordered on {table!r} needs its schema registered; none is")
        data = dict(row)
        sql = schema_sql.build_ordered_upsert_sql(schema, data)
        params = schema_sql.build_insert_params(schema, data)
        with stamped_send(conn, _stamp_of(schema, data.get(EPOCH_COLUMN)), _row_touched(schema, data), table=table):
            return await self._write_noting_moves(schema, data, sql, params, fenced=False, conn=conn)

    async def delete(self, table: str, pk: KeyValues, *, conn: Any = None) -> None:
        """Delete the row whose primary key equals ``pk`` via a generated DELETE (missing is not an error).

        When a schema is registered for ``table`` the pk values are write-coerced and the
        DELETE projects the declared composite pk — byte-identical to the collection's old
        ``delete_from_store``. Otherwise a generic DELETE keyed on the ``pk`` mapping runs.
        """
        schema = self._schemas.get(table)
        if schema is None:
            _quote_ident(table)  # a name holding a quote is refused, as it always was
            await delete_keyed(self if conn is None else conn, table, by=dict(pk))
            return
        _refuse_versioned_delete(schema, table)
        coerced: list[Any] = [
            schema_sql.normalize_write_value(schema.column(name), pk[name]) for name in schema.pk_columns
        ]
        await self._execute(schema_sql.build_delete_sql(schema), *coerced, conn=conn)

    async def scan(self, table: str, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return rows matching the equality ``filters`` (all rows when empty), read in pages of a declared key.

        The table's schema must be registered (:meth:`register_schema`; a collection registers its own on
        construction): the pages are in the order of the declared index the filters lead
        (:meth:`TableSchema.keyset_order <threetears.core.collections.schema_backed.TableSchema.keyset_order>`), so
        each reads about its own rows, under the transport's row cap (:attr:`rows_per_statement`), so a scan of more
        rows than the L3 rail answers a statement reads every one. A transport that never cuts is paged at the rail's
        cap all the same: one page a statement is the same read, and never one gulp of the table.

        Why no unregistered form (2026-11-14, no-whole-reads drive): it was one ``SELECT *`` (with any ``WHERE``) over
        a table whose key the store did not know, so nothing bounded it; no caller in 3tears, the hub or reports scans
        an unregistered table through this store (the git stores answer :class:`DurableStoreCollection`'s scans).

        :raises ValueError: when ``table``'s schema is not registered, or a filter names a column it does not hold
        """
        schema = self._schemas.get(table)
        if schema is None:
            raise ValueError(
                f"SqlL3Backend.scan: {table!r} has no registered schema, so there is no key to read it by; "
                "register its TableSchema first (register_schema)"
            )
        unknown = [name for name in filters or {} if schema.get_column(name) is None]
        if unknown:
            raise ValueError(f"SqlL3Backend.scan: {table!r} has no column {unknown[0]!r} to filter on")
        cap = self.rows_per_statement
        order = schema.keyset_order(filters or {})
        # a table that declares a row epoch is read by its declared columns, never its gone flag nor a stamped table's
        # L3 restore bucket (schema_sql.build_select_column_list); the pager's table= then reads a versioned table's
        # newest live versions, a stamped one's live rows alone
        projection = schema_sql.build_select_column_list(schema) if schema.row_epoch is not None else "*"
        read = await read_keyset_pages(
            self,
            f"SELECT {projection} FROM {_quote_ident(table)}",  # noqa: S608 - a registered schema's table
            list(order),
            where=dict(filters or {}),
            # a page asks one row past its size to see the next page (keyset.py), so it stays under the cap
            page_size=max((L3_RAIL_ROW_CAP if cap is None else cap) - 1, 1),
            lead_array=schema.hashed_lead_array(order),
            table=table,
        )
        return read.rows

    # ── connection-aware execution helpers ──────────────────────────────────────────
    async def _execute(self, query: str, *params: Any, conn: Any = None) -> str:
        """Run a write on ``conn`` when supplied (transactional override), else the pool."""
        if conn is not None:
            result = await conn.execute(query, *params)
            return result if isinstance(result, str) else ""
        return await self.execute(query, *params)

    async def _fetch(self, query: str, *params: Any, conn: Any = None) -> list[dict[str, Any]]:
        """Fetch rows on ``conn`` when supplied (transactional override), else the pool."""
        if conn is not None:
            return [dict(row) for row in await conn.fetch(query, *params)]
        return await self.fetch(query, *params)

    async def _fetchrow(self, query: str, *params: Any, conn: Any = None) -> dict[str, Any] | None:
        """Fetch one row on ``conn`` when supplied (transactional override), else the pool."""
        if conn is not None:
            row = await conn.fetchrow(query, *params)
            return dict(row) if row is not None else None
        return await self.fetchrow(query, *params)

    @staticmethod
    def _where(cols: Mapping[str, Any], *, start: int) -> tuple[str, list[Any]]:
        """Build a ``col = $n AND …`` clause + ordered params from a column→value mapping."""
        parts: list[str] = []
        params: list[Any] = []
        for i, (col, val) in enumerate(cols.items(), start=start):
            parts.append(f"{_quote_ident(col)} = ${i}")
            params.append(val)
        return " AND ".join(parts), params


class _PoolTransactionCM:
    """``acquire()`` + ``conn.transaction()`` for a bare pool without a ``transaction()`` helper."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool
        self._acquire_cm: Any = None
        self._conn: Any = None
        self._tx: Any = None

    async def __aenter__(self) -> Any:
        self._acquire_cm = self._pool.acquire()
        self._conn = await self._acquire_cm.__aenter__()
        self._tx = self._conn.transaction()
        await self._tx.__aenter__()
        return self._conn

    async def __aexit__(self, *exc: Any) -> None:
        await self._tx.__aexit__(*exc)
        await self._acquire_cm.__aexit__(*exc)
