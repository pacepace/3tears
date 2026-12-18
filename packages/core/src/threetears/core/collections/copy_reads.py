"""The copy follower's own reads over its copy: keyed lookups, a version pinned with its mark, and jobs over it.

**Why** (``design-copy-worker-backend.md``, decision 4; inventory chunk 3T-7). The follower read its copy on DuckDB
cursors of the serving process: the rows a pass's keys hold (``_held_arrow``, ``_copy_rows_of_keys``), a checkpoint's
read of one applied state (``reading_marked``: a cursor and the engine slot it holds), its parts (a table whole, a
scope, a patched part) and a drift check's or a reload's rows of a state (``copy_rows_of_state``). CPU beside the event
loop, and on a pod's shared Arrow copy each such read held an engine slot. Here the follower reads through
:class:`CopyReads`, and over a copy published as shared Arrow (:class:`QueriedReads`) none of it opens a DuckDB
connection or a cursor in the serving process:

- **a keyed lookup** is :meth:`~threetears.core.collections.copy_queries.CopyQueries.lookup` (Arrow's hash kernels,
  in a query worker, however few the keys): keyed, never a scan by SQL;
- **the current version** is :meth:`~threetears.core.collections.copy_queries.CopyQueries.current`: a lease and the
  mark of the change it holds, read off its mark file on a thread, no cursor (:class:`PinnedCopy`);
- **a job** (a checkpoint's parts, a state's rows, a drift check's fingerprint) is
  :meth:`~threetears.core.collections.copy_queries.CopyQueries.run_job` over that version in a query worker, its
  answer shared Arrow (a checkpoint's parts come back encoded, one row a part), never pickled rows.

**No cursor read** (chunk 3T-8). The in-process copy's reads on a snapshot cursor went with the in-process DuckDB as a
follower's backend: every follower's copy is published as shared Arrow and read here, in query workers.
``tests/enforcement/test_no_cursor_read_of_the_copy.py`` keeps any serving module from importing one back.

**One state.** A :class:`PinnedCopy` reads one applied state for as long as it is open: a lease on the version (no
publish retires it meanwhile).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Final, Protocol

import pyarrow as pa

from threetears.core.arrow_keys import CANONICAL_CASTS
from threetears.core.cache.duckdb import fetch_arrow_sized
from threetears.core.cache.duckdb_binds import KEYS
from threetears.core.collections.copy_key_work import RecordSpec
from threetears.core.collections.copy_queries import CopyQueries, CopyVersion
from threetears.core.collections.keyed_parts import KeyedCounts
from threetears.core.collections.schema_backed import rail_text
from threetears.core.collections.volume_fulls import rows_fingerprint
from threetears.core.frozen_state import frozen
from threetears.core.sql_fragments import quote_identifier
from threetears.interfaces.keyed.rows import DeclaredKey, KeyColumns
from threetears.observe import get_logger

if TYPE_CHECKING:
    from threetears.core.collections.copy_follower import FollowedTable

__all__ = [
    "PREFIX_BATCH",
    "ClearedRead",
    "CopyReads",
    "PinnedCopy",
    "QueriedReads",
    "canonical_keys",
    "cleared_rows",
    "keyed_job",
    "lookup_casts",
]

log = get_logger(__name__)

#: the name a keyed read's keys are handed to its job under: one row a key, ``k1`` … ``kn`` its key columns as text
_KEYS_TABLE: Final = "__copy_keys"

#: the fingerprint a fingerprinting job answers, one row
_FINGERPRINT: Final = "fingerprint"


class PinnedCopy(Protocol):
    """one applied state of the copy, held for a reader until :meth:`close`: the mark of the change it holds, and
    jobs over it."""

    @property
    def mark(self) -> int | None:
        """the mark of the change this state holds; None before any."""
        ...

    async def run_job(
        self,
        job: Callable[[Any, Sequence[Any]], Any],
        args: Sequence[Any] = (),
        *,
        tables: Mapping[str, Any] | None = None,
    ) -> Any:
        """``job(connection, args)`` over this state, ``tables`` registered on its connection: its answer as a
        ``pyarrow.Table``."""
        ...

    async def fingerprint(
        self,
        job: Callable[[Any, Sequence[Any]], Any],
        args: Sequence[Any],
        kinds: tuple[tuple[str, str], ...],
        *,
        tables: Mapping[str, Any] | None = None,
    ) -> str:
        """the fingerprint (``volume_fulls.rows_fingerprint`` by ``kinds``) of the rows ``job`` answers over this
        state, taken in a worker process."""
        ...

    async def close(self) -> None:
        """let the state go."""
        ...


class CopyReads(Protocol):
    """the follower's reads over its copy (module docstring)."""

    async def current(self) -> PinnedCopy:
        """the state applied now, pinned; the caller closes it."""
        ...

    async def rows_of_keys(self, table: FollowedTable, columns: Sequence[str], keys: Any, out: Sequence[str]) -> Any:
        """the rows of ``table`` the copy holds now whose ``columns`` (a leading part of its key, or all of it) hold
        one of ``keys`` (those columns as text, a row a key): ``out`` of them, each row once."""
        ...

    async def searched_rows_of_keys(
        self, table: FollowedTable, columns: Sequence[str], keys: Any, out: Sequence[str]
    ) -> tuple[Any, tuple[str, ...]]:
        """:meth:`rows_of_keys`, one worker job, and the parts of ``table`` that job searched, by name (none for a
        table held whole)."""
        ...

    async def record_of_keys(
        self, spec: RecordSpec | None, keys: Any, *, since: int | None = None
    ) -> tuple[Any, KeyedCounts]:
        """the entries of a table's record of recent deletes reaching any of ``keys`` (the table's key columns as
        text) in its buckets from ``since`` on (None: every bucket), and what the read cost; for ``spec`` None (a table
        the copy keeps no record of) nothing, nothing read."""
        ...

    async def record_above(self, spec: RecordSpec, rows: Any) -> tuple[Any, KeyedCounts]:
        """the rows of ``rows`` (the record's own rows) above what the record holds for their bucket, depth and key,
        each looked up by its own record key, and what the read cost."""
        ...

    async def run_job(
        self,
        job: Callable[[Any, Sequence[Any]], Any],
        args: Sequence[Any] = (),
        *,
        tables: Mapping[str, Any] | None = None,
    ) -> Any:
        """``job(connection, args)`` over the state applied now: its answer as a ``pyarrow.Table``."""
        ...


def _table_of(answer: Any) -> pa.Table:
    """a job's answer as one table.

    :param answer: a ``pyarrow.Table``, a ``RecordBatchReader``, or a DuckDB result or relation
    :ptype answer: Any
    :return: the table
    :rtype: pa.Table
    :raises TypeError: for anything else
    """
    if isinstance(answer, pa.Table):
        return answer
    if isinstance(answer, pa.RecordBatchReader):
        return answer.read_all()
    if any(hasattr(answer, name) for name in ("to_arrow_reader", "fetch_record_batch")):
        # right-sized, never DuckDB's one million-row batch: a small answer's buffers sized by its rows
        # (cache.duckdb.fetch_arrow_sized)
        table: pa.Table = fetch_arrow_sized(answer)
        return table
    raise TypeError(f"a copy job answers a pyarrow Table or RecordBatchReader, not {type(answer).__name__}")


def _keyed_statement(table: FollowedTable, columns: KeyColumns, out: Sequence[str]) -> str:
    """the semi-join that reads ``out`` of the copy's rows of ``table`` whose ``columns`` hold a key of
    :data:`_KEYS_TABLE` (:func:`_handed_keys`): each key column compared as the copy's read by key compares it
    (``FollowedTable.held_key``), its text cast to the column's type.

    :param table: the table
    :ptype table: FollowedTable
    :param columns: the key columns named, a leading part of the key in key order
    :ptype columns: KeyColumns
    :param out: the columns read
    :ptype out: Sequence[str]
    :return: the statement, over ``t``, naming :data:`~threetears.core.cache.duckdb_binds.KEYS` for the keys
    :rtype: str
    """
    selected = ", ".join(f"t.{quote_identifier(column)}" for column in out)
    cast = ", ".join(f"CAST(k{at + 1} AS {table.key_cast(column)})" for at, column in enumerate(columns))
    # the key's columns compared where the statement is written, so the key it binds is the one read
    return (
        f"SELECT {selected} FROM {quote_identifier(table.name)} AS t "  # noqa: S608 - trusted identifiers
        f"WHERE ({', '.join(table.held_key(column, 't') for column in columns)}) IN (SELECT {cast} FROM ({KEYS}))"
    )


def _handed_keys(keys: Any, columns: Sequence[str]) -> pa.Table:
    """``keys``' ``columns`` as :func:`_keyed_statement`'s handed keys: ``k1`` … ``kn``, as text (no buffer copied for
    a text column).

    :param keys: the keys
    :ptype keys: pyarrow.Table
    :param columns: the key columns, in key order
    :ptype columns: Sequence[str]
    :return: the keys
    :rtype: pa.Table
    """
    return pa.table({f"k{at + 1}": keys.column(column).cast(pa.string()) for at, column in enumerate(columns)})


def _joined(statement: str, columns: int) -> str:
    """:func:`_keyed_statement` over the keys handed as :data:`_KEYS_TABLE`."""
    names = ", ".join(f"k{at + 1}" for at in range(columns))
    return statement.replace(KEYS, f'SELECT {names} FROM "{_KEYS_TABLE}"')


def _sql_rows(connection: Any, args: Sequence[Any]) -> Any:
    """a job: SQL over the state, with scalar binds.

    :param connection: the state's connection
    :ptype connection: duckdb.DuckDBPyConnection
    :param args: the SQL, then its binds
    :ptype args: Sequence[Any]
    :return: its result
    :rtype: duckdb.DuckDBPyConnection
    """
    return connection.execute(args[0], list(args[1:]))


def keyed_job(
    table: FollowedTable, columns: KeyColumns, out: Sequence[str], keys: Any
) -> tuple[Any, tuple[Any, ...], Mapping[str, Any]]:
    """the job, its arguments and its handed tables that read ``out`` of the rows ``keys`` name by ``columns``
    (:func:`_keyed_statement`).

    :param table: the table
    :ptype table: FollowedTable
    :param columns: the key columns named, a leading part of the key in key order
    :ptype columns: KeyColumns
    :param out: the columns read
    :ptype out: Sequence[str]
    :param keys: the keys, ``columns`` as text
    :ptype keys: pyarrow.Table
    :return: the job, its arguments, its tables
    :rtype: tuple[Callable, tuple[Any, ...], Mapping[str, pyarrow.Table]]
    """
    statement = _joined(_keyed_statement(table, columns, out), len(columns))
    return _sql_rows, (statement,), {_KEYS_TABLE: _handed_keys(keys, columns)}


def _fingerprinted(connection: Any, args: Sequence[Any]) -> pa.Table:
    """a job: the fingerprint of the rows another job answers (``volume_fulls.rows_fingerprint``), taken where they
    are read, so the rows never cross.

    :param connection: the state's connection
    :ptype connection: duckdb.DuckDBPyConnection
    :param args: the job, its arguments, the columns' fingerprint kinds
    :ptype args: Sequence[Any]
    :return: one row, its fingerprint
    :rtype: pa.Table
    """
    job, job_args, kinds = args
    rows = _table_of(job(connection, job_args))
    return pa.table({_FINGERPRINT: pa.array([rows_fingerprint(rows, kinds)], pa.string())})


def canonical_keys(tables: Sequence[FollowedTable]) -> Mapping[str, Mapping[str, str]]:
    """each table's key columns the copy keeps as text in one spelling, and their SQL types: what
    ``shared_copy.SharedCopyBackend`` is given as ``canonical``, so a lookup (``CopyQueries.lookup``, its ``casts``
    named by :func:`_key_casts`) spells only its asked keys. Those a lookup compares by value whose type has one
    spelling (``arrow_keys.CANONICAL_CASTS``: a ``NUMERIC``, a UUID); an instant's is the copy's ``instants``.

    :param tables: the copied tables
    :ptype tables: Sequence[FollowedTable]
    :return: table -> its canonical key columns -> their SQL types, read-only
    :rtype: Mapping[str, Mapping[str, str]]
    """
    found: list[tuple[str, Mapping[str, str]]] = []
    for table in tables:
        columns = {column: cast for column, cast in _key_casts(table, table.key).items() if cast in CANONICAL_CASTS}
        if columns:
            found.append((table.name, frozen(columns.items())))
    return frozen(found)


def _key_casts(table: FollowedTable, columns: Sequence[str]) -> dict[str, str]:
    """the SQL type of each of ``columns`` the copy holds as text though its type is not text
    (:func:`~threetears.core.collections.schema_backed.rail_text`: a ``NUMERIC``, a UUID, an instant), which a lookup
    compares by value (``CopyQueries.lookup``'s ``casts``), as the copy's read by key compared them cast in SQL
    (``FollowedTable.held_key``).

    :param table: the table
    :ptype table: FollowedTable
    :param columns: the key columns named
    :ptype columns: Sequence[str]
    :return: column -> its SQL type
    :rtype: dict[str, str]
    """
    return {
        column: table.key_cast(column)
        for column in columns
        if table.key_cast(column) != "text" and rail_text(table.kind(column))
    }


def lookup_casts(table: FollowedTable, columns: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """the key columns a keyed read of the copy compares by value, and their SQL types (:func:`_key_casts`), as
    ``(column, type)`` pairs in ``columns``' order: what :meth:`QueriedReads.rows_of_keys` hands
    ``CopyQueries.lookup`` as ``casts``, for a read by key of the copy made in another worker
    (``copy_key_work.merged_job``'s ``held_at``), which then compares each key as a lookup here does.

    :param table: the table
    :ptype table: FollowedTable
    :param columns: the key columns named
    :ptype columns: Sequence[str]
    :return: ``(column, SQL type)`` pairs
    :rtype: tuple[tuple[str, str], ...]
    """
    return tuple(_key_casts(table, columns).items())


class _QueriedPinned:
    """a version of a shared copy, leased, with its mark (:meth:`CopyQueries.current`): its jobs run in a query
    worker over it."""

    def __init__(self, queries: CopyQueries, version: CopyVersion) -> None:
        self._queries = queries
        self._version = version

    @property
    def mark(self) -> int | None:
        """the mark of the change the version holds.

        :return: the mark; None before any
        :rtype: int | None
        """
        return self._version.mark

    @property
    def version(self) -> str:
        """the version held.

        :return: its name
        :rtype: str
        """
        return self._version.name

    async def run_job(
        self,
        job: Callable[[Any, Sequence[Any]], Any],
        args: Sequence[Any] = (),
        *,
        tables: Mapping[str, Any] | None = None,
    ) -> Any:
        """``job(connection, args)`` in a query worker over the version held.

        :param job: a module-level function taking the connection and ``args``
        :ptype job: Callable[[Any, Sequence[Any]], Any]
        :param args: the job's binds
        :ptype args: Sequence[Any]
        :param tables: Arrow tables registered on the job's connection, by name; None for none
        :ptype tables: Mapping[str, Any] | None
        :return: its answer
        :rtype: pa.Table
        """
        return await _answered(self._queries, job, args, tables, self._version.name)

    async def fingerprint(
        self,
        job: Callable[[Any, Sequence[Any]], Any],
        args: Sequence[Any],
        kinds: tuple[tuple[str, str], ...],
        *,
        tables: Mapping[str, Any] | None = None,
    ) -> str:
        """the fingerprint (``volume_fulls.rows_fingerprint`` by ``kinds``) of the rows ``job`` answers over the
        version held, taken in a query worker.

        :param job: a module-level function taking the connection and ``args``
        :ptype job: Callable[[Any, Sequence[Any]], Any]
        :param args: the job's binds
        :ptype args: Sequence[Any]
        :param kinds: ``volume_fulls.fingerprint_kinds`` of the columns to fingerprint
        :ptype kinds: tuple[tuple[str, str], ...]
        :param tables: Arrow tables registered on the job's connection, by name; None for none
        :ptype tables: Mapping[str, Any] | None
        :return: the fingerprint
        :rtype: str
        """
        answer = await _answered(self._queries, _fingerprinted, (job, tuple(args), kinds), tables, self._version.name)
        found: str = answer.column(_FINGERPRINT)[0].as_py()
        return found

    async def close(self) -> None:
        """let the version go: its lease ends."""
        await self._version.aclose()


async def _answered(
    queries: CopyQueries,
    job: Callable[[Any, Sequence[Any]], Any],
    args: Sequence[Any],
    tables: Mapping[str, Any] | None,
    version: str | None,
) -> pa.Table:
    """a job's answer in a query worker, its table kept mapped (its files pinned until its last buffer goes) and the
    answer closed."""
    answer = await queries.run_job(job, args, tables=tables, version=version)
    table = answer.table
    await answer.aclose()
    return table


class QueriedReads:
    """the follower's reads over a copy published as shared Arrow: lookups and jobs in the query workers of
    ``queries``, the current version leased with its mark; no DuckDB and no cursor in the serving process.

    :param queries: the copy's query pool, over the store its versions are published in
    :ptype queries: CopyQueries
    """

    def __init__(self, queries: CopyQueries) -> None:
        self._queries = queries

    async def current(self) -> PinnedCopy:
        """the version current now, leased with its mark; the caller closes it.

        :return: the version pinned
        :rtype: PinnedCopy
        """
        return _QueriedPinned(self._queries, await self._queries.current())

    async def rows_of_keys(self, table: FollowedTable, columns: Sequence[str], keys: Any, out: Sequence[str]) -> Any:
        """the rows of ``table`` the current version holds whose ``columns`` hold one of ``keys``, looked up in a
        query worker: ``out`` of them, each row once.

        :param table: the table
        :ptype table: FollowedTable
        :param columns: the key columns named, a leading part of its key or all of it
        :ptype columns: Sequence[str]
        :param keys: the keys, those columns as text, a row a key
        :ptype keys: Any
        :param out: the columns read
        :ptype out: Sequence[str]
        :return: the rows found
        :rtype: pa.Table
        """
        found, _ = await self.searched_rows_of_keys(table, columns, keys, out)
        return found

    async def searched_rows_of_keys(
        self, table: FollowedTable, columns: Sequence[str], keys: Any, out: Sequence[str]
    ) -> tuple[Any, tuple[str, ...]]:
        """:meth:`rows_of_keys` (one lookup, one query worker job), and the parts of ``table`` it searched
        (``QueryAnswer.probed_parts``): what a pass's line says its reads of the copy cost.

        :param table: the table
        :ptype table: FollowedTable
        :param columns: the key columns named, a leading part of its key or all of it
        :ptype columns: Sequence[str]
        :param keys: the keys, those columns as text, a row a key
        :ptype keys: Any
        :param out: the columns read
        :ptype out: Sequence[str]
        :return: the rows found, and the parts searched by name (empty for a table held whole)
        :rtype: tuple[pa.Table, tuple[str, ...]]
        """
        # a client waits on a pass's keys: given the next free worker ahead of a checkpoint's or a drift check's job.
        # Each key column compared as the copy holds it; a NUMERIC, a UUID or an instant held as text by value, spelled
        # one way on both sides in the worker (an instant's asked text in the copy's stored spelling)
        # only the keys' parts are probed: their states' (by the scope column, or a table keyed without it through
        # its locator), and of a per-run table's the parts whose run lists hold their runs (CopyQueries.lookup). The
        # table's shape is said from its definition every time, never left to a default that read it whole
        answer = await self._queries.lookup(
            table.name,
            keys,
            columns,
            scope=None if table.scope is None else table.scope[0],
            run=None if table.runs is None else table.runs[0],
            locator=self._queries.locators.get(table.name),
            reader=True,
            casts=_key_casts(table, columns),
        )
        found = answer.table.select(list(out))
        searched = answer.probed_parts
        await answer.aclose()
        return found, searched

    async def record_of_keys(
        self, spec: RecordSpec | None, keys: Any, *, since: int | None = None
    ) -> tuple[Any, KeyedCounts]:
        """the entries of a table's record of recent deletes (``shared_copy.SharedCopyBackend(records=)``) reaching any
        of ``keys`` in its minute buckets from ``since`` on, read by key in a query worker
        (``CopyQueries.record_entries``), and what the read cost (its probes among it). For a table the copy keeps no
        record of (``spec`` None), and for no keys, nothing is read and no worker asked.

        Why (2026-12-05): the merge's in-pass floors forgot a delete or clear once its pass ended, so a late upsert of
        the key in a later pass brought it back; the record keeps them for the window, read beside the held rows, by
        the same keyed read, never a table part or a whole bucket.

        :param spec: the table's record (``SharedCopyStages.record_spec``); None for none
        :ptype spec: RecordSpec | None
        :param keys: the pass's keys, the table's key columns as text
        :ptype keys: pa.Table
        :param since: the oldest bucket probed (``copy_key_work.record_since``); None for every bucket
        :ptype since: int | None
        :return: the entries (the record's rows; an empty table for none), what the read cost
        :rtype: tuple[pa.Table, KeyedCounts]
        """
        if spec is None or not keys.num_rows:
            return pa.table({}), KeyedCounts(0, 0, 0)
        spelled = {**dict.fromkeys(spec.instants, "timestamptz"), **dict(spec.canonical)}
        answer = await self._queries.record_entries(spec.name, keys, spec.key, spelled=spelled, since=since)
        found, counts = answer.table, answer.counts
        await answer.aclose()
        return found, KeyedCounts(0, 0, 0) if counts is None else counts

    async def record_above(self, spec: RecordSpec, rows: Any) -> tuple[Any, KeyedCounts]:
        """the rows of ``rows`` (a table's record rows, as ``copy_key_work.record_rows`` makes them) above what its
        record of recent deletes holds for their bucket, depth and key, read by key in a query worker
        (``CopyQueries.record_above``): each row's own record key, in its own minute bucket alone. For no rows nothing
        is read and no worker asked.

        Why (2026-12-05): a clear a pass applied whose prefix leads none of the pass's keys is not among the entries
        :meth:`record_of_keys` reads for them, so its row could replace a higher one of its bucket; the only row it
        can replace is the one of its own record key, so one keyed search a row judges it.

        :param spec: the table's record
        :ptype spec: RecordSpec
        :param rows: the record rows judged
        :ptype rows: pa.Table
        :return: the rows kept (the record's columns; empty for none), what the read cost
        :rtype: tuple[pa.Table, KeyedCounts]
        """
        if not rows.num_rows:
            return rows, KeyedCounts(0, 0, 0)
        answer = await self._queries.record_above(spec.name, rows)
        kept, counts = answer.table, answer.counts
        await answer.aclose()
        return kept, KeyedCounts(0, 0, 0) if counts is None else counts

    async def run_job(
        self,
        job: Callable[[Any, Sequence[Any]], Any],
        args: Sequence[Any] = (),
        *,
        tables: Mapping[str, Any] | None = None,
    ) -> Any:
        """``job(connection, args)`` in a query worker over the version current now.

        :param job: a module-level function taking the connection and ``args``
        :ptype job: Callable[[Any, Sequence[Any]], Any]
        :param args: the job's binds
        :ptype args: Sequence[Any]
        :param tables: Arrow tables registered on the job's connection, by name; None for none
        :ptype tables: Mapping[str, Any] | None
        :return: its answer
        :rtype: pa.Table
        """
        return await _answered(self._queries, job, args, tables, None)


# A pass's cleared key prefixes of a table, read from the copy by those prefixes: one query worker job a shape of
# prefix, whatever their values (:func:`cleared_rows`).
#
# Why one job, not a job a state (dev replay, two pods, 2026-12-11). Grouped by their leading values
# (``copy_follower._prefix_batches``, made for L3 statements binding the leading values as scalars), a pass's
# ``{state, run_id}`` prefixes were a job a state, awaited one after another: about 50 a forecast pass, 1.16 to 1.5 s
# with about 16k to 18k keys reached and 0.75 to 1.2 s with 37,788, the seconds the states', not the keys'. A lookup
# takes keys of many states at once and searches each prefix's own part by the prefix (``CopyQueries.lookup``), so the
# copy is read exactly as before, in one job (``test_cleared_prefixes_read_in_one_job``). Here, beside the follower's
# other reads of its copy, so the follower (``CopyFollower``'s naming of a pass's cleared prefixes) and its test call
# the one function.

#: the most values of a key prefix's last column one partition read names; the bound on one job's prefixes here too
PREFIX_BATCH: Final = 1000


def _prefix_reads(
    key: Annotated[Sequence[str], DeclaredKey], prefixes: Sequence[Mapping[str, str]]
) -> list[tuple[tuple[str, ...], Any]]:
    """key prefixes grouped into reads of the copy: those of one shape (their columns, in key order) are one read
    whatever their values, each prefix once, at most :data:`PREFIX_BATCH` prefixes a read (the bound
    ``copy_follower._prefix_batches`` keeps on one read's values, kept as the bound on one job's keys). Blocking: run it
    on a thread.

    :param key: the table's key, whose order a prefix's columns take
    :ptype key: Sequence[str]
    :param prefixes: the prefixes, each a leading part of the key and its values as text
    :ptype prefixes: Sequence[Mapping[str, str]]
    :return: ``(columns, the prefixes as a table of those columns as text)`` per read
    :rtype: list[tuple[tuple[str, ...], pyarrow.Table]]
    """
    grouped: dict[tuple[str, ...], dict[tuple[str, ...], None]] = {}
    for prefix in prefixes:
        columns = tuple(sorted(prefix, key=lambda c: key.index(c) if c in key else len(key)))
        grouped.setdefault(columns, {})[tuple(prefix[c] for c in columns)] = None
    return [
        (columns, pa.table({c: pa.array([value[at] for value in batch], pa.string()) for at, c in enumerate(columns)}))
        for columns, values in grouped.items()
        for batch in (list(values)[start : start + PREFIX_BATCH] for start in range(0, len(values), PREFIX_BATCH))
    ]


@dataclass(frozen=True, slots=True)
class ClearedRead:
    """the copy's rows under one epoch's cleared prefixes of a table, and what reading them cost
    (:func:`cleared_rows`): said on the pass's line, beside the keys they reached.

    :ivar rows: the copy's key and scope columns of the rows under the prefixes, in batches (one a worker job)
    :ivar reads: the query worker jobs made
    :ivar parts: the parts of the table those jobs searched, summed over the jobs
    """

    rows: tuple[Any, ...]
    reads: int
    parts: int


async def cleared_rows(
    reads: CopyReads,
    table: FollowedTable,
    prefixes: Sequence[Mapping[str, str]],
    out: Sequence[str],
    *,
    read: Callable[[FollowedTable, Sequence[str], Any, Sequence[str]], Awaitable[tuple[Any, tuple[str, ...]]]]
    | None = None,
) -> ClearedRead:
    """the copy's ``out`` columns of its rows under some cleared prefixes of ``table``, read by those prefixes of the
    key in query workers (``CopyReads.searched_rows_of_keys``), never L3: one job a shape of
    :func:`_prefix_reads` (a pass's ``{state, run_id}`` prefixes of a table are one job, whatever the states; the
    comment above :data:`PREFIX_BATCH` says why).

    :param reads: the copy's reads
    :ptype reads: CopyReads
    :param table: the table
    :ptype table: FollowedTable
    :param prefixes: the prefixes cleared, each a leading part of the key and its values as text
    :ptype prefixes: Sequence[Mapping[str, str]]
    :param out: the columns read
    :ptype out: Sequence[str]
    :param read: what reads one shape's prefixes in place of ``reads.searched_rows_of_keys`` (a copy follower's read
        of a table whose full is staged and not yet landed: the staged full's rows of its states not yet landed,
        ``CopyFollower._folded_rows_of_keys``); None for the copy's
    :ptype read: Callable | None
    :return: the rows, the jobs made and the parts searched
    :rtype: ClearedRead
    """
    searched_rows = reads.searched_rows_of_keys if read is None else read
    found: list[Any] = []
    parts = 0
    # the prefixes as Arrow for the worker, built in one hop for the whole epoch (14 us for 50 prefixes, 224 us for
    # 1,000, macOS arm64, 2026-12-11), where the read a state made a hop a state
    for columns, keys in await asyncio.to_thread(_prefix_reads, table.key, prefixes):
        rows, searched = await searched_rows(table, columns, keys, out)
        found.append(rows)
        parts += len(searched)
    return ClearedRead(tuple(found), len(found), parts)
