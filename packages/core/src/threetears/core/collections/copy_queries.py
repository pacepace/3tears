"""Queries over the copy in query worker processes: a query runs DuckDB over a published version of the copy, mapped
read-only in a worker, and its answer comes back as shared Arrow, never pickled.

**Why** (``design-copy-worker-backend.md``, decision 4). Reports' tool reads queried the copy with DuckDB on threads of
the serving process (the "engine slots", deleted in 3T-8): CPU beside the event loop, and three
slots leaked in replay 9 and starved every read. Here every query runs in a worker of a
:class:`~threetears.core.shared_arrow.SharedArrowPool` (named ``copy-query``). The serving process does IO alone: it
leases the version, hands the query's tables over (``SharedArrowStore.hand``: Arrow IPC in shared memory), and maps the
answer the worker wrote into a result slot in pieces. A query's rows never become Python objects or a pickle in either
process; only its SQL, its scalar binds and the worker's pid cross pickled.

**A query** is SQL with ``?`` binds (:meth:`CopyQueries.run`), or a declared query (:meth:`CopyQueries.run_named`: a
module-level function, named at construction, pickled to the worker by name, given the connection and the binds,
answering a ``pyarrow.Table`` or ``RecordBatchReader``). Either sees every table of its version as a view (the
locator and packs index tables a split table keeps, :data:`~threetears.core.collections.shared_copy.INDEX_PREFIXES`,
dropped), the
tables it was handed (``tables=``: keys to join, say) under their own names, and what the copy's ``prepare`` hook made
(a module-level function run on each query's connection: a product's views). Binds are scalars, at most
:data:`_MAX_BINDS`: a list of keys is rows, and goes as a handed table.

**Version pinning.** A query reads the version it names, or the one current as it is submitted, leased before it waits
for a worker and held until its answer is mapped: a publish while it waits or runs never changes its answer, and the
answer says which version it read (:attr:`QueryAnswer.version`).

**Bounded, in order.** At most ``workers + max_waiting`` queries are admitted at once (each holds a lease, which keeps
its version's files in the store); a caller past that waits in :meth:`CopyQueries.run` for room, in the order it came,
never a queue grown without bound (``wait=False`` refuses at once with :class:`QueryPoolFull`). Admitted queries reach
the workers in the order their callers called (a baton passed caller to caller: each asks for its worker only after
the one before it asked), so a burst is answered first come first served.

**Timeouts and cancellation stop the worker's query.** A caller that stops waiting (cancelled, or past its
``timeout``: :class:`QueryTimeout`) marks its query's ticket on the pool's cancel board, a small shared array every
worker maps from its start. The worker running it watches the board on a thread of its own and interrupts DuckDB
(``DuckDBPyConnection.interrupt``); one not yet started refuses it at its start. Either way the worker is free for the
next query within milliseconds, never held by an answer nobody will read.

**A dead worker costs its own query alone.** Each worker is a ``SharedArrowPool`` of one process: a process pool
marks itself broken when any of its processes dies and fails every job it was running, so a pool of N workers lost N
queries to one crash. Here a death fails only the query that worker ran (:class:`QueryWorkerDied`), and that worker
alone is replaced for its next query; the queries its siblings run answer as if nothing happened. A query is never
given again: its caller decides, since a query that killed one worker would kill the next.

**Keyed lookups** (:meth:`CopyQueries.lookup`) find a table's rows by key in Arrow's hash kernels
(``arrow_keys.rows_named``), never DuckDB, never a Python object a key, in a query worker like any query, whatever
the count of keys (why there is no inline path: :meth:`CopyQueries.lookup`).

**A job** (:meth:`CopyQueries.run_job`) is a module-level function given at the call, run in a worker over the version
as a declared query is (the connection and its arguments), answering a table: what the copy follower runs over the
copy (``copy_reads``: a checkpoint's parts, a drift check's fingerprint, a state's keys). Its arguments are its own
values (scalars, tuples of them, a table's declared shape, a module-level function), never rows: rows go as a handed
table.

**The current version, cursorless** (:meth:`CopyQueries.current`): the version current now, leased, with the mark of
the change it holds (:data:`~threetears.core.collections.shared_copy.MARK_TABLE`, a one-row file read on a thread). No
DuckDB and no cursor in the serving process: what a reader pins to read one state of the copy in its jobs.

**The only reads of the copy.** The engine slots (the serving process's DuckDB reads on threads) are gone (3T-8):
every read of the copy is a query here. Not yet here (later chunks of the design): reports' tool reads (R-3).
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import ctypes
import dataclasses
import datetime
import decimal
import multiprocessing
import os
import pickle
import threading
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from typing import Any, Final

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc

from threetears.core.arrow_keys import CANONICAL_CASTS, canonical_texts, rows_found, stored_instants
from threetears.core.collections.copy_parts import (
    WHOLE_PART,
    Locator,
    PartRule,
    is_pack,
    parts_of_keys,
    tier_scope,
)
from threetears.core.collections.shared_copy import INDEX_PREFIXES, MARK_TABLE
from threetears.core.config import DEFAULT_COPY_QUERY_TIMEOUT_SECONDS
from threetears.core.frozen_state import EMPTY, frozen
from threetears.core.shared_arrow import (
    JobContext,
    MappedSegment,
    SharedArrowPool,
    SharedArrowStore,
    SharedLease,
    version_files,
)
from threetears.core.utils.cpu_quota import bound_native_threads, effective_cpu_count
from threetears.observe import contain, get_logger

__all__ = [
    "CopyQueries",
    "CopyVersion",
    "QueryAnswer",
    "QueryPoolFull",
    "QueryStatus",
    "QueryTimeout",
    "QueryWorkerDied",
    "query_workers",
]

log = get_logger(__name__)

#: the CPUs the query workers leave to the rest of the pod, one each: the serving process (its event loop, its IO
#: threads, the store's sweeps), the copy's apply worker (``shared_copy``: CPU-bound while a change applies, and
#: election night's changes come back to back) and its reload worker (``copy_reload``: a whole table's rows at a time,
#: kept apart so a reload never delays an apply, decision 3). Decision 5: the query workers get the pod's CPU allowance
#: after those. Reports' pods are limited to 6 CPUs (``.devops/chart/values-prod.yaml:37``, ``values-dev.yaml:34``),
#: and its replay pod of 2026-11-25 read 6 effective CPUs on a 10-core machine (``effective_cpus`` in its start log),
#: so 6 - 3 = 3 query workers, each running DuckDB on one thread (:data:`_QUERY_THREADS`): the workers' threads never
#: pass the allowance left, so none is throttled. A product with workers of its own (reports' compute workers, 2) holds
#: them back too (``query_workers(held_back=)``). The count is measured at replay size before it is fixed (R-5).
_HELD_BACK_CPUS: Final = 3

#: DuckDB's threads in each query worker. One: the pod's queries come many at once (every tool call a client makes,
#: every report's digest), so its CPUs serve more queries side by side, one worker each, rather than one query faster;
#: a query on more threads than its share would take CPU from the apply worker beside it
_QUERY_THREADS: Final = 1

#: the queries admitted beyond those running. Each admitted query holds a lease on its version, which keeps that
#: version's files in the store (memory only, design section 5: held bytes peak 1.27x one version at replay); a queue of
#: 16 holds at most that many leases, most on the current version, and is several rounds of 3 workers' heavy reads
#: (seconds each at prod size, inventory section 4): a caller past it waits for room, never the queue growing
_MAX_WAITING: Final = 16

#: a query worker holding more private memory than this after a query is replaced before its next (reports' compute
#: workers' measured bound, ``COMPUTE_WORKER_PRIVATE_BYTES``: 1 GiB replaced its pool 61 times in 70 minutes of the
#: 2026-11-01 replay). Private (anonymous) memory, never the store's pages the worker maps
_QUERY_PRIVATE_BYTES: Final = 2 << 30

#: the most one piece of an answer may take (``SharedArrowStore.reserve_pieces``), reserved as the one before fills
_ANSWER_PIECE_BYTES: Final = 256 << 20

#: an answer's rows are written in files of about this many bytes, each one table of the result (``answer-<n>``):
#: under a piece, so a file never passes its piece, and the worker holds one file's batches at a time, never the
#: whole answer
_ANSWER_FILE_BYTES: Final = 64 << 20

#: rows per batch read from DuckDB's answer
_BATCH_ROWS: Final = 64 * 1024

#: the name each answer file's table starts with; the files are numbered in order
_ANSWER: Final = "answer-"

#: the most scalar binds a query takes: a query's own values (a state, a race, an instant). Keys by the hundred are
#: rows, handed as a table (``tables=``) so they cross as Arrow, never pickled
_MAX_BINDS: Final = 64

#: the name a lookup's keys are handed to its worker under
_KEYS: Final = "__lookup_keys"

#: the most values a job's arguments hold, counted through their tuples: a job's own values (a table's name, its
#: columns, a checkpoint's scopes, a fingerprint's kinds), never keys by the thousand, which are rows and go as a
#: handed table (``tables=``) so they cross as Arrow, never pickled
_MAX_JOB_VALUES: Final = 4096

#: the modules the copy follower's jobs are defined in (``copy_reads``), held by every query worker from its start so a
#: job's function is never imported on its first call: a checkpoint's parts (``copy_checkpoint``), a state's rows and a
#: drift check's fingerprint (``volume_fulls``, through ``copy_reads``)
_FOLLOWER_JOBS: Final = (
    "threetears.core.collections.copy_reads",
    "threetears.core.collections.copy_checkpoint",
)

#: the bind values a query takes: scalars DuckDB binds as they are
_SCALARS: Final = (
    str,
    int,
    float,
    bool,
    bytes,
    decimal.Decimal,
    datetime.date,
    datetime.datetime,
    datetime.time,
    datetime.timedelta,
    type(None),
)

#: the cancel board's slots: a ticket ``t`` is cancelled when ``board[t % _BOARD_SLOTS] == t``. Tickets start at 1
#: (the board starts zeroed). A slot is reused only by a ticket this many later, and at most ``workers + max_waiting``
#: queries are in flight (checked at construction), so a live query's slot is never another's
_BOARD_SLOTS: Final = 4096

#: how often a running query's watcher reads the board: a cancelled query stops within this and DuckDB's own check
_WATCH_SECONDS: Final = 0.005

#: the name each query worker gives itself (``/proc/<pid>/comm``, 15 bytes at most)
_QUERY_PROCESS_NAME: Final = "copy-query"


class QueryPoolFull(Exception):
    """refused at once (``wait=False``): the pool has admitted all the queries it holds."""


class QueryTimeout(TimeoutError):
    """the query waited and ran past its timeout; its worker's query was stopped."""


class _QueryStopped(RuntimeError):
    """raised in the worker for a query its caller stopped (cancelled, or past its timeout): DuckDB was interrupted,
    or the query never started."""


class QueryWorkerDied(RuntimeError):
    """the worker running the query died (killed, or out of memory). The pool is replaced; the query is not given
    again."""


def query_workers(cpus: int | None = None, *, held_back: int = _HELD_BACK_CPUS) -> int:
    """the query workers a pod runs: its CPU allowance less what the rest of it holds (:data:`_HELD_BACK_CPUS`), at
    least one.

    :param cpus: the CPUs the pod may use; None for this process's (its cgroup's quota within its affinity:
        ``cpu_quota.effective_cpu_count``)
    :ptype cpus: int | None
    :param held_back: the CPUs left to the serving process and the copy's other workers
    :ptype held_back: int
    :return: the worker count
    :rtype: int
    """
    allowed = effective_cpu_count(cpu_count=getattr(os, "process_cpu_count", os.cpu_count)) if cpus is None else cpus
    return max(1, allowed - held_back)


@dataclass(frozen=True, slots=True)
class _Setup:
    """what a query worker is given as it starts, set once and read only after (:func:`_worker_start`).

    :ivar board: the pool's cancel board, shared with the serving process
    :ivar threads: DuckDB's threads per query
    """

    board: Any
    threads: int


#: the worker's setup, set once by :func:`_worker_start` as the worker starts and read only after; None in every
#: process but a query worker
_SETUP: _Setup | None = None


def _worker_start(board: Any, threads: int) -> None:
    """a query worker's start: its setup kept, and pyarrow's pools sized to its DuckDB threads.

    :param board: the cancel board
    :ptype board: multiprocessing.sharedctypes.RawArray
    :param threads: DuckDB's threads per query
    :ptype threads: int
    :return: nothing
    :rtype: None
    """
    global _SETUP
    _SETUP = _Setup(board=board, threads=threads)
    bound_native_threads(threads)


def _cancelled(board: Any, ticket: int) -> bool:
    """whether the query's caller stopped it.

    :param board: the cancel board
    :ptype board: multiprocessing.sharedctypes.RawArray
    :param ticket: the query's ticket
    :ptype ticket: int
    :return: whether it is marked
    :rtype: bool
    """
    return bool(board[ticket % _BOARD_SLOTS] == ticket)


def _watch(board: Any, ticket: int, connection: Any, done: threading.Event) -> None:
    """a running query's watcher, on a thread of the worker: interrupts DuckDB once the query is marked stopped, again
    each read until the query is done (an interrupt before DuckDB starts executing is cleared by its start).

    :param board: the cancel board
    :ptype board: multiprocessing.sharedctypes.RawArray
    :param ticket: the query's ticket
    :ptype ticket: int
    :param connection: the query's connection
    :ptype connection: duckdb.DuckDBPyConnection
    :param done: set once the query is done
    :ptype done: threading.Event
    :return: nothing
    :rtype: None
    """
    while not done.wait(_WATCH_SECONDS):
        if _cancelled(board, ticket):
            connection.interrupt()


@dataclass(frozen=True, slots=True)
class _Query:
    """a query as its worker is given it (pickled: its SQL or declared function by name, and its scalar binds).

    :ivar sql: the SQL; None for a declared query
    :ivar declared: the declared query's function; None for SQL
    :ivar binds: the scalar binds
    :ivar prepare: the copy's prepare hook; None for none
    :ivar lookup: a keyed lookup (:class:`_Lookup`); its keys handed as :data:`_KEYS`. None for a query
    """

    sql: str | None
    declared: Callable[[Any, Sequence[Any]], Any] | None
    binds: tuple[Any, ...]
    prepare: Callable[[Any], object] | None
    lookup: _Lookup | None = None


@dataclass(frozen=True, slots=True)
class _Lookup:
    """a keyed lookup as its worker is given it (pickled: names alone, never a key).

    :ivar table: the table
    :ivar key: the key columns asked by
    :ivar casts: each key column compared by value and its SQL type (``(column, type)`` pairs:
        :func:`~threetears.core.arrow_keys.rows_found`)
    :ivar scope: the table's scope column (``copy_parts.PartRule.scope_column``); None for a table with no scope
    :ivar run: its run column (``PartRule.run_column``); None for a table not cut by run
    :ivar locator: its locator column (``PartRule.locator``), for a scoped table looked up by keys without the scope;
        None for none
    """

    table: str
    key: tuple[str, ...]
    casts: tuple[tuple[str, str], ...]
    scope: str | None
    run: str | None
    locator: str | None


def _connected(context: JobContext, threads: int, prepare: Callable[[Any], object] | None) -> Any:
    """the query's connection: every table of its version a view (the locators dropped), the tables handed to it
    registered under their names, and the prepare hook run.

    :param context: the job's context
    :ptype context: JobContext
    :param threads: DuckDB's threads
    :ptype threads: int
    :param prepare: the copy's prepare hook; None for none
    :ptype prepare: Callable[[duckdb.DuckDBPyConnection], object] | None
    :return: the connection, the caller's to close
    :rtype: duckdb.DuckDBPyConnection
    :raises ValueError: for a handed table named as a table of the version
    """
    version = context.version
    if version is None:
        raise ValueError("a copy query reads a version")
    handed = EMPTY if context.tables is None else context.tables.tables
    clash = sorted(set(handed) & set(version.tables))
    if clash:
        raise ValueError(f"a query's tables are named as the copy's: {clash}")
    connection = version.connect(config={"threads": threads})
    try:
        for name in version.tables:
            if name.startswith(INDEX_PREFIXES):
                connection.execute(f'DROP VIEW "{name}"')
        for name, table in handed.items():
            connection.register(name, table)
        if prepare is not None:
            prepare(connection)
    except BaseException:
        connection.close()
        raise
    return connection


def _batches(answer: Any) -> pa.RecordBatchReader:
    """a query's answer as a reader of its batches.

    :param answer: a DuckDB relation or result, a ``pyarrow.Table`` or a ``RecordBatchReader``
    :ptype answer: Any
    :return: the reader
    :rtype: pa.RecordBatchReader
    :raises TypeError: for anything else
    """
    if isinstance(answer, pa.RecordBatchReader):
        return answer
    if isinstance(answer, pa.Table):
        return answer.to_reader(max_chunksize=_BATCH_ROWS)
    # to_arrow_reader from DuckDB 1.4; fetch_record_batch before it (deprecated since). Batches of _BATCH_ROWS (64k),
    # streamed, not made one table (cache.duckdb.fetch_arrow_sized): the answer goes into the job's result slot a file
    # at a time (_write_answer) and each file's batches are dropped once written, so no batch's buffers outlive it
    reader = getattr(answer, "to_arrow_reader", None) or getattr(answer, "fetch_record_batch", None)
    if reader is None:
        raise TypeError(f"a query answers a pyarrow Table or RecordBatchReader, not {type(answer).__name__}")
    batches: pa.RecordBatchReader = reader(_BATCH_ROWS)
    return batches


def _write_answer(context: JobContext, batches: pa.RecordBatchReader) -> int:
    """write the answer into the job's result slot, a file at a time (:data:`_ANSWER_FILE_BYTES`): the worker holds
    one file's batches, never the whole answer. An answer with no rows is one file of its columns.

    :param context: the job's context
    :ptype context: JobContext
    :param batches: the answer
    :ptype batches: pa.RecordBatchReader
    :return: the rows written
    :rtype: int
    """
    if context.result is None:
        raise ValueError("a copy query writes its answer into a result slot")
    rows = 0
    files = 0
    with context.result.writing() as step:
        held: list[pa.RecordBatch] = []
        held_bytes = 0
        for batch in batches:
            held.append(batch)
            held_bytes += batch.nbytes
            rows += batch.num_rows
            if held_bytes >= _ANSWER_FILE_BYTES:
                step({f"{_ANSWER}{files:06d}": pa.Table.from_batches(held, batches.schema)})
                files += 1
                held = []
                held_bytes = 0
        if held or files == 0:
            step({f"{_ANSWER}{files:06d}": pa.Table.from_batches(held, batches.schema)})
    return rows


#: a split table's locator and packs index tables, beside it in a version (``shared_copy``'s ``__located__`` and
#: ``__packed__``, in that order in its :data:`INDEX_PREFIXES`)
_LOCATED, _PACKED = INDEX_PREFIXES

#: the columns of a locator or packs index (``copy_parts.Locator``): a value (a locator value, a scope's part name)
#: and its part
_INDEX_VALUE, _INDEX_PART = Locator().located.schema.names

#: what a part's file name ends with: a mapping holds a table's parts in file-name order (``{table}@{part}.arrow``),
#: and a lookup's answer keeps that order
_PART_FILE_SUFFIX: Final = ".arrow"


@dataclass(frozen=True, slots=True)
class _Probed:
    """what a lookup probed: the table's rows read and the parts they are, by name.

    :ivar parts: the parts probed, in the version's file order; empty for a table held whole or one part read whole
    :ivar rows: the rows probed
    """

    parts: tuple[str, ...]
    rows: int


def _spelled(column: pa.ChunkedArray | pa.Array, cast: str | None, held: pa.DataType) -> pa.ChunkedArray | pa.Array:
    """an asked key column as the copy holds it: spelled as a lookup spells its asked keys
    (:func:`~threetears.core.arrow_keys.rows_found`: a column held as text compared by value in its one stored
    spelling) and cast to the held type, so its text is the text the copy cut its parts by.

    :param column: the asked column
    :ptype column: pa.ChunkedArray | pa.Array
    :param cast: its SQL type when compared by value; None for none
    :ptype cast: str | None
    :param held: the copy's Arrow type of the column
    :ptype held: pa.DataType
    :return: the column, of the held type
    :rtype: pa.ChunkedArray | pa.Array
    """
    if cast is not None and (pa.types.is_string(held) or pa.types.is_large_string(held)):
        if cast in CANONICAL_CASTS:
            column = canonical_texts(column, cast)
        elif cast == "timestamptz":
            column = stored_instants(column)
    return column.cast(held)


def _scope_parts(version: Any, lookup: _Lookup, keys: pa.Table, held: pa.Schema) -> pa.Array:
    """each asked key's scope, as its parts are named (``copy_parts.part_name``): by the scope column the key holds,
    else through the version's locator index (``__located__<table>``, located as the apply locates a key,
    ``copy_parts.parts_of_keys``); null for a key whose locator value the copy never held, which no part holds.

    :param version: the version mapped
    :ptype version: MappedVersion
    :param lookup: the lookup, its table scoped
    :ptype lookup: _Lookup
    :param keys: the asked keys
    :ptype keys: pa.Table
    :param held: the table's schema as the copy holds it
    :ptype held: pa.Schema
    :return: each key's scope's part name, a key's at its row number
    :rtype: pa.Array
    """
    casts = dict(lookup.casts)
    assert lookup.scope is not None  # noqa: S101 -- asked only of a scoped table
    if lookup.scope in lookup.key:
        column = lookup.scope
        rule = PartRule(lookup.table, (column,), scope_column=column)
        located = None
    else:
        assert lookup.locator is not None  # noqa: S101 -- _lookup_in_worker refuses a lookup naming neither
        column = lookup.locator
        rule = PartRule(lookup.table, (column,), scope_column=lookup.scope, locator=column)
        index = version.tables.get(f"{_LOCATED}{lookup.table}")
        # the locator's parts side by side, as the apply maps them (``shared_copy._locator_of``): sized by the
        # table's locator values (a race a row), never by its rows
        located = Locator() if index is None else Locator(index)
    asked = pa.table({column: _spelled(keys.column(column), casts.get(column), held.field(column).type)})
    return parts_of_keys(rule, asked, located)


def _packs_of(version: Any, table: str, scopes: Sequence[str]) -> list[str]:
    """the packs (``copy_parts.pack_name``) holding any of ``scopes``, through the table's packs index
    (``__packed__<table>``: each packed scope's part name and its pack); none when it packs nothing.

    :param version: the version mapped
    :ptype version: MappedVersion
    :param table: the table
    :ptype table: str
    :param scopes: the scopes' part names
    :ptype scopes: Sequence[str]
    :return: the packs, each once
    :rtype: list[str]
    """
    index = version.tables.get(f"{_PACKED}{table}")
    if index is None or not index.num_rows:
        return []
    named = index.filter(pc.is_in(index.column(_INDEX_VALUE), value_set=pa.array(scopes, pa.string())))
    packs: list[str] = pc.unique(named.column(_INDEX_PART)).to_pylist()
    return packs


def _probed_parts(version: Any, lookup: _Lookup, keys: pa.Table, held: pa.Schema) -> list[str]:
    """the parts of a scoped table that may hold the asked keys, by name, never by their rows: each asked scope's own
    parts (its part, or its per-run parts, found by bisecting the sorted names), the packs holding an asked scope, and
    a part holding the whole table in a version cut otherwise (``copy_parts.WHOLE_PART``). Of a scope's per-run parts,
    with the run column asked, only those whose run list (decoded once with the mapping, ``TableParts.runs``) holds
    one of that scope's asked runs; a part with no run list (written before the lists, or a part a scope under the
    tier floor) is probed as its scope's.

    :param version: the version mapped
    :ptype version: MappedVersion
    :param lookup: the lookup, its table scoped
    :ptype lookup: _Lookup
    :param keys: the asked keys
    :ptype keys: pa.Table
    :param held: the table's schema as the copy holds it
    :ptype held: pa.Schema
    :return: the parts, in the version's file order
    :rtype: list[str]
    """
    parts = version.parts[lookup.table]
    scopes = _scope_parts(version, lookup, keys, held)
    # one Python string a scope asked, never one a key
    asked: list[str] = pc.unique(scopes.drop_null()).to_pylist()
    runs = None
    if lookup.run is not None and lookup.run in lookup.key:
        run = lookup.run
        runs = _spelled(keys.column(run), dict(lookup.casts).get(run), held.field(run).type).cast(pa.int64())
    probed: set[str] = set()
    names = parts.names
    for scope in asked:
        scope_runs = None if runs is None else pc.unique(runs.filter(pc.equal(scopes, scope)))
        # a scope's parts sort together, its own part first (``VA``, then ``VA-r...``); another scope sharing the
        # prefix (``VAX``) sorts among them and is passed over by its name
        at = bisect.bisect_left(names, scope)
        while at < len(names) and names[at].startswith(scope):
            name = names[at]
            at += 1
            if name != scope and tier_scope(name) != scope:
                continue
            listed = parts.runs.get(name)
            if (
                scope_runs is None
                or listed is None
                or pc.any(pc.is_in(listed.column("run"), value_set=scope_runs)).as_py()
            ):
                probed.add(name)
    if any(is_pack(name) for name in names):
        probed.update(_packs_of(version, lookup.table, asked))
    if WHOLE_PART in parts.rows:
        probed.add(WHOLE_PART)
    return sorted(probed, key=lambda name: name + _PART_FILE_SUFFIX)


def _lookup_in_worker(context: JobContext, lookup: _Lookup) -> tuple[int, _Probed]:
    """a keyed lookup in its worker: the parts of the version's table that may hold the handed keys probed by them
    (each key column compared as :func:`~threetears.core.arrow_keys.rows_found` compares it), the rows found written
    as the answer.

    **Which rows are probed.** A table with no scope is one part, read whole. A scoped table's keys name their scopes
    (by the scope column, or through the locator index) and, with its run column, their runs: only the parts those
    scopes and runs name are probed (:func:`_probed_parts`), so a lookup costs its keys and their parts, never the
    table. Why: the whole table was probed here for every lookup (a 9M-row table for 5 keys), a scan on the serving
    path (``design-copy-writes-only-what-changed.md``, order C9). The parts are chosen in this worker, never the
    serving process: a run list's match is CPU, small but per part.

    :param context: the job's context
    :ptype context: JobContext
    :param lookup: the lookup
    :ptype lookup: _Lookup
    :return: the rows found and what was probed
    :rtype: tuple[int, _Probed]
    :raises LookupError: when the version holds no such table
    :raises ValueError: for a table held in parts asked by keys naming neither its scope nor its locator column
    """
    if context.version is None or context.tables is None:
        raise ValueError("a copy lookup reads a version and is handed its keys")
    version = context.version
    rows = version.tables.get(lookup.table)
    if rows is None:
        raise LookupError(f"the copy's version {version.name} holds no table {lookup.table!r}")
    keys = context.tables.tables[_KEYS]
    held = version.parts.get(lookup.table)
    if lookup.scope is None or held is None or held.names == (WHOLE_PART,):
        # a table held as one part has no smaller unit to read: a table with no scope, or one a version holds whole
        # or as its one part (published by other than the copy's apply, which cuts every scoped table a part a scope
        # at every size, ``copy_parts``)
        probed = _Probed((), rows.num_rows)
    else:
        if lookup.scope not in lookup.key and (lookup.locator is None or lookup.locator not in lookup.key):
            # refused, never read whole (the owner's ruling, 2026-12-07): a clear or a load's partition by a prefix of
            # the key that leaves out the scope (key ``(geo_id, state)``, prefix ``geo_id``) reached every state's
            # parts, the whole table, on every pass that read it. The pass that asks it fails loudly and keeps what
            # it asked queued; nothing is read in its place
            raise ValueError(
                f"a read of {lookup.table!r} by {list(lookup.key)} names neither its scope column {lookup.scope!r} "
                f"nor its locator column ({lookup.locator!r}), so no part can be told from its keys, and the table "
                f"is never read whole in their place: a clear or a load's partition on a table split by "
                f"{lookup.scope!r} names {lookup.scope!r}; a table keyed without {lookup.scope!r} gives CopyQueries "
                "its locator column (locators=)"
            )
        parts = version.parts[lookup.table]
        names = _probed_parts(version, lookup, keys, rows.schema)
        held = [parts.rows[name] for name in names]
        # the chosen parts side by side (no buffer copied) under the table's own schema, as the whole table was
        rows = (pa.concat_tables(held) if held else rows.schema.empty_table()).replace_schema_metadata(
            rows.schema.metadata
        )
        probed = _Probed(tuple(names), rows.num_rows)
    found = rows_found(rows, keys, lookup.key, dict(lookup.casts))
    return _write_answer(context, _batches(found)), probed


def query_job(context: JobContext, ticket: int, query: _Query) -> tuple[int, int, _Probed | None]:
    """a query in its worker: DuckDB over the leased version, the answer written into the result slot as Arrow.

    :param context: the job's context: the version, the handed tables, the result slot
    :ptype context: JobContext
    :param ticket: the query's ticket on the cancel board
    :ptype ticket: int
    :param query: the query
    :ptype query: _Query
    :return: the rows answered, this worker's pid, and what a lookup probed (None for a query)
    :rtype: tuple[int, int, _Probed | None]
    :raises _QueryStopped: when its caller stopped it, before it started or while it ran
    """
    setup = _SETUP
    if setup is None:
        raise RuntimeError("a copy query runs in a CopyQueries worker")
    if _cancelled(setup.board, ticket):
        raise _QueryStopped("the query was stopped before it started: its caller cancelled it or its timeout passed")
    if query.lookup is not None:
        found, probed = _lookup_in_worker(context, query.lookup)
        return found, os.getpid(), probed
    connection = _connected(context, setup.threads, query.prepare)
    done = threading.Event()
    watcher = threading.Thread(
        target=_watch, args=(setup.board, ticket, connection, done), name="copy-query-watch", daemon=True
    )
    watcher.start()
    try:
        if query.declared is not None:
            answer = query.declared(connection, query.binds)
        else:
            answer = connection.execute(query.sql, list(query.binds))
        rows = _write_answer(context, _batches(answer))
    except Exception as exc:
        if _cancelled(setup.board, ticket):
            # DuckDB's interrupt surfaces as its InterruptException, or as an Arrow error from the reader mid-stream
            raise _QueryStopped("the query was stopped: its caller cancelled it or its timeout passed") from exc
        raise
    finally:
        done.set()
        watcher.join()
        connection.close()
    return rows, os.getpid(), None


class QueryAnswer:
    """a query's answer: its rows mapped from the shared result the worker wrote, zero-copy, until :meth:`close`.

    A table kept past the close (a slice, a column) keeps its files (``MappedSegment``'s pin): the store counts them
    until the last buffer goes.

    :ivar table: the rows
    :ivar version: the version the query read
    :ivar worker: the pid of the worker that answered
    :ivar probed_parts: a lookup's parts of its table the worker probed, by name, in the version's file order; empty for
        a query, and for a table with no scope (its one part read whole)
    :ivar probed_rows: the rows of its table a lookup probed (the parts' rows); 0 for a query
    """

    def __init__(
        self,
        table: pa.Table,
        version: str,
        worker: int,
        segment: MappedSegment | None,
        probed_parts: tuple[str, ...] = (),
        probed_rows: int = 0,
    ) -> None:
        self.table = table
        self.version = version
        self.worker = worker
        self.probed_parts = probed_parts
        self.probed_rows = probed_rows
        self._segment = segment

    def close(self) -> None:
        """let the answer's files go (removed once no table taken from them is held). Blocking: removes files; call
        it on a thread (:meth:`aclose`), never the event loop.

        :return: nothing
        :rtype: None
        """
        if self._segment is not None:
            self._segment.close()

    async def aclose(self) -> None:
        """:meth:`close`, on a thread.

        :return: nothing
        :rtype: None
        """
        if self._segment is not None:
            await asyncio.to_thread(self._segment.close)

    async def __aenter__(self) -> QueryAnswer:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()


@dataclass(frozen=True, slots=True)
class QueryStatus:
    """a pool's counts, each written only by its pool on the event loop.

    :ivar workers: the worker processes
    :ivar admitted: queries admitted now (waiting for a worker, or running)
    :ivar answered: queries answered
    :ivar failed: queries that raised (their SQL, their declared function, or their worker's death)
    :ivar stopped: queries stopped by their caller (cancelled, or past their timeout)
    :ivar timed_out: of those, the ones past their timeout
    :ivar died: queries failed by their worker's death
    :ivar refused: queries refused at once (``wait=False``)
    """

    workers: int
    admitted: int
    answered: int
    failed: int
    stopped: int
    timed_out: int
    died: int
    refused: int


def _picklable(what: str, value: object) -> None:
    """raise unless ``value`` pickles (a module-level function, sent to the worker by name).

    :param what: what it is, for the error
    :ptype what: str
    :param value: the function
    :ptype value: object
    :return: nothing
    :rtype: None
    :raises ValueError: when it does not pickle
    """
    try:
        pickle.dumps(value)
    except (pickle.PicklingError, TypeError, AttributeError) as exc:
        raise ValueError(f"{what} must be a module-level function, sent to the worker by name: {exc}") from exc


def _checked_binds(binds: Sequence[Any]) -> tuple[Any, ...]:
    """a query's binds, each a scalar, at most :data:`_MAX_BINDS`.

    :param binds: the binds
    :ptype binds: Sequence[Any]
    :return: them, as a tuple
    :rtype: tuple[Any, ...]
    :raises ValueError: for too many, or one that is not a scalar
    """
    if len(binds) > _MAX_BINDS:
        raise ValueError(f"a query takes at most {_MAX_BINDS} binds; hand rows as a table (tables=), not binds")
    for value in binds:
        if not isinstance(value, _SCALARS):
            raise ValueError(f"a query's bind is a scalar, not {type(value).__name__}; hand rows as a table (tables=)")
    return tuple(binds)


def _checked_args(args: Sequence[Any]) -> tuple[Any, ...]:
    """a job's arguments: scalars, tuples of them, a declared shape (a frozen dataclass: a table's columns) or a
    module-level function, at most :data:`_MAX_JOB_VALUES` values counted through the tuples.

    :param args: the arguments
    :ptype args: Sequence[Any]
    :return: them, as a tuple
    :rtype: tuple[Any, ...]
    :raises ValueError: for too many values, or one that is rows (a list, a table, an array) or does not pickle
    """
    count = 0
    pending: list[Any] = list(args)
    while pending:
        value = pending.pop()
        count += 1
        if count > _MAX_JOB_VALUES:
            raise ValueError(f"a job takes at most {_MAX_JOB_VALUES} values; hand rows as a table (tables=)")
        if isinstance(value, _SCALARS):
            continue
        if isinstance(value, tuple):
            pending.extend(value)
            continue
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            continue
        if callable(value) and not isinstance(value, type):
            _picklable("a job's function argument", value)
            continue
        raise ValueError(
            f"a job's argument is a scalar, a tuple, a declared shape or a function, not {type(value).__name__}; "
            "hand rows as a table (tables=)"
        )
    return tuple(args)


def _version_mark(store: SharedArrowStore, version: str) -> int | None:
    """the mark of the change a version holds, read off its one-row mark file (:data:`MARK_TABLE`); None for a
    version published with none. Blocking (IO): run it on a thread, the version held.

    :param store: the store
    :ptype store: SharedArrowStore
    :param version: the version
    :ptype version: str
    :return: the mark
    :rtype: int | None
    """
    held = version_files(store.root, version).get(f"{MARK_TABLE}.arrow")
    if held is None:
        return None
    with pa.memory_map(str(held.path), "r") as source:
        marks = ipc.open_file(source).read_all().column("mark")
    return None if len(marks) == 0 or marks[0].as_py() is None else int(marks[0].as_py())


class CopyVersion:
    """a version of the copy held for a reader, with the mark of the change it holds: metadata alone, no cursor and no
    DuckDB (:meth:`CopyQueries.current`). Its jobs and lookups name it (``version=name``); the version is not retired
    until it is closed.

    :ivar name: the version
    :ivar mark: the mark of the change it holds; None for a version published with none
    """

    def __init__(self, lease: SharedLease, mark: int | None) -> None:
        self.name: str = lease.version.name
        self.mark = mark
        self._lease = lease

    async def aclose(self) -> None:
        """let the version go, on a thread (its release sweeps the store); a cancel lets the release finish.

        :return: nothing
        :rtype: None
        """
        await asyncio.shield(asyncio.ensure_future(asyncio.to_thread(self._lease.release)))

    async def __aenter__(self) -> CopyVersion:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()


def _released(lease: SharedLease) -> None:
    """let a lease go on a thread, never the event loop (its release sweeps the store), logging a failure.

    :param lease: the lease
    :ptype lease: SharedLease
    :return: nothing
    :rtype: None
    """
    releasing = asyncio.get_running_loop().run_in_executor(None, lease.release)
    releasing.add_done_callback(_said_if_failed)


def _said_if_failed(done: asyncio.Future[Any]) -> None:
    """contain what a lease's release raised, so it is logged and counted.

    :param done: the release, done
    :ptype done: asyncio.Future[Any]
    :return: nothing
    :rtype: None
    """
    failed = None if done.cancelled() else done.exception()
    if isinstance(failed, Exception):
        contain(failed, log=log, what="a copy query's version lease could not be released")


def _release_when_leased(leasing: asyncio.Future[SharedLease]) -> None:
    """a lease its caller stopped waiting for: let go once taken.

    :param leasing: the lease being taken, done
    :ptype leasing: asyncio.Future[SharedLease]
    :return: nothing
    :rtype: None
    """
    if not leasing.cancelled() and leasing.exception() is None:
        _released(leasing.result())


def _pass_on(baton: asyncio.Future[None]) -> None:
    """give the next caller its turn to ask for a worker.

    :param baton: this caller's baton
    :ptype baton: asyncio.Future[None]
    :return: nothing
    :rtype: None
    """
    if not baton.done():
        baton.set_result(None)


class CopyQueries:
    """queries over a copy's versions, each run in a query worker process and answered in shared Arrow.

    Make it as the pod starts, or on a thread: its pool starts the fork server its workers are forked by. Every
    method is called on one event loop.

    :param store: the store the copy's versions are published in (``SharedCopyBackend.store``)
    :ptype store: SharedArrowStore
    :param workers: the worker processes; None for :func:`query_workers`
    :ptype workers: int | None
    :param prepare: run on each query's connection after its tables are views: a module-level function taking the
        connection (a product's views over the copy); None for none
    :ptype prepare: Callable[[duckdb.DuckDBPyConnection], object] | None
    :param declared: the declared queries (:meth:`run_named`), by name: module-level functions taking the connection
        and the binds, answering a ``pyarrow.Table`` or ``RecordBatchReader``
    :ptype declared: Mapping[str, Callable[[duckdb.DuckDBPyConnection, Sequence[Any]], Any]]
    :param max_waiting: the queries admitted beyond those running (:data:`_MAX_WAITING`)
    :ptype max_waiting: int
    :param timeout: each query's timeout by default, waiting and running
        (:data:`~threetears.core.config.DEFAULT_COPY_QUERY_TIMEOUT_SECONDS`)
    :ptype timeout: float
    :param private_bytes: a worker holding more private memory than this after a query is replaced
    :ptype private_bytes: int
    :param threads: DuckDB's threads in each worker (:data:`_QUERY_THREADS`)
    :ptype threads: int
    :param preload: modules the workers hold from their start (the prepare hook's and the declared queries')
    :ptype preload: Sequence[str]
    :param locators: each scoped table keyed without its scope column, and its locator column (a key column naming one
        scope value: ``copy_parts.PartDeclaration.locators``, the copy's own): a keyed read of such a table by its
        key (``copy_reads.QueriedReads``) finds its parts through it (:meth:`lookup`'s ``locator``). Held read-only
    :ptype locators: Mapping[str, str]
    :raises ValueError: for a prepare hook or a declared query that is not a module-level function, or a bound past the
        cancel board's slots
    """

    def __init__(
        self,
        store: SharedArrowStore,
        *,
        workers: int | None = None,
        prepare: Callable[[Any], object] | None = None,
        declared: Mapping[str, Callable[[Any, Sequence[Any]], Any]] = EMPTY,
        max_waiting: int = _MAX_WAITING,
        timeout: float = DEFAULT_COPY_QUERY_TIMEOUT_SECONDS,
        private_bytes: int = _QUERY_PRIVATE_BYTES,
        threads: int = _QUERY_THREADS,
        preload: Sequence[str] = (),
        locators: Mapping[str, str] = EMPTY,
    ) -> None:
        count = query_workers() if workers is None else workers
        if count < 1 or max_waiting < 0 or count + max_waiting >= _BOARD_SLOTS:
            raise ValueError(f"a copy query pool holds 1 to {_BOARD_SLOTS - 1} queries: {count} + {max_waiting}")
        if prepare is not None:
            _picklable("a copy query's prepare hook", prepare)
        for name, function in declared.items():
            _picklable(f"the declared query {name!r}", function)
        self._store = store
        self._workers = count
        self._locators: Mapping[str, str] = frozen(locators)
        self._prepare = prepare
        self._declared = frozen(declared)
        self._timeout = timeout
        #: the cancel board, shared with every worker the pool forks (its initializer's argument)
        self._board = multiprocessing.RawArray(ctypes.c_int64, _BOARD_SLOTS)
        #: one pool a worker: a process pool fails every job it runs when one of its processes dies, so one pool of
        #: N workers lost N queries to one crash; a pool of one loses only its own
        self._pools = tuple(
            SharedArrowPool(
                store,
                workers=1,
                private_bytes=private_bytes,
                name=f"copy query {index}",
                initializer=_worker_start,
                initargs=(self._board, threads),
                preload=(__name__, *_FOLLOWER_JOBS, *preload),
                process_name=_QUERY_PROCESS_NAME,
            )
            for index in range(count)
        )
        self._free = _FreeWorkers(count)
        #: the queries admitted at once; its waiters are served in the order they came
        self._room = asyncio.Semaphore(count + max_waiting)
        #: the last caller's baton: the next caller asks for a worker once it is passed (:meth:`_answer`)
        self._baton: asyncio.Future[None] | None = None
        self._ticket = 0
        self._admitted_now = 0
        self._answered = 0
        self._failed = 0
        self._stopped = 0
        self._timed_out = 0
        self._died = 0
        self._refused = 0

    @property
    def workers(self) -> int:
        """the worker processes.

        :return: the count
        :rtype: int
        """
        return self._workers

    @property
    def locators(self) -> Mapping[str, str]:
        """each scoped table keyed without its scope column, and its locator column (``locators=``), read-only.

        :return: table -> its locator column
        :rtype: Mapping[str, str]
        """
        return self._locators

    def status(self) -> QueryStatus:
        """the pool's counts.

        :return: them
        :rtype: QueryStatus
        """
        return QueryStatus(
            workers=self._workers,
            admitted=self._admitted_now,
            answered=self._answered,
            failed=self._failed,
            stopped=self._stopped,
            timed_out=self._timed_out,
            died=self._died,
            refused=self._refused,
        )

    async def run(
        self,
        sql: str,
        binds: Sequence[Any] = (),
        *,
        tables: Mapping[str, pa.Table] | None = None,
        version: str | None = None,
        timeout: float | None = None,
        reader: bool = True,
        wait: bool = True,
    ) -> QueryAnswer:
        """run SQL over a version of the copy in a query worker.

        :param sql: the query, with ``?`` binds
        :ptype sql: str
        :param binds: its binds, scalars (at most :data:`_MAX_BINDS`)
        :ptype binds: Sequence[Any]
        :param tables: tables handed to it, registered under their names (keys to join): cross as shared Arrow
        :ptype tables: Mapping[str, pa.Table] | None
        :param version: the version it reads; None for the one current now
        :ptype version: str | None
        :param timeout: the longest it may wait and run; None for the pool's
        :ptype timeout: float | None
        :param reader: a client waits on it (given the next free worker ahead of background queries); False for
            background work
        :ptype reader: bool
        :param wait: wait for room when the pool has admitted all it holds; False to refuse at once
        :ptype wait: bool
        :return: the answer; the caller closes it
        :rtype: QueryAnswer
        :raises LookupError: when nothing is published, or the version named is gone
        :raises QueryTimeout: past its timeout (its worker's query stopped)
        :raises QueryWorkerDied: when its worker died
        :raises QueryPoolFull: refused at once (``wait=False``)
        :raises Exception: what the query raised in its worker (DuckDB's error for bad SQL)
        """
        query = _Query(sql=sql, declared=None, binds=_checked_binds(binds), prepare=self._prepare)
        return await self._answer(query, tables, version, timeout, reader, wait)

    async def run_named(
        self,
        name: str,
        binds: Sequence[Any] = (),
        *,
        tables: Mapping[str, pa.Table] | None = None,
        version: str | None = None,
        timeout: float | None = None,
        reader: bool = True,
        wait: bool = True,
    ) -> QueryAnswer:
        """run a declared query over a version of the copy in a query worker. As :meth:`run`, the query named.

        :param name: the declared query
        :ptype name: str
        :param binds: its binds, scalars
        :ptype binds: Sequence[Any]
        :param tables: as :meth:`run`
        :ptype tables: Mapping[str, pa.Table] | None
        :param version: as :meth:`run`
        :ptype version: str | None
        :param timeout: as :meth:`run`
        :ptype timeout: float | None
        :param reader: as :meth:`run`
        :ptype reader: bool
        :param wait: as :meth:`run`
        :ptype wait: bool
        :return: the answer; the caller closes it
        :rtype: QueryAnswer
        :raises KeyError: for a query not declared
        :raises Exception: as :meth:`run`
        """
        declared = self._declared.get(name)
        if declared is None:
            raise KeyError(f"no copy query is declared as {name!r}: {sorted(self._declared)}")
        query = _Query(sql=None, declared=declared, binds=_checked_binds(binds), prepare=self._prepare)
        return await self._answer(query, tables, version, timeout, reader, wait)

    async def _answer(
        self,
        query: _Query,
        tables: Mapping[str, pa.Table] | None,
        version: str | None,
        timeout: float | None,
        reader: bool,
        wait: bool,
    ) -> QueryAnswer:
        """admit the query, lease its version, ask for a worker in its caller's turn, and map its answer; a caller
        that stops waiting marks its ticket stopped.

        Nothing here waits before the ticket and the baton are taken, so they are in the order callers called.
        """
        if not wait and self._room.locked():
            self._refused += 1
            raise QueryPoolFull(
                f"the copy's query pool has admitted all it holds ({self._workers} running and waiting)"
            )
        self._ticket += 1
        ticket = self._ticket
        before = self._baton
        baton: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._baton = baton
        limit = self._timeout if timeout is None else timeout
        asked = False
        clock = asyncio.timeout(limit)
        try:
            async with clock, self._admitted():
                lease = await self._leased(version)
                try:
                    if before is not None:
                        await asyncio.shield(before)
                    # asked for in this caller's turn, then the turn passed: the next caller wakes only after this
                    # one has asked for its worker
                    taking = self._free.take(reader)
                    _pass_on(baton)
                    asked = True
                    worker = await self._taken(taking)
                    try:
                        answered = await self._pools[worker].run(
                            query_job,
                            ticket,
                            query,
                            read=lease.version.name,
                            tables=tables,
                            result_pieces=_ANSWER_PIECE_BYTES,
                        )
                    finally:
                        # a stopped query's worker is interrupted within milliseconds: the next query given it waits
                        # in its pool for that
                        self._free.give(worker)
                finally:
                    _released(lease)
        except TimeoutError as exc:
            if not clock.expired():
                self._failed += 1
                raise
            self._stop(ticket, asked)
            self._timed_out += 1
            raise QueryTimeout(
                f"the copy query waited and ran past its {limit} s timeout; its worker's query was stopped"
            ) from exc
        except asyncio.CancelledError:
            self._stop(ticket, asked)
            raise
        except BrokenProcessPool as exc:
            self._died += 1
            self._failed += 1
            raise QueryWorkerDied(
                "the copy query's worker died (killed, or out of memory) while it ran; the worker is replaced and "
                "the query was not run again"
            ) from exc
        except Exception:
            self._failed += 1
            raise
        finally:
            if not baton.done():
                # stopped before its turn to ask: the turn passes on once the caller before it has asked
                if before is None or before.done():
                    _pass_on(baton)
                else:
                    before.add_done_callback(lambda _: _pass_on(baton))
        return self._mapped(answered.value, answered.segment, lease.version.name)

    def _mapped(
        self, value: tuple[int, int, _Probed | None], segment: MappedSegment | None, version: str
    ) -> QueryAnswer:
        """the answer the worker wrote, its files' tables side by side (no buffer copied).

        :param value: the job's rows, pid, and what a lookup probed
        :ptype value: tuple[int, int, _Probed | None]
        :param segment: the answer's files, mapped
        :ptype segment: MappedSegment | None
        :param version: the version read
        :ptype version: str
        :return: the answer
        :rtype: QueryAnswer
        """
        if segment is None:
            raise RuntimeError("a copy query's worker wrote no answer")
        files = sorted(name for name in segment.tables if name.startswith(_ANSWER))
        table = pa.concat_tables([segment.tables[name] for name in files])
        _, worker, probed = value
        self._answered += 1
        if probed is None:
            return QueryAnswer(table, version, worker, segment)
        return QueryAnswer(table, version, worker, segment, probed.parts, probed.rows)

    def _stop(self, ticket: int, asked: bool) -> None:
        """mark a query its caller stopped on the cancel board: its worker interrupts it, or refuses it at its start.

        :param ticket: the query's ticket
        :ptype ticket: int
        :param asked: whether it asked for a worker (a query that never did needs no mark)
        :ptype asked: bool
        :return: nothing
        :rtype: None
        """
        self._stopped += 1
        if asked:
            self._board[ticket % _BOARD_SLOTS] = ticket

    @contextlib.asynccontextmanager
    async def _admitted(self) -> AsyncIterator[None]:
        """the query's room in the pool, held while it waits for a worker and runs; callers waiting for room are
        served in the order they came.

        :return: a context manager holding the room
        :rtype: AsyncIterator[None]
        """
        await self._room.acquire()
        self._admitted_now += 1
        try:
            yield
        finally:
            self._admitted_now -= 1
            self._room.release()

    async def _leased(self, version: str | None) -> SharedLease:
        """a lease on the version named, or the current one, taken on a thread (it locks the version's directory). A
        caller that stops waiting meanwhile has it let go once taken.

        :param version: the version; None for the current one
        :ptype version: str | None
        :return: the lease
        :rtype: SharedLease
        :raises LookupError: when nothing is published, or the version named is gone
        """
        leasing = asyncio.ensure_future(asyncio.to_thread(self._store.lease, version))
        try:
            return await asyncio.shield(leasing)
        except asyncio.CancelledError:
            leasing.add_done_callback(_release_when_leased)
            raise

    async def _taken(self, taking: asyncio.Future[int]) -> int:
        """the worker given to a query; one given as its caller stopped waiting goes back.

        :param taking: the worker asked for
        :ptype taking: asyncio.Future[int]
        :return: the worker's index
        :rtype: int
        """
        try:
            return await taking
        except asyncio.CancelledError:
            if taking.done() and not taking.cancelled():
                self._free.give(taking.result())
            raise

    async def run_job(
        self,
        job: Callable[[Any, Sequence[Any]], Any],
        args: Sequence[Any] = (),
        *,
        tables: Mapping[str, pa.Table] | None = None,
        version: str | None = None,
        timeout: float | None = None,
        reader: bool = False,
        wait: bool = True,
    ) -> QueryAnswer:
        """run a job over a version of the copy in a query worker: a module-level function given the version's
        connection (its tables views, ``tables`` registered) and its arguments, answering a ``pyarrow.Table`` or
        ``RecordBatchReader``, as a declared query does (:meth:`run_named`), named at the call.

        :param job: the job, a module-level function (sent to the worker by name)
        :ptype job: Callable[[duckdb.DuckDBPyConnection, Sequence[Any]], Any]
        :param args: its arguments (:func:`_checked_args`): its own values, never rows
        :ptype args: Sequence[Any]
        :param tables: as :meth:`run`
        :ptype tables: Mapping[str, pa.Table] | None
        :param version: as :meth:`run`
        :ptype version: str | None
        :param timeout: as :meth:`run`
        :ptype timeout: float | None
        :param reader: as :meth:`run`; background work by default
        :ptype reader: bool
        :param wait: as :meth:`run`
        :ptype wait: bool
        :return: the answer; the caller closes it
        :rtype: QueryAnswer
        :raises ValueError: for a job that is not a module-level function, or arguments that are rows
        :raises Exception: as :meth:`run`
        """
        _picklable("a copy job", job)
        query = _Query(sql=None, declared=job, binds=_checked_args(args), prepare=None)
        return await self._answer(query, tables, version, timeout, reader, wait)

    async def current(self) -> CopyVersion:
        """the version current now, leased, with the mark of the change it holds: no DuckDB and no cursor here, its
        lease and its mark file read on a thread. The caller closes it (:meth:`CopyVersion.aclose`).

        :return: the version
        :rtype: CopyVersion
        :raises LookupError: when nothing is published
        """
        lease = await self._leased(None)
        try:
            mark = await asyncio.shield(
                asyncio.ensure_future(asyncio.to_thread(_version_mark, self._store, lease.version.name))
            )
        except BaseException:
            _released(lease)
            raise
        return CopyVersion(lease, mark)

    async def lookup(
        self,
        table: str,
        keys: pa.Table,
        key: Sequence[str],
        *,
        scope: str | None,
        run: str | None,
        locator: str | None,
        version: str | None = None,
        timeout: float | None = None,
        reader: bool = True,
        casts: Mapping[str, str] = EMPTY,
    ) -> QueryAnswer:
        """the rows of ``table`` whose key ``keys`` names, by Arrow's hash kernels, in a query worker, however few the
        keys.

        Each key column is compared as the copy holds it, the asked keys cast to its type there; one the copy holds as
        text though its type is not (a ``NUMERIC``, a UUID, an instant: ``schema_backed.rail_text``) is compared by
        value when ``casts`` names its SQL type (``FollowedTable.key_cast``), the asked keys spelled in the worker as
        the copy stores that column (:func:`_compared`; the copy's backend keeps it so, ``canonical`` and ``instants``):
        a key spelled ``1.50`` finds the row a change wrote as ``1.5`` or ``1.50``.

        Why no inline path (Pace, 2026-11-25): a lookup in the serving process lost to the worker's round trip at every
        key count and table size measured (``scripts/measure-copy-lookup-cutoff.py``, 2026-11-25, macOS arm64, CPU ms
        of the serving process, a table in 51 state parts): inline 18.5 / 24.9 / 55.4 at one key for 20k / 200k / 2M
        rows, against a round trip of 8.6 / 9.2 / 11.3, flat in the keys (9.9 to 13.4 at 10k keys). Mapping the part
        files and probing every row is the table's cost, not the lookup's; inline could win only over a small table
        kept mapped between lookups, which is not built.

        **Only the keys' parts are probed** (``design-copy-writes-only-what-changed.md``, order C9). The copy holds a
        scoped table a part per scope (and a per-run table's parts with their run lists); the worker probes only the
        parts the keys' scopes name, and of those, with ``run`` asked, only the parts whose run lists hold the keys'
        runs (:func:`_probed_parts`): rows probed are the keys' parts', never the table's (:attr:`QueryAnswer.
        probed_rows`). The table's shape is the caller's to say, from its definition, every time: ``scope``, ``run``
        and ``locator`` are never left to a default, since a default that read the whole table was the scan this
        replaced.

        :param table: the table
        :ptype table: str
        :param keys: the keys (``key``'s columns; others are not read)
        :ptype keys: pa.Table
        :param key: the key's columns
        :ptype key: Sequence[str]
        :param scope: the table's scope column (``copy_parts.PartRule.scope_column``: ``FollowedTable.scope``'s); None
            only for a table with no scope, held as one part and read whole
        :ptype scope: str | None
        :param run: its run column (``PartRule.run_column``); None for a table not cut by run. Asked in ``key``, only
            the parts whose run lists hold the keys' runs are probed
        :ptype run: str | None
        :param locator: its locator column (``PartRule.locator``): a key column naming one scope value, for keys
            without the scope column, found through the version's locator index; None for none
        :ptype locator: str | None
        :param version: the version read; None for the one current now
        :ptype version: str | None
        :param timeout: as :meth:`run`, for a lookup in a worker
        :ptype timeout: float | None
        :param reader: as :meth:`run`
        :ptype reader: bool
        :param casts: key column -> its SQL type, for the columns compared by value (:func:`_compared`); a column
            not named is compared as the copy holds it
        :ptype casts: Mapping[str, str]
        :return: the rows found, in their order in each part; the caller closes it
        :rtype: QueryAnswer
        :raises LookupError: when nothing is published, the version named is gone, or it holds no such table
        :raises KeyError: for a key column ``keys`` lacks
        :raises ValueError: for a table held in parts a scope, asked by keys holding neither its scope column nor its
            locator column: no part can be told from them, and the whole table is never read in their place
        """
        missing = sorted(set(key) - set(keys.column_names))
        if missing:
            raise KeyError(f"a lookup's keys lack its key columns: {missing}")
        named = keys.select(list(key))
        compared = tuple((column, casts[column]) for column in key if column in casts)
        lookup = _Lookup(table, tuple(key), compared, scope, run, locator)
        query = _Query(sql=None, declared=None, binds=(), prepare=None, lookup=lookup)
        return await self._answer(query, {_KEYS: named}, version, timeout, reader, True)

    async def close(self) -> None:
        """shut the workers down, waiting for them.

        :return: nothing
        :rtype: None
        """
        await asyncio.gather(*(pool.close() for pool in self._pools))


class _FreeWorkers:
    """the query workers free now, and the queries waiting for one: a client's query (``reader``) ahead of every
    background one waiting, first come first served within each. On the event loop alone; each tuple replaced whole.

    :param count: the workers
    :ptype count: int
    """

    def __init__(self, count: int) -> None:
        self._free = tuple(range(count))
        self._readers: tuple[asyncio.Future[int], ...] = ()
        self._background: tuple[asyncio.Future[int], ...] = ()

    def take(self, reader: bool) -> asyncio.Future[int]:
        """a worker for a query: given now when one is free, else when one is given back.

        :param reader: whether a client waits on the query
        :ptype reader: bool
        :return: the worker's index, once given
        :rtype: asyncio.Future[int]
        """
        taking: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        if self._free:
            taking.set_result(self._free[0])
            self._free = self._free[1:]
        elif reader:
            self._readers = (*self._readers, taking)
        else:
            self._background = (*self._background, taking)
        return taking

    def give(self, worker: int) -> None:
        """a worker done with its query: to the first query waiting (a reader's first), else free. A query whose
        caller stopped waiting is passed over.

        :param worker: the worker's index
        :ptype worker: int
        :return: nothing
        :rtype: None
        """
        while self._readers:
            waiting, self._readers = self._readers[0], self._readers[1:]
            if not waiting.done():
                waiting.set_result(worker)
                return
        while self._background:
            waiting, self._background = self._background[0], self._background[1:]
            if not waiting.done():
                waiting.set_result(worker)
                return
        self._free = (*self._free, worker)
