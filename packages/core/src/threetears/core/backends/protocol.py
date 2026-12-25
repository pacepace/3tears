"""L3 durable-tier backend protocols + the shared rowcount parser.

The L3 (durable) tier sits behind two abstraction levels, deliberately separated
so a non-SQL backend (e.g. a git working tree) can be a first-class L3:

- :class:`L3Backend` — the **low-level raw transport**: ``fetch`` / ``fetchrow`` /
  ``execute`` / ``execute_batch`` / ``acquire`` / ``transaction``, taking **raw SQL
  strings**. This is the ad-hoc-SQL escape hatch the ``l3_pool`` ivar advertises
  (keyset pagination, JOINs, bulk queries). It is *irreducibly SQL*; a git backend
  legitimately **does not implement it**. :class:`~...backends.nats_proxy.NatsProxyL3Backend`
  and ``SqlL3Backend`` conform.
- :class:`DurableStore` — the **high-level structured ops**: ``fetch_one`` / ``upsert``
  / ``delete`` / ``scan``, keyed by table + column dict + pk, **no SQL string**. This
  is the level the standard CRUD lifecycle uses. A SQL backend implements it by
  *generating* SQL; the git store (:class:`~threetears.core.backends.git.GitDurableStore`) implements it as file read / write /
  delete + commit. **This is the seam that makes a non-SQL durable backend possible.**

The two are independent: a backend MAY implement only :class:`DurableStore` (a git
backend), only :class:`L3Backend` (a raw-SQL pool with no structured layer), or both
(``SqlL3Backend``). The collection framework's standard CRUD path uses the structured
layer; code that needs raw SQL drops to :class:`L3Backend` explicitly.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable
from uuid import UUID
from threetears.interfaces.errors import PicklesWhole

if TYPE_CHECKING:
    from threetears.core.backends.row_filter import RowFilter
    from threetears.core.collections.schema_backed import TableSchema

__all__ = [
    "ArrowL3Reader",
    "ArrowWritePlan",
    "ArrowWritingStore",
    "L3_RAIL_ROW_CAP",
    "L3Page",
    "ManyKeyReadingStore",
    "ReturningDeletingStore",
    "LOAD_FILES_MAX_WAIT_SECONDS",
    "copy_bounds",
    "ANALYZE_AFTER_ROWS",
    "AnalyzingStore",
    "BulkDeletingStore",
    "BulkDurableStore",
    "CopyingStore",
    "DurableStore",
    "FileLoad",
    "Distance",
    "FilterDeletingStore",
    "FilteredReadingStore",
    "NearestReadingStore",
    "ArrowGoneMarkingStore",
    "GoneMarkingStore",
    "KeyLedReadingStore",
    "L3AnswerCutError",
    "L3Backend",
    "L3PoolLike",
    "L3Reader",
    "LoadAnswer",
    "LoadFile",
    "LoadOutcome",
    "LoadResult",
    "LoadingStore",
    "OrderedDurableStore",
    "PrefixDeletingStore",
    "RawL3Pool",
    "RowcountUnreadableError",
    "TransactionTooLargeError",
    "SchemaRegisteringStore",
    "TruncatingStore",
    "load_requests",
    "load_wait_seconds",
    "side_by_side_requests",
    "parse_rowcount",
]


class L3Reader(Protocol):
    """the read half of :class:`L3Backend` a whole-table copy needs: parameterized SELECTs.

    Every :class:`L3Backend` is one. The whole-table copies (:mod:`threetears.core.collections.complete_copy`)
    take this narrower seam so a test double need answer only the reads they
    make, while mypy still refuses an object that cannot run SQL at all (a :class:`DurableStore`).
    """

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        """Run a SELECT and return all rows as dicts (empty list on no rows)."""
        ...

    async def fetchrow(self, query: str, /, *params: Any) -> Any:
        """Run a SELECT and return the first row dict, or ``None``."""
        ...


@runtime_checkable
class ArrowL3Reader(Protocol):
    """an L3 that answers a SELECT's rows as one Arrow table, never one Python object a row: the rail's proxy
    (:meth:`~threetears.core.backends.nats_proxy.NatsProxyL3Backend.fetch_arrow`).

    What :func:`~threetears.core.collections.complete_copy.read_l3_arrow` and
    :func:`~threetears.core.keyset.keyset_arrow_pages` read through; a reader holding some other L3 reads dict rows.
    """

    async def fetch_arrow(self, query: str, /, *params: Any, types: Mapping[str, Any]) -> Any:
        """Run a SELECT and return its rows as one ``pyarrow.Table`` typed by ``types``."""
        ...


#: the most rows the L3 rail (the hub's broker, behind ``NatsProxyL3Backend``) answers one
#: statement. The broker cuts there and marks the reply ``truncated``; the rail's ``fetch`` and
#: ``fetch_arrow`` raise :class:`L3AnswerCutError` on such a reply, so a statement that is not paged
#: under this number fails loud rather than reading short. Every reader that might pass it pages or
#: reads in halves against this number: the one owner of it. A transport states its own cap as
#: ``rows_per_statement``, ``None`` for one that never cuts. One that states nothing -- a direct
#: asyncpg pool, which cuts nothing but does not say so -- is taken to be the rail, which costs a
#: needless split at worst and never a row.
L3_RAIL_ROW_CAP: Final = 1000


@dataclass(frozen=True)
class L3Page:
    """one keyset page as a transport that may cut it answers it: its rows, whether the transport cut them
    short of what the statement matched, and how many bytes its reply took.

    A transport answers a keyset page with ``fetch_page`` or ``fetch_arrow_page``. A broker that cuts a read's
    reply by its bytes announces the cap in every reply (``max_reply_bytes``); a cut page is still the
    statement's first rows in its order, so a keyset read takes it as a short page and steps past its last
    row, and sizes its next page's rows to the cap (:mod:`threetears.core.keyset`).

    :ivar rows: the rows: a list of dicts of its own from ``fetch_page`` (no other holder; a reader keeps them as they
        are), a ``pyarrow.Table`` from ``fetch_arrow_page``
    :ivar truncated: the transport answered fewer rows than the statement matched
    :ivar reply_bytes: the reply's size as the broker cuts it (an Arrow reply's: what its JSON would take), from
        which the next page's rows are sized; 0 when unknown (an Arrow reply that does not say), and the next page
        keeps this one's rows
    :ivar reply_cap: the bytes the broker announced it cuts a reply at; None from one that cuts at its row
        cap (an older hub), or a transport that cuts nothing, whose pages keep their row count
    """

    rows: Any
    truncated: bool
    reply_bytes: int
    reply_cap: int | None = None


class L3AnswerCutError(PicklesWhole, RuntimeError):
    """the L3 rail answered a statement with fewer rows than it matched: the broker cut the answer at its row cap
    (:data:`L3_RAIL_ROW_CAP`) and said so (``truncated``).

    A reader that reads every row a statement matches pages under the cap; one that reaches this read short and
    would act on rows it never saw (cobalt prod 2026-11-07: a scoped snapshot's diff counted 1,000 of a state's 1,986
    runs of a feed table and took the rest for gone, leaving 27 states behind L3). Raised, never retried: the same
    statement is cut the same way again.

    :ivar rows: how many rows the cut answer carried
    """

    def __init__(self, message: str, *, rows: int) -> None:
        super().__init__(message)
        self.rows = rows


#: the longest a pod waits for one ``l3.load_files`` reply, in seconds. NATS request/reply is at most
#: once: a broker that restarts mid-load loses the reply, and a wait that grew with the load (each
#: transaction's bound times the transactions) held the caller for a day. A load longer than this
#: goes as several requests of whole files (:func:`load_requests`), and a request whose wait would
#: pass it is refused, never sent with a shorter wait (the pod would stop waiting while the broker
#: kept committing). A load's URLs are presigned to outlive it
#: (:data:`~threetears.datasources.export_read.DEFAULT_PRESIGN_SECONDS` is longer), so the broker
#: never meets an expired file inside a wait the pod still keeps.
LOAD_FILES_MAX_WAIT_SECONDS: Final = 3600


@runtime_checkable
class L3Backend(Protocol):
    """Raw-SQL transport for the L3 durable tier (mirrors the asyncpg pool surface).

    Methods take **parameterized SQL strings**. This is the ad-hoc escape hatch — a
    backend that cannot run SQL (a git working tree) does not implement it and instead
    satisfies :class:`DurableStore`. ``NatsProxyL3Backend`` and ``SqlL3Backend`` conform;
    conformance is asserted via :func:`isinstance` against this ``runtime_checkable``
    protocol. Errors surface as the data layer's typed unavailable error, never silently.

    The read methods accept an optional ``customer_scope``: the broker-isolation clamp
    for customer-scoped (Class-B) reads on the ``system.platform.rbac`` carve-out
    (broker-isolation-task-01). ``NatsProxyL3Backend`` routes it to the broker; the
    ``SqlL3Backend`` wrapper forwards it to a namespace-aware transport and drops it for
    a bare asyncpg pool. ``None`` (the default) ships no scope.
    """

    async def fetch(
        self, query: str, *params: Any, namespace: str | None = None, customer_scope: UUID | None = None
    ) -> list[dict[str, Any]]:
        """Run a SELECT and return all rows as dicts (empty list on no rows)."""
        ...

    async def fetchrow(
        self, query: str, *params: Any, namespace: str | None = None, customer_scope: UUID | None = None
    ) -> dict[str, Any] | None:
        """Run a SELECT and return the first row dict, or ``None``."""
        ...

    async def fetchval(
        self, query: str, *params: Any, namespace: str | None = None, customer_scope: UUID | None = None
    ) -> Any:
        """Run a SELECT and return the first column of the first row (scalar), or ``None``."""
        ...

    async def execute(self, query: str, *params: Any, namespace: str | None = None) -> str:
        """Run an INSERT/UPDATE/DELETE; return the asyncpg-shape status tag (``"UPDATE 1"``).

        The tag is a string (not a bare int) so callers can :func:`parse_rowcount` it;
        returning an int historically crashed ``.split()`` callers in production.
        """
        ...

    async def execute_batch(
        self, queries: list[dict[str, Any]], *, namespace: str | None = None, transaction: bool = True
    ) -> list[Any]:
        """Run a batch of ``{operation, query, params}`` dicts, atomically when ``transaction``.

        Without a transaction each statement commits as it runs, so a batch of more than one statement refused part
        way raises :class:`~threetears.core.exceptions.DataLayerUnavailableError` for a conflict or a deadlock, never
        ``asyncpg.SerializationError`` or ``asyncpg.DeadlockDetectedError``: those say nothing landed, run it again. A
        batch of one statement raises the database's own error, since nothing of it landed.
        """
        ...

    def acquire(self) -> Any:
        """Return an asyncpg-Pool-style ``acquire()`` async context manager (a pooled connection)."""
        ...

    def transaction(self, namespace: str | None = None) -> Any:
        """Return a pool-level transaction async context manager (``acquire`` + ``conn.transaction``)."""
        ...


@runtime_checkable
class DurableStore(Protocol):
    """Structured, **SQL-free** durable-tier operations keyed by table + columns + pk.

    This is the seam the collection CRUD lifecycle uses and the one a non-SQL backend
    implements: a SQL backend generates SQL from the table/columns; the git store (``GitDurableStore``)
    reads/writes/deletes the entity's file in a working tree and stages it. No method
    takes or returns a SQL string. ``pk`` is a column→value mapping (single- or
    composite-pk); a row is a column→value mapping. Conformance is asserted via
    :func:`isinstance` against this ``runtime_checkable`` protocol.
    """

    async def fetch_one(self, table: str, pk: Mapping[str, Any], *, conn: Any = None) -> dict[str, Any] | None:
        """Fetch the row whose primary key equals ``pk`` (column→value), or ``None`` on miss.

        :param conn: optional backend-specific transaction handle the read binds to
            instead of the backend's own store; ``None`` uses the backend's default
            handle. A non-transactional backend ignores it.
        :ptype conn: Any
        """
        ...

    async def upsert(
        self,
        table: str,
        row: Mapping[str, Any],
        *,
        pk: Sequence[str] | None = None,
        on_conflict: str = "update",
        cas: datetime | None = None,
        conn: Any = None,
    ) -> int:
        """Insert-or-update ``row`` keyed by the ``pk`` columns; return rows affected.

        :param pk: the pk column names. Optional for a backend that already knows the pk
            for ``table`` (e.g. a schema-aware SQL backend); required otherwise.
        :ptype pk: Sequence[str] | None
        :param on_conflict: ``"update"`` (upsert), ``"ignore"`` (no-op on conflict), or
            ``"raise"`` (insert only — conflict is an error).
        :ptype on_conflict: str
        :param cas: optimistic-lock fence — the pre-modification ``date_updated`` the
            update must still match; a mismatch yields **0 rows affected** (the caller
            raises ``ConcurrentModificationError``). ``None`` for inserts. A non-``None``
            value says the caller READ the row as existing, so the write must be
            update-only: a row deleted since that read (an erasure, a retire) is a
            mismatch too, and must yield 0 rows rather than be re-inserted.
        :ptype cas: datetime | None
        :param conn: optional backend-specific transaction handle the write binds to so
            it commits atomically with the caller's other operations; ``None`` uses the
            backend's default handle. A non-transactional backend ignores it.
        :ptype conn: Any
        :return: rows affected — ``1`` on success, ``0`` on a CAS/optimistic-lock miss.
        :rtype: int
        """
        ...

    async def delete(self, table: str, pk: Mapping[str, Any], *, conn: Any = None) -> None:
        """Delete the row whose primary key equals ``pk``; a missing row is not an error.

        :param conn: optional backend-specific transaction handle the delete binds to;
            ``None`` uses the backend's default handle. A non-transactional backend
            ignores it.
        :ptype conn: Any
        """
        ...

    async def scan(self, table: str, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return every row matching the equality ``filters`` (all rows when ``None``/empty)."""
        ...


@runtime_checkable
class SchemaRegisteringStore(Protocol):
    """A durable store that takes a table's :class:`TableSchema` before the table is used.

    A schema-backed collection hands its schema to such a store when it is built: ``SqlL3Backend`` generates its
    statements from it, ``SqliteL3Backend`` also creates or checks the table in its file.
    """

    def register_schema(self, table: str, schema: TableSchema) -> None:
        """take ``schema`` as ``table``'s.

        :param table: the table's name
        :ptype table: str
        :param schema: its schema
        :ptype schema: TableSchema
        :return: nothing
        :rtype: None
        """
        ...


class RawL3Pool(Protocol):
    """a raw asyncpg-shaped pool: the surface :class:`~threetears.core.backends.sql.SqlL3Backend` wraps.

    A bare asyncpg ``Pool`` or the L3 rail's ``NatsProxyL3Backend``: parameterized SQL and pooled
    connections, none of the structured :class:`DurableStore` ops. The wrapper sends its raw-SQL
    methods here (``fetch`` / ``fetchrow`` / ``execute``, and ``fetchval`` / ``transaction`` when the
    pool has them) and takes connections from ``acquire`` for its own transactions. Parameters are
    positional-only so a pool naming its SQL parameter differently still is one.
    """

    def acquire(self) -> Any:
        """an asyncpg-Pool-style ``acquire()`` async context manager yielding a connection."""
        ...

    async def fetch(self, query: str, /, *params: Any) -> Any:
        """run a SELECT and return its rows."""
        ...

    async def fetchrow(self, query: str, /, *params: Any) -> Any:
        """run a SELECT and return its first row, or ``None``."""
        ...

    async def execute(self, query: str, /, *params: Any) -> Any:
        """run a statement and return its status tag."""
        ...


#: what a registry (:meth:`~threetears.core.collections.registry.CollectionRegistry.configure`,
#: ``register``, ``bind_table``) and a collection's ``l3_pool`` accept as L3. A :class:`DurableStore`
#: (a :class:`~threetears.core.backends.sql.SqlL3Backend`, or a non-SQL store such as the git store,
#: ``GitDurableStore``) is held unchanged; a :class:`RawL3Pool` is wrapped in a ``SqlL3Backend`` (by the
#: registry when configured, by the collection on first use when assigned directly), which gains it
#: the structured ops. An :class:`L3Backend` that is not also a ``DurableStore`` is a raw pool too.
type L3PoolLike = L3Backend | DurableStore | RawL3Pool


@runtime_checkable
class BulkDurableStore(Protocol):
    """A durable store that saves many rows of one table at once.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.save_rows`
    writes through. A store without it is written a row at a time through
    :meth:`DurableStore.upsert`; a SQL store issues multi-row upserts. No method takes SQL.
    """

    async def upsert_many(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        max_rows: int,
        max_bytes: int,
        conn: Any = None,
    ) -> int:
        """Insert-or-update every row of ``rows`` in ``table``; return how many were written.

        :param rows: the rows, each keyed by column, every row supplying the same columns
        :ptype rows: Sequence[Mapping[str, Any]]
        :param max_rows: the most rows one write may carry (a statement's share of a timeout)
        :ptype max_rows: int
        :param max_bytes: the most bytes one write's whole request may come to (a message's share
            of a bus)
        :ptype max_bytes: int
        :param conn: the caller's transaction handle the writes bind to; ``None`` uses the
            backend's own. A failing write fails that transaction whole
        :ptype conn: Any
        :return: rows written
        :rtype: int
        """
        ...


@runtime_checkable
class CopyingStore(Protocol):
    """A durable store that bulk-loads new rows of one table with ``COPY``, insert-only.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.save_rows`
    writes through when asked to copy. A store without it is written a row at a time through
    :meth:`DurableStore.upsert` with ``on_conflict="raise"``. No method takes SQL.
    """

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
        """Insert every row of ``rows`` into ``table``; a key already held fails the write.

        :param rows: the rows, each keyed by column, every row supplying the same columns
        :ptype rows: Sequence[Mapping[str, Any]]
        :param max_rows: the most rows one copy may carry
        :ptype max_rows: int
        :param max_bytes: the most bytes one copy's whole request may come to (a message's share of
            a bus)
        :ptype max_bytes: int
        :param conn: the caller's transaction handle the copies bind to. A failing copy fails that
            transaction whole
        :ptype conn: Any
        :param append: the rows are a versioned table's new versions (``TableSchema.versioned``): copied alike, but
            noted a row each as the upsert they replace was, never as a bulk copy's one whole-table note
        :ptype append: bool
        :return: rows written
        :rtype: int
        """
        ...


@dataclass(frozen=True, slots=True)
class ArrowWritePlan:
    """how one Arrow table's rows are written through a store's Arrow write door (:class:`ArrowWritingStore`), decided
    from the table's schema and the rows' column types before any row is read.

    :ivar kind: ``"upsert"``, ``"copy"`` (new rows, insert-only), ``"delete"`` (the rows are keys) or ``"append"`` (a
        versioned table's new versions or "gone" markers, inserted with no conflict clause and noted a row each)
    :ivar columns: each column the request carries, in order: its name, the rows' column it is read from (None: every
        value null, a nullable column the rows leave out) and the Arrow type it is carried as (None with no column)
    :ivar conflict_columns: an upsert's conflict target, the table's primary key; empty for a copy or a delete
    :ivar update_columns: the columns an upsert's ``DO UPDATE`` sets (the bulk upsert's ``SET`` list); empty for
        ``DO NOTHING``, a copy or a delete
    :ivar sort_by: the columns the rows are ordered by before they are sent (a copy's key); empty keeps their order
    :ivar text_cast: the jsonb and vector columns sent, each with its type tag (``"jsonb"``, ``"vector"``): each an
        Arrow ``string`` holding the text today's ``INSERT`` binds, cast by the hub (``write_arrow_json_vector``)
    """

    kind: Literal["upsert", "copy", "delete", "append"]
    columns: tuple[tuple[str, str | None, Any], ...]
    conflict_columns: tuple[str, ...] = ()
    update_columns: tuple[str, ...] = ()
    sort_by: tuple[str, ...] = ()
    text_cast: tuple[tuple[str, str], ...] = ()


@runtime_checkable
class ArrowWritingStore(Protocol):
    """A durable store that writes an Arrow table's rows as they are, the rows never Python values a row.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.save_arrow` and
    :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.delete_arrow` write through. A store may
    have it and still decline a write (:meth:`arrow_write_plan` answers None): its connection has no Arrow door, or a
    column is of a type the door does not carry. The collection then writes the rows as Python values. No method takes
    SQL.
    """

    def arrow_write_plan(
        self,
        table: str,
        columns: Sequence[str],
        types: Sequence[Any],
        *,
        kind: Literal["upsert", "copy", "delete", "gone"],
        conn: Any,
    ) -> ArrowWritePlan | None:
        """how rows of these columns are written to ``table`` on ``conn``; None when this store cannot write them so.

        :param table: the table; its schema must be registered
        :ptype table: str
        :param columns: the rows' columns
        :ptype columns: Sequence[str]
        :param types: each column's Arrow type, in the order of ``columns``
        :ptype types: Sequence[pyarrow.DataType]
        :param kind: an upsert, a copy of new rows, a delete of keys, or a versioned table's "gone" markers
        :ptype kind: Literal["upsert", "copy", "delete", "gone"]
        :param conn: the caller's connection, its transaction open
        :ptype conn: Any
        :return: the plan, or None
        :rtype: ArrowWritePlan | None
        """
        ...

    def counts_slow_write(self, table: str, columns: Sequence[str], *, copy: bool, conn: Any) -> bool:
        """whether rows of these columns written as Python values on ``conn`` (the bulk upsert, or with ``copy`` the
        bulk copy) take a slow path the write counts itself, so a caller falling back to it counts none of its own.

        :param table: the table; its schema must be registered
        :ptype table: str
        :param columns: the rows' columns
        :ptype columns: Sequence[str]
        :param copy: the rows go as a copy, not an upsert
        :ptype copy: bool
        :param conn: the caller's connection, its transaction open
        :ptype conn: Any
        :return: whether it does
        :rtype: bool
        """
        ...

    async def write_arrow(
        self, table: str, rows: Any, plan: ArrowWritePlan, *, conn: Any, max_rows: int | None = None
    ) -> int:
        """write ``rows`` to ``table`` as ``plan`` says, on the caller's transaction; a failing write fails it.

        :param table: the table
        :ptype table: str
        :param rows: the rows, of the columns and types the plan was made for
        :ptype rows: pyarrow.Table
        :param plan: :meth:`arrow_write_plan`'s answer for them
        :ptype plan: ArrowWritePlan
        :param conn: the caller's connection
        :ptype conn: Any
        :param max_rows: the most rows one statement writes; None for no bound but the request's bytes
        :ptype max_rows: int | None
        :return: the rows the database counted: inserted, upserted or deleted
        :rtype: int
        """
        ...


@runtime_checkable
class TruncatingStore(Protocol):
    """A durable store that empties one table at once, outside any transaction.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.truncate`
    empties through. ``TRUNCATE`` leaves no row behind to tombstone, where deleting every row
    leaves one per row; it is not transactional and runs alone. No method takes SQL.
    """

    async def truncate(self, table: str, *, reason: str | None = None) -> None:
        """Remove every row of ``table``; an empty table is not an error.

        :param table: the table
        :ptype table: str
        :param reason: ``"reset"`` for an operator's reset, which the epoch a broker records for it names
        :ptype reason: str | None
        :return: nothing
        :rtype: None
        """
        ...


@dataclass(frozen=True)
class LoadFile:
    """One file a table is loaded from: where to fetch it, and how many rows it holds.

    The url is one the loader fetches as it is, with no credential of its own: a presigned GET of a
    warehouse export's parquet file
    (:func:`~threetears.datasources.partitioned_export.presigned_counted_partition`). The row count is the
    export's own count of the file, which the loader holds the file to.

    Which URLs a loader fetches is :class:`LoadingStore`'s contract: on the L3 rail only an
    ``https`` URL of a file of the caller's own recorded export, and it must stay valid for the
    load's whole wait (:data:`LOAD_FILES_MAX_WAIT_SECONDS`).

    :ivar url: the file's URL
    :ivar rows: the rows the file holds
    """

    url: str
    rows: int

    def __post_init__(self) -> None:
        """refuse a file with no URL or a row count that is not a count.

        :return: nothing
        :rtype: None
        :raises ValueError: when ``url`` is empty or ``rows`` is not a non-negative int
        """
        if not self.url:
            raise ValueError("a LoadFile needs a url")
        if isinstance(self.rows, bool) or not isinstance(self.rows, int) or self.rows < 0:
            raise ValueError(f"a LoadFile's rows must be a non-negative int, got {self.rows!r}")


def _file_transactions(file: LoadFile, rows_per_transaction: int) -> int:
    """the transactions one file of a load commits: its rows over ``rows_per_transaction``, rounded
    up, and one for a file with no rows, which is still fetched.

    :param file: the file
    :ptype file: LoadFile
    :param rows_per_transaction: rows per committed transaction; at least one
    :ptype rows_per_transaction: int
    :return: the transactions
    :rtype: int
    """
    return max(1, math.ceil(file.rows / rows_per_transaction))


def _check_load_bounds(rows_per_transaction: int, timeout_ms: int) -> None:
    """refuse a load's bounds under one.

    :param rows_per_transaction: rows per committed transaction
    :ptype rows_per_transaction: int
    :param timeout_ms: the bound on each transaction, in milliseconds
    :ptype timeout_ms: int
    :return: nothing
    :rtype: None
    :raises ValueError: when either is under one
    """
    if rows_per_transaction < 1:
        raise ValueError(f"rows_per_transaction must be at least 1, got {rows_per_transaction}")
    if timeout_ms < 1:
        raise ValueError(f"timeout_ms must be at least 1, got {timeout_ms}")


def load_wait_seconds(files: Sequence[LoadFile], *, rows_per_transaction: int, timeout_ms: int) -> float:
    """how long one ``l3.load_files`` request of ``files`` waits for its reply, in seconds.

    The broker bounds each transaction by ``timeout_ms``, so the load can take ``timeout_ms`` for
    each transaction its files commit (:func:`load_requests` counts them), plus the two seconds'
    grace every L3 request has.

    :param files: the request's files
    :ptype files: Sequence[LoadFile]
    :param rows_per_transaction: rows per committed transaction; at least one
    :ptype rows_per_transaction: int
    :param timeout_ms: the bound on each transaction, in milliseconds; at least one
    :ptype timeout_ms: int
    :return: the wait
    :rtype: float
    :raises ValueError: when ``rows_per_transaction`` or ``timeout_ms`` is under one
    """
    _check_load_bounds(rows_per_transaction, timeout_ms)
    transactions = sum(_file_transactions(file, rows_per_transaction) for file in files)
    return max(1, transactions) * timeout_ms / 1000 + 2


def load_requests(files: Sequence[LoadFile], *, rows_per_transaction: int, timeout_ms: int) -> list[list[LoadFile]]:
    """``files`` cut into the fewest ``l3.load_files`` requests whose waits fit the cap, in order.

    Whole files only, so no file's transactions span two requests; each request takes the next
    files while its :func:`load_wait_seconds` stays within :data:`LOAD_FILES_MAX_WAIT_SECONDS`.

    :param files: the load's files, in order
    :ptype files: Sequence[LoadFile]
    :param rows_per_transaction: rows per committed transaction; at least one
    :ptype rows_per_transaction: int
    :param timeout_ms: the bound on each transaction, in milliseconds; at least one
    :ptype timeout_ms: int
    :return: each request's files, in order; none for no files
    :rtype: list[list[LoadFile]]
    :raises ValueError: when a bound is under one, or one file alone needs a longer wait than the
        cap (fewer rows a file, or a tighter ``timeout_ms``, fits it)
    """
    _check_load_bounds(rows_per_transaction, timeout_ms)
    most = math.floor((LOAD_FILES_MAX_WAIT_SECONDS - 2) * 1000 / timeout_ms)
    requests: list[list[LoadFile]] = []
    held = 0
    for index, file in enumerate(files):
        needed = _file_transactions(file, rows_per_transaction)
        if needed > most:
            raise ValueError(
                f"file {index} of the load holds {file.rows} rows: {needed} transactions of {rows_per_transaction} "
                f"rows at {timeout_ms} ms each, past the {LOAD_FILES_MAX_WAIT_SECONDS} s a pod waits for one "
                f"l3.load_files reply; export smaller files or bound each transaction tighter"
            )
        if not requests or held + needed > most:
            requests.append([])
            held = 0
        requests[-1].append(file)
        held += needed
    return requests


def side_by_side_requests(requests: Sequence[Sequence[LoadFile]], connections: int) -> list[list[LoadFile]]:
    """:func:`load_requests`' requests cut further, so a load can run over ``connections`` connections at once.

    The broker copies one request's files one after another on one connection, so a load sent as one request runs
    at one connection's rate. Each request is cut into contiguous runs of whole files, each of about the load's rows
    over ``connections``; a run never crosses a request's bounds, so each fits its wait as its request did. No file is
    cut and no run is empty: a file larger than a run's share is a run of its own.

    :param requests: the load's requests, as :func:`load_requests` cut them
    :ptype requests: Sequence[Sequence[LoadFile]]
    :param connections: the most requests the load runs at once; at least one
    :ptype connections: int
    :return: the requests, in the files' order
    :rtype: list[list[LoadFile]]
    :raises ValueError: when ``connections`` is under one
    """
    if connections < 1:
        raise ValueError(f"a load runs over at least one connection, not {connections} connections")
    total = sum(file.rows for request in requests for file in request)
    target = max(1, math.ceil(total / connections))
    cut: list[list[LoadFile]] = []
    for request in requests:
        run: list[LoadFile] = []
        held = 0
        for file in request:
            if run and held + file.rows > target:
                cut.append(run)
                run, held = [], 0
            run.append(file)
            held += file.rows
        if run:
            cut.append(run)
    return cut


@dataclass(frozen=True)
class FileLoad:
    """How many rows one file of a load wrote.

    :ivar index: the file's position in the files the load was given
    :ivar rows_loaded: the rows written from it
    """

    index: int
    rows_loaded: int


@dataclass(frozen=True)
class LoadResult:
    """What a load from files wrote: every row, and each file's share.

    :ivar row_count: the rows written, every file's together
    :ivar files: each file's rows, in the order the files were given
    """

    row_count: int
    files: tuple[FileLoad, ...]


@dataclass(frozen=True)
class LoadOutcome:
    """Exactly what of a stopped load request is in the table, what is not, and what is unknown: the broker's one cut.

    A load runs its files in order, in transactions, and stops at the first failure: consecutive whole files whose rows
    fit one transaction share it, and a larger file is alone, its rows in key order in transactions. So files
    ``0 .. whole_files - 1`` landed whole; of ``stopped_file``, its first ``stopped_file_rows`` rows landed, the next
    ``rows_in_doubt`` were in the one transaction whose COMMIT was sent and failed (in the table or not, unknown), and
    the rest did not; from ``not_started_from`` on, no file was begun. When that transaction held several whole files,
    ``stopped_file`` is the first of them and ``rows_in_doubt`` counts all their rows, up to ``not_started_from``. Only
    ``rows_in_doubt`` is unknown.

    The hub's ``L3LoadOutcome``, field for field: its stopped load's reply carries it (``outcome``), and its epoch record
    beside the unconfirmed file (``EpochChange.unconfirmed_outcome``). Both are added fields: a reply or record without
    it is read as before, its outcome unknown (2026-12-03: a load that stopped with 0 rows
    committed was read back from L3 by key on every replica, or by the writer, as if any row might have landed).

    :ivar rows_committed: rows known in the table, every file's
    :ivar whole_files: the leading files that landed whole
    :ivar stopped_file: the file the load stopped in, begun and not landed whole; None when it stopped before one
    :ivar stopped_file_rows: of ``stopped_file``, its leading rows in key order known in the table
    :ivar rows_in_doubt: the rows of the transaction whose COMMIT failed, from ``stopped_file`` on: unknown
    :ivar not_started_from: the first file never begun
    """

    rows_committed: int
    whole_files: int
    stopped_file: int | None
    stopped_file_rows: int
    rows_in_doubt: int
    not_started_from: int

    @property
    def nothing_landed(self) -> bool:
        """whether the request is KNOWN to have left no row in the table: none committed and no COMMIT in doubt.

        :return: whether nothing landed
        :rtype: bool
        """
        return self.rows_committed == 0 and self.rows_in_doubt == 0

    @classmethod
    def from_wire(cls, value: object) -> LoadOutcome | None:
        """the outcome a reply or a record carries, read defensively: None (the outcome unknown, today's reading) for
        a field absent, or one that is not a mapping of counts as the hub writes it. Never raises: an outcome the
        reader cannot trust is read as no outcome, so the request is treated as if any row might have landed.

        :param value: the field as decoded from JSON, or None
        :ptype value: object
        :return: the outcome, or None when it is absent or malformed
        :rtype: LoadOutcome | None
        """
        if not isinstance(value, Mapping):
            return None

        def count(name: str) -> int | None:
            field = value.get(name)
            if isinstance(field, bool) or not isinstance(field, int) or field < 0:
                return None
            return field

        counts = {
            name: count(name)
            for name in ("rows_committed", "whole_files", "stopped_file_rows", "rows_in_doubt", "not_started_from")
        }
        stopped = value.get("stopped_file")
        if stopped is not None and count("stopped_file") is None:
            return None
        if any(field is None for field in counts.values()):
            return None
        return cls(
            rows_committed=counts["rows_committed"] or 0,
            whole_files=counts["whole_files"] or 0,
            stopped_file=stopped,
            stopped_file_rows=counts["stopped_file_rows"] or 0,
            rows_in_doubt=counts["rows_in_doubt"] or 0,
            not_started_from=counts["not_started_from"] or 0,
        )

    def to_wire(self) -> dict[str, int | None]:
        """the outcome as a record or a reply names it (the hub's ``L3LoadOutcome`` dump).

        :return: field -> its count
        :rtype: dict[str, int | None]
        """
        return {
            "rows_committed": self.rows_committed,
            "whole_files": self.whole_files,
            "stopped_file": self.stopped_file,
            "stopped_file_rows": self.stopped_file_rows,
            "rows_in_doubt": self.rows_in_doubt,
            "not_started_from": self.not_started_from,
        }


@dataclass(frozen=True)
class LoadAnswer:
    """The broker's answer to one ``l3.load_files`` request, success or failure, as a pod collects it
    (``broker_generation.collecting_load_answers``).

    :ivar rows: the rows the answer says the broker committed, every file's
    :ivar files: each file's committed rows, in request order; None when the answer named none (a refusal before any
        file, or a broker before per-file counts)
    :ivar outcome: exactly what landed, what did not and what is unknown, for a stopped load whose broker names it;
        None when it names none (the outcome unknown: any row may have landed)
    """

    rows: int
    files: tuple[int, ...] | None = None
    outcome: LoadOutcome | None = None

    @property
    def nothing_landed(self) -> bool:
        """whether the answer says, beyond doubt, that the request left no row in the table.

        :return: whether nothing landed
        :rtype: bool
        """
        return self.outcome is not None and self.outcome.nothing_landed and self.rows == 0


#: the rows a reload (``SchemaBackedCollection.load_files(reload=True)``) writes to a table from which the table is
#: analysed after it (:class:`AnalyzingStore`); a smaller reload, any other load and ordinary writes are left to the
#: database's auto-analyze, which keeps up with them. The hub's broker asks the same of its loads
ANALYZE_AFTER_ROWS: Final = 10_000


def copy_bounds(conn: Any, rows: int) -> tuple[int | None, int | None]:
    """the row and byte bounds of one copy of ``rows`` rows on ``conn``, when its caller names neither.

    - The L3 rail, its hub's cap announced (``copy_budget_bytes``): bytes alone cut it, each request sized to
      that cap, so a reload is a few requests, not one a thousand rows.
    - A connection that streams a copy (no ``copy_request_bytes``: asyncpg's own): one ``COPY`` of every row,
      which is what the database's bulk path costs; cut, it cost two and a half times that on YugabyteDB.
    - The rail of a hub that announces no cap: None, None, so the caller's fixed batches stand.

    :param conn: the connection the copy goes to
    :ptype conn: Any
    :param rows: the rows copied
    :ptype rows: int
    :return: the most rows and the most bytes one copy carries, each None where the caller's default stands
    :rtype: tuple[int | None, int | None]
    """
    budget = getattr(conn, "copy_budget_bytes", None)
    announced = budget() if callable(budget) else None
    if isinstance(announced, int) and not isinstance(announced, bool) and announced > 0:
        return max(rows, 1), announced
    if not callable(getattr(conn, "copy_request_bytes", None)):
        return max(rows, 1), None
    return None, None


@runtime_checkable
class AnalyzingStore(Protocol):
    """A durable store that refreshes a table's planner statistics after a reload.

    A reload truncates a table and loads it again; the truncate leaves the planner no row count until the
    table is analysed, and YugabyteDB plans its reads blind meanwhile (a state's rows of some geographies:
    a primary-key scan and a sort, 157 ms against 0.4 ms once analysed). On the L3 rail the broker analyses
    a loaded table itself, once its loads settle; a direct store does it when asked, after the load's last
    request.
    """

    async def analyze(self, table: str) -> None:
        """refresh ``table``'s planner statistics, where this store is the one to; nothing where it is not.

        :param table: the table
        :ptype table: str
        :return: nothing
        :rtype: None
        """
        ...


@runtime_checkable
class LoadingStore(Protocol):
    """A durable store that loads one table from files, outside any transaction of the caller's.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.load_files`
    loads through. The store fetches each file itself and copies its rows in, committing every
    ``rows_per_transaction`` rows: on the L3 rail the broker does both (the ``l3.load_files``
    request), so the rows never cross the bus. No method takes SQL.

    **Which URLs are fetched.** The broker fetches with the hub's network position on a pod's word,
    so a URL a pod chose freely would make the hub a proxy for any request (SSRF: an internal
    service, the cloud metadata endpoint, another pod's export). The broker therefore fetches only
    a presigned ``https`` URL (no user info, no port but 443, no fragment) on an S3 host of the
    caller's datasource's export bucket, whose key lies under the prefix of an export the hub
    recorded running for that caller; it follows no redirect, and refuses the whole request,
    before fetching anything, when any URL is not one. The hub enforces it
    (``aibots.hub.broker.export_files`` in bluelabsio/14-eng-ai-bot). A direct pool's load
    (:meth:`~threetears.core.backends.sql.SqlL3Backend.load_files`) runs in a process that already
    holds the database's credentials and admits more: ``https``, ``http`` on this machine (a local
    MinIO) and ``file://`` (a :class:`~threetears.object_store.FilesystemObjectStore`'s presign).

    **How long.** A pod waits for one request at most :data:`LOAD_FILES_MAX_WAIT_SECONDS`
    (:func:`load_wait_seconds`: ``timeout_ms`` for each transaction its files need), and a request
    that would wait longer is refused before it is sent. A longer load is sent as several requests
    of whole files, in order (:func:`load_requests`), as
    :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.load_files` does; its
    URLs are presigned just before the call, valid for longer than one request's wait.
    """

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
        """Insert every row of ``files`` into ``table``, insert-only; a key already held fails the load.

        :param table: the table
        :ptype table: str
        :param files: the parquet files, each holding the columns ``columns`` names
        :ptype files: Sequence[LoadFile]
        :param columns: the table's columns each file supplies
        :ptype columns: Sequence[str]
        :param constants: column -> the value every row takes for it, for a column no file holds
            (a part's own key, a load's stamp)
        :ptype constants: Mapping[str, Any]
        :param rows_per_transaction: the most rows one committed transaction writes; at least one
        :ptype rows_per_transaction: int
        :param timeout_ms: the most time one transaction may take, in milliseconds
        :ptype timeout_ms: int
        :param key_prefixes: the key prefixes the load's rows fall in, which the epoch a broker records for it names
        :ptype key_prefixes: Sequence[Mapping[str, Any]] | None
        :param lane: the ``ScopeEpochs`` writer lane the load writes in, whose marks its scope touch names; None for
            the default lane (a caller names it only under a lane, so a store before it is called as ever)
        :ptype lane: str | None
        :param write_version: the lane's write in progress; given with ``lane``
        :ptype write_version: int | None
        :return: the rows written, every file's and each file's
        :rtype: LoadResult
        :raises DataLayerUnavailableError: when the database refuses one of the load's transactions with a conflict or a
            deadlock: those before it stay committed, so never the error that asks for the load to be run again
        """
        ...


@runtime_checkable
class ManyKeyReadingStore(Protocol):
    """A durable store that reads many rows of one table by whole key at once.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.delete_rows` reads the rows
    it deletes through, when the collection's messages carry columns of each. A store without it is asked a key at
    a time through :meth:`DurableStore.fetch_one`.
    """

    async def fetch_many(
        self,
        table: str,
        keys: Sequence[Sequence[Any]],
        *,
        max_rows: int,
        conn: Any = None,
    ) -> dict[tuple[Any, ...], dict[str, Any]]:
        """Read every row of ``table`` whose primary key is one of ``keys``, each as ``fetch_one`` reads it.

        :param table: the table
        :ptype table: str
        :param keys: each row's key values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one read may name
        :ptype max_rows: int
        :param conn: the caller's transaction handle; ``None`` uses the backend's own
        :ptype conn: Any
        :return: each held row under its key as ``keys`` names it; a key no row holds left out
        :rtype: dict[tuple[Any, ...], dict[str, Any]]
        """
        ...


@runtime_checkable
class ReturningDeletingStore(Protocol):
    """A durable store that deletes many rows of one table by key and returns the rows it deleted.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.delete_rows` deletes
    through when the collection's messages carry columns of each row: one statement a batch reads and deletes,
    where a read then a delete took two.
    """

    async def delete_many_returning(
        self,
        table: str,
        keys: Sequence[Sequence[Any]],
        *,
        max_rows: int,
        conn: Any = None,
    ) -> dict[tuple[Any, ...], dict[str, Any]]:
        """Delete every row of ``table`` whose primary key is one of ``keys``, returning each as ``fetch_one`` reads it.

        :param table: the table
        :ptype table: str
        :param keys: each row's key values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one statement may name
        :ptype max_rows: int
        :param conn: the caller's transaction handle; ``None`` uses the backend's own
        :ptype conn: Any
        :return: each deleted row under its key as ``keys`` names it; a key no row held left out
        :rtype: dict[tuple[Any, ...], dict[str, Any]]
        """
        ...


@runtime_checkable
class BulkDeletingStore(Protocol):
    """A durable store that deletes many rows of one table at once.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.delete_rows`
    deletes through. A store without it is asked a key at a time through :meth:`DurableStore.delete`;
    a SQL store issues multi-row deletes. No method takes SQL.
    """

    async def delete_many(
        self,
        table: str,
        keys: Sequence[Sequence[Any]],
        *,
        max_rows: int,
        conn: Any = None,
    ) -> int:
        """Delete every row of ``table`` whose primary key is one of ``keys``; return how many keys were named.

        :param table: the table
        :ptype table: str
        :param keys: each row's key values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param max_rows: the most keys one write may name
        :ptype max_rows: int
        :param conn: the caller's transaction handle the deletes bind to; ``None`` uses the
            backend's own. A failing delete fails that transaction whole
        :ptype conn: Any
        :return: keys named (a key no row holds is not an error)
        :rtype: int
        """
        ...


@runtime_checkable
class PrefixDeletingStore(Protocol):
    """A durable store that deletes every row of some primary-key prefixes of one table, on the caller's transaction,
    in statements whose count does not grow with the rows the prefixes hold.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.delete_prefixes` deletes
    through. No row is read back: the change it makes is recorded by its prefixes (a whole-table change narrowed to
    them), never key by key. No method takes SQL.
    """

    async def delete_prefixes(
        self,
        table: str,
        prefixes: Sequence[Mapping[str, Any]],
        *,
        conn: Any,
        epoch: int | None = None,
        source_version: int | None = None,
    ) -> int:
        """Delete every row of ``table`` whose key leads with one of ``prefixes``; return how many rows went. A
        versioned table (``TableSchema.versioned``) is never deleted from: each prefix is ONE run marker at ``epoch``
        (:mod:`~threetears.core.ddl.run_markers`), and the count returned is the markers written; its one empty prefix,
        alone, is the whole table, its reset marker (``SchemaBackedCollection.reset_table``).

        :param table: the table; its schema registered with the store
        :ptype table: str
        :param prefixes: each prefix, the key's leading columns and their values, already checked to lead the key
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :param conn: the caller's transaction handle the delete binds to; a failing delete fails it whole
        :ptype conn: Any
        :param epoch: a versioned table's delete epoch, required for one and refused for any other table
        :ptype epoch: int | None
        :param source_version: the write's version, stamped on each run marker and on a reset marker; None leaves it
            NULL (an older writer's)
        :ptype source_version: int | None
        :return: the rows deleted, or the run markers written
        :rtype: int
        """
        ...


@runtime_checkable
class GoneMarkingStore(Protocol):
    """A durable store that deletes keys of a versioned table (``TableSchema.versioned``) by appending a "gone" marker
    a key at the delete's epoch, on the caller's transaction: the seam
    :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.delete_rows` deletes a versioned table's
    keys through. No method takes SQL.
    """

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
        """Append a "gone" marker for each of ``keys`` at ``epoch``; return how many were appended.

        :param table: the versioned table; its schema registered with the store
        :ptype table: str
        :param keys: each key's values, in the schema's key order
        :ptype keys: Sequence[Sequence[Any]]
        :param epoch: the delete's epoch
        :ptype epoch: int
        :param scope: the scope column's value of every key, when the key does not name it; None when it does
        :ptype scope: Any
        :param max_rows: the most markers one statement appends
        :ptype max_rows: int
        :param conn: the caller's transaction handle; a failing append fails it whole
        :ptype conn: Any
        :return: the markers appended
        :rtype: int
        """
        ...


@runtime_checkable
class ArrowGoneMarkingStore(Protocol):
    """A durable store that marks a stamped table's (``ROW_STAMPED``) keys gone in place from Arrow key columns, on the
    caller's transaction: the seam
    :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.delete_arrow` deletes a stamped table's
    keys through, the keys never a Python object each. No method takes SQL.
    """

    async def mark_gone_arrow(self, table: str, keys: Any, *, epoch: int, max_rows: int, conn: Any) -> int:
        """Mark each key's row of the stamped ``table`` gone at ``epoch``; return how many keys were named.

        :param table: the stamped table; its schema registered with the store
        :ptype table: str
        :param keys: the keys, a column for each of the table's key columns (others are not sent)
        :ptype keys: pyarrow.Table
        :param epoch: the delete's stamp
        :ptype epoch: int
        :param max_rows: the most keys one statement names
        :ptype max_rows: int
        :param conn: the caller's transaction handle; a failing statement fails it whole
        :ptype conn: Any
        :return: the keys named
        :rtype: int
        """
        ...


@runtime_checkable
class KeyLedReadingStore(Protocol):
    """A durable store that reads the rows many leading-key values hold, every statement led by the key.

    The seam :meth:`~threetears.core.collections.schema_backed.SchemaBackedCollection.read_rows_led_by`
    reads through. A store without it is scanned a value at a time through :meth:`DurableStore.scan`.
    No method takes SQL.
    """

    async def fetch_led_by(
        self,
        table: str,
        values: Sequence[Any],
        *,
        columns: Sequence[str],
        max_values: int,
        conn: Any = None,
    ) -> list[dict[str, Any]]:
        """Read ``columns`` of every row of ``table`` whose leading key column is one of ``values``.

        Each statement is led by the key and names at most ``max_values`` values. The store knows
        how many rows its transport answers a statement (:data:`L3_RAIL_ROW_CAP` on the rail) and
        reads so that a cut loses no row: an answer that reaches the cap is read again in halves,
        and one value holding that many rows is paged by the rest of its key.

        :param table: the table
        :ptype table: str
        :param values: the leading key column's values, each named once
        :ptype values: Sequence[Any]
        :param columns: the columns to read, the key's among them
        :ptype columns: Sequence[str]
        :param max_values: the most values one statement names; at least one
        :ptype max_values: int
        :param conn: the caller's connection the reads run on; ``None`` uses the backend's own
        :ptype conn: Any
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        ...


#: the distance a nearest-vector read orders by: one less the cosine similarity, or the straight-line length
Distance = Literal["cosine", "euclidean"]


@runtime_checkable
class FilteredReadingStore(Protocol):
    """A durable store that reads the rows of one table a :class:`~threetears.core.backends.row_filter.RowFilter`
    names: values a column holds or does not, patterns, an age, a membership in another table.

    For a read :meth:`DurableStore.scan`'s equality filters cannot name. The Postgres, SQLite and BigQuery stores
    conform, with the same answers. No method takes SQL.
    """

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
        """Read the rows of ``table`` that ``where`` names, each as ``fetch_one`` reads it.

        In key order the read is paged as :meth:`DurableStore.scan` is, by the declared index the filter's equality
        conditions lead, so no statement reads more than the store's page; a filter with no condition reads every
        row. With a ``limit`` and no ``newest_by`` the rows answered are the first the filter names in primary-key
        order, on every store. With ``newest_by`` it is one statement: the rows ordered by that column, newest first,
        a row holding no value last, rows of one value in key order.

        :param table: the table; its schema registered with the store
        :ptype table: str
        :param where: the rows to read
        :ptype where: RowFilter
        :param columns: the columns each row answers, in any order; every declared column when None
        :ptype columns: Sequence[str] | None
        :param newest_by: the column to order by, newest first; key order when None
        :ptype newest_by: str | None
        :param limit: the most rows to answer; required with ``newest_by``, every row named when None
        :ptype limit: int | None
        :param conn: the caller's transaction handle the read runs on; ``None`` uses the backend's own
        :ptype conn: Any
        :return: the rows, in the order read
        :rtype: list[dict[str, Any]]
        :raises ValueError: when the table is not registered, the filter or ``columns`` names a column or table
            the store does not hold or asks what a column's type cannot answer, ``limit`` is under one, or
            ``newest_by`` is given without a limit or with one past what a statement answers
        """
        ...


@runtime_checkable
class FilterDeletingStore(Protocol):
    """A durable store that deletes the rows of one table that
    :class:`~threetears.core.backends.row_filter.RowFilter` values name.

    For a delete no key list names: every row of a kind older than an instant, every row a parent no longer holds.
    The Postgres, SQLite and BigQuery stores conform, with the same answers. No method takes SQL. A store whose
    tables hold a key index reads a page of the named rows' keys a statement and deletes those rows by key, a page a
    statement, so no statement of it reads or writes a whole table; the keys of every row a filter the delete can
    change names (a membership in the table itself, or in one its declared foreign keys cascade into) are read
    before any row goes, so every filter judges the rows as they were before the delete began.
    """

    async def delete_where(
        self,
        table: str,
        where: RowFilter | Sequence[RowFilter],
        *,
        conn: Any = None,
    ) -> int:
        """Delete every row of ``table`` that ``where`` names; return how many went.

        Given several filters, a row any of them names goes, and is counted once. Every filter judges the rows as
        they were before the delete began: a membership in the table deleted from (a row whose parent is named), or
        in a table the delete changes through a declared ``ON DELETE CASCADE`` or ``SET NULL``, reads its rows before
        any of them goes. The delete is whole: on the
        caller's transaction when ``conn`` is given, else in one of the store's own, so every filter's rows go or
        none does. A filter holding no condition is refused, never read as the whole table: that is
        :meth:`TruncatingStore.truncate`.

        :param table: the table; its schema registered with the store
        :ptype table: str
        :param where: the rows to delete: one filter, or several
        :ptype where: RowFilter | Sequence[RowFilter]
        :param conn: the caller's transaction handle the delete binds to; ``None`` uses the backend's own
        :ptype conn: Any
        :return: the rows deleted
        :rtype: int
        :raises ValueError: when the table is not registered, a filter names a column or table the store does not
            hold or asks what a column's type cannot answer, or a filter holds no condition
        """
        ...


@runtime_checkable
class NearestReadingStore(Protocol):
    """A durable store that reads the rows of one table nearest a vector, within a
    :class:`~threetears.core.backends.row_filter.RowFilter`.

    The Postgres store (pgvector) and the BigQuery store (``VECTOR_SEARCH``) conform, with the same answers; a
    store with no vector search does not claim it. No method takes SQL.
    """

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
        """The ``limit`` rows ``where`` names whose ``column`` is nearest ``vector``, each with its distance,
        nearest first.

        The read is pinned: ``where`` names at least one column by a value in ``equals``, the scope the rows are
        ranked within. The table's schema declares a vector index of ``column`` (``hnsw``, ``ivfflat``), which a
        store that keeps indexes answers through; a read of a column with none is refused by every store. A row holding no vector is never answered, nor, under cosine, one holding only zeros, which
        has no direction. Rows at one distance come in no promised order. A store answers through an
        approximate-nearest-neighbour index of the column when the table has one, so the rows are the nearest that
        index finds.

        :param table: the table; its schema registered with the store
        :ptype table: str
        :param column: the vector column the rows are ranked by
        :ptype column: str
        :param vector: the vector the rows are nearest to, as wide as the column
        :ptype vector: Sequence[float]
        :param where: the rows to rank
        :ptype where: RowFilter
        :param limit: the most rows to answer, at least one and at most a page of the store
        :ptype limit: int
        :param distance: ``cosine`` (one less the cosine similarity) or ``euclidean`` (the straight-line length)
        :ptype distance: Distance
        :param columns: the columns each row answers; every declared column when None
        :ptype columns: Sequence[str] | None
        :param conn: the caller's transaction handle the read binds to; ``None`` uses the backend's own
        :ptype conn: Any
        :return: each row, read-coerced, and its distance from ``vector``
        :rtype: list[tuple[dict[str, Any], float]]
        :raises ValueError: when the table is not registered, the filter or ``columns`` names what the store does
            not hold, the filter pins no column, ``column`` is not a vector column or has no declared vector
            index, ``vector`` is not its width or
            is all zeros under cosine, the distance is unknown, or ``limit`` is under one or past a page
        """
        ...


@runtime_checkable
class OrderedDurableStore(Protocol):
    """A durable store that can write a row only over one holding an older compare-and-swap order.

    Separate from :class:`DurableStore` so a backend that cannot express the conditional write --
    a git working tree, today -- still satisfies the structured seam and simply is not offered
    compare-and-swap persistence: ``BaseCollection.l2_cas_mutate`` refuses such a collection
    before touching L2 rather than persisting unfenced. ``SqlL3Backend`` conforms.
    """

    async def upsert_ordered(self, table: str, row: Mapping[str, Any], *, conn: Any = None) -> int:
        """Insert ``row``, or update the stored row only when its order is strictly older.

        The order is the row's ``l2_epoch`` / ``l2_revision`` pair
        (:mod:`threetears.core.collections.l2_order`), compared as a pair; a stored row whose
        pair holds a ``NULL`` is older than every order.

        :param table: the table, whose schema the backend knows
        :ptype table: str
        :param row: the row, order columns included
        :ptype row: Mapping[str, Any]
        :param conn: optional backend-specific transaction handle the write binds to
        :ptype conn: Any
        :return: ``1`` when written, ``0`` when the stored order is newer or equal
        :rtype: int
        """
        ...


class RowcountUnreadableError(ValueError):
    """a counting command's status tag carries no row count that can be read.

    The statement RAN -- the tag is its answer -- but how many rows it touched is unknown. Not
    "no rows": a fenced update that "lost", a delete that "found nothing" are decisions a caller
    makes on 0, and this is not 0. A :class:`ValueError` so a caller already treating a bad tag as
    a value error keeps doing so.
    """


class TransactionTooLargeError(RuntimeError):
    """a transaction the store cannot carry as one unit; nothing in it was written.

    Raised before anything is sent: the store's own bound (a git change set forwarded to its writer as one NATS
    request, which the broker's ``max_payload`` caps) refuses the whole. A caller that batched for speed, as a
    write-buffered flush does, writes the rows one by one instead; that is the expected answer, not a failure.
    """


#: command tags that end in a rows-affected count (PostgreSQL ``CommandComplete``).
_COUNTED_COMMANDS: frozenset[str] = frozenset(
    {"INSERT", "UPDATE", "DELETE", "MERGE", "SELECT", "COPY", "MOVE", "FETCH"}
)


def parse_rowcount(status: Any) -> int:
    """Parse an asyncpg command-tag (``"INSERT 0 1"`` / ``"UPDATE 1"`` / ``"DELETE 2"``) to a count.

    The framework-owned parser for the :meth:`L3Backend.execute` status tag. Empty /
    falsy / non-string values (mock pools sometimes return ``None`` or ``""``) resolve
    to ``0``, and so does the tag of a command that reports no row count at all
    (``"CREATE TABLE"``, ``"BEGIN"``): it affected no rows. Consolidates the duplicated
    ``int(result.split()[-1])`` idiom across product code (the ``DurableStore`` structured
    ops return an int rowcount natively, so this is only needed at the raw-SQL
    :class:`L3Backend` border).

    A tag for a command that DOES report a count (``INSERT``, ``UPDATE``, ``DELETE``,
    ``MERGE``, ``SELECT``, ``COPY``, ``MOVE``, ``FETCH``) whose count does not parse is
    refused rather than read as ``0``: "no rows affected" is an answer callers act on
    (a conditional update that "lost", a delete that "found nothing"), and a tag this
    cannot read is not that answer.

    :param status: the asyncpg status tag (or any value).
    :ptype status: Any
    :return: the rows-affected count.
    :rtype: int
    :raises RowcountUnreadableError: a counting command's tag carries no readable count.
    """
    if not status or not isinstance(status, str):
        return 0
    parts = status.split()
    if not parts:
        return 0
    if parts[-1].isascii() and parts[-1].isdigit():
        return int(parts[-1])
    if parts[0].upper() in _COUNTED_COMMANDS:
        raise RowcountUnreadableError(f"command tag {status!r} reports a row count this cannot read")
    return 0
