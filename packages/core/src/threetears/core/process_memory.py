"""A process's own memory report: what it holds, by named bucket, and the job it is running, once a minute.

**Why** (2026-12-06): a pod of many processes (a serving process, a fork server, compute, query, apply and copy
workers) was watched for a week by samplers outside it, which could only say which process was big. A serving process
rose 2.8 -> 4.9 GiB in three minutes at cold start and nothing said what held it. So every pod process reports its
own memory: a daemon thread (:class:`MemoryReporter`) samples its resident memory every few seconds (one tiny file
read) for the high-water, and once a minute reads its buckets and emits one gauge per bucket, labelled by the
process's role (never its pid: a bounded label), and ONE info log line with every bucket in MiB, the role, the pid,
the job running now, the largest job since the last report and the high-water resident since it.

**The buckets** (each absent, never zero-faked, where this process cannot read it):

- from ``/proc/self/status`` (counters the kernel keeps, read whole in one small read): ``resident`` (``VmRSS``),
  ``anonymous`` (``RssAnon``: the process's own heap and stacks), ``file_mapped`` (``RssFile``) and
  ``shared_memory`` (``RssShmem``: the shared Arrow copy's files, which live in ``/dev/shm`` or a memory-backed
  ``emptyDir``, show here);
- from ``/proc/self/smaps_rollup``: ``proportional`` (``Pss``) and ``proportional_shared_memory`` (``Pss_Shmem``):
  this process's fair share of what it maps with others, so the pod's processes' sum is the pod's real use;
- glibc's ``mallinfo2`` (Linux with glibc alone): ``heap_in_use`` (``uordblks``), ``heap_free_held``
  (``fordblks``: freed, still held by the allocator), ``heap_mmapped`` (``hblkhd``);
- Arrow's default pool, when pyarrow is installed: ``arrow_allocated`` and ``arrow_peak``;
- Python: ``python_blocks`` (``sys.getallocatedblocks``: a count, not bytes);
- DuckDB: ``duckdb``, the sum of ``duckdb_memory()``'s ``memory_usage_bytes`` over the connections the process
  registered (:func:`register_duckdb`), present once one was.

**The holders** (2026-12-07). The buckets say what KIND of memory a process holds, not WHICH structure owns it: in
local run 16 the serving process's ``heap_mmapped`` went from 4 to 1,859 MiB with Arrow's pool at 1-306 MiB, and
nothing named the owner (Arrow tables built over a worker's reply bytes are outside the pool's count, and nothing in a
serving process runs as a named job). So every long-lived structure that holds rows or keys registers itself as a
named holder (:func:`register_holder`) with a function that answers its bytes now (and a count: rows, keys, files or
entries), from what its owner already keeps or can sum cheaply: never a walk per row or key. Each report asks every
holder once, and the log line carries them as ``holders`` (name -> MiB, count, and the part that holds most), largest
first, with one gauge (``threetears_process_holder_bytes``, labelled by role and holder). A holder is held weakly:
an owner let go is neither kept alive nor reported, and :func:`unregister_holders` drops it at its close. One that
raises is named under ``holders_failed`` and never breaks the report. :class:`ArrowHeld` measures what Arrow tables
keep alive: the distinct root buffers behind them, each counted once by address (a table over a worker's reply bytes
keeps the whole reply, whatever columns it selects), each table's roots remembered by identity so a table already seen
costs one lookup.

**Cheap.** Nothing walks Python's objects. The sample is one read of ``/proc/self/statm``; the report a few reads of
``/proc`` (the kernel's work, without the interpreter lock: a file read releases it), one ``ctypes`` call (which
releases it too), and one DuckDB statement per registered connection on the reporter's own cursor (DuckDB's Python
client releases the lock while a statement runs). Measured cost: see the module's test and the build's report.

**Never on an event loop.** The reporter runs on its own daemon thread; :meth:`MemoryReporter.report` refuses to run
on a thread running an event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import functools
import os
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Final, Protocol

from threetears.observe import BuildOnce, contain, get_logger
from threetears.observe.metrics import gauge

try:
    import pyarrow as pa

    _PYARROW = True
except ImportError:  # NOSILENT: pyarrow is an optional extra of core; without it the Arrow buckets are absent
    _PYARROW = False

try:
    import duckdb

    from threetears.core.utils.duckdb_module import release_default_threads

    # whichever module imports DuckDB first lets its default database's threads go: a thread a core, idle in every
    # process that imports it, ran a 64-core pool host out of pids (2026-11-25)
    release_default_threads()

    #: what a registered connection's read may raise: a connection closed under it, said and skipped
    _DUCKDB_ERRORS: tuple[type[Exception], ...] = (duckdb.Error,)
except ImportError:  # NOSILENT: DuckDB is optional; without it no process can register a connection
    _DUCKDB_ERRORS = ()

__all__ = [
    "ArrowHeld",
    "HolderSize",
    "MemoryReporter",
    "job_name",
    "job_running",
    "register_duckdb",
    "register_holder",
    "rss_anon_kib",
    "start_memory_report",
    "unregister_duckdb",
    "unregister_holders",
]

log = get_logger(__name__)

#: how often a process reports, seconds: once a minute
REPORT_SECONDS: Final = 60.0

#: how often its resident memory is sampled between reports, for the high-water, seconds
SAMPLE_SECONDS: Final = 5.0

#: bytes in a MiB, for the log line
_MIB: Final = float(1 << 20)

#: the page size ``/proc/self/statm`` counts in
_PAGE: Final = os.sysconf("SC_PAGE_SIZE")

#: the ``/proc/self/status`` fields read, and the bucket each is
_STATUS_FIELDS: Final = (
    ("VmRSS:", "resident"),
    ("RssAnon:", "anonymous"),
    ("RssFile:", "file_mapped"),
    ("RssShmem:", "shared_memory"),
)

#: the ``/proc/self/status`` field that is the process's private memory, in KiB, as bytes for the in-place parse
#: (:func:`rss_anon_kib`)
_RSS_ANON_BYTES: Final = b"RssAnon:"

#: the ``/proc/self/smaps_rollup`` fields read, and the bucket each is
_ROLLUP_FIELDS: Final = (("Pss:", "proportional"), ("Pss_Shmem:", "proportional_shared_memory"))

#: what one DuckDB connection's buffer manager holds now
_DUCKDB_MEMORY: Final = "SELECT coalesce(sum(memory_usage_bytes), 0) FROM duckdb_memory()"


class _Mallinfo2(ctypes.Structure):
    """glibc's ``struct mallinfo2`` (glibc 2.33+): ten ``size_t`` fields, in its order."""

    _fields_ = [
        ("arena", ctypes.c_size_t),
        ("ordblks", ctypes.c_size_t),
        ("smblks", ctypes.c_size_t),
        ("hblks", ctypes.c_size_t),
        ("hblkhd", ctypes.c_size_t),
        ("usmblks", ctypes.c_size_t),
        ("fsmblks", ctypes.c_size_t),
        ("uordblks", ctypes.c_size_t),
        ("fordblks", ctypes.c_size_t),
        ("keepcost", ctypes.c_size_t),
    ]


def _find_mallinfo2() -> Callable[[], _Mallinfo2] | None:
    """glibc's ``mallinfo2``, where the C library has it; None elsewhere (macOS, musl, an older glibc).

    :return: the function, or None
    :rtype: Callable[[], _Mallinfo2] | None
    """
    found: Callable[[], _Mallinfo2] | None = None
    if sys.platform.startswith("linux"):
        try:
            function = ctypes.CDLL(None).mallinfo2
        except AttributeError, OSError:
            # NOSILENT: no glibc mallinfo2 here: the heap buckets are absent
            function = None
        if function is not None:
            function.restype = _Mallinfo2
            function.argtypes = []
            found = function
    return found


#: this process's ``mallinfo2``, looked up once as the module loads; None where there is none
_MALLINFO2: Final = _find_mallinfo2()


def _glibc_heap() -> tuple[int, int, int] | None:
    """glibc's heap now: (in use, freed and held, mmapped) bytes; None where there is no ``mallinfo2``.

    :return: the three counts, or None
    :rtype: tuple[int, int, int] | None
    """
    heap: tuple[int, int, int] | None = None
    if _MALLINFO2 is not None:
        info = _MALLINFO2()
        heap = (int(info.uordblks), int(info.fordblks), int(info.hblkhd))
    return heap


def _read_text(path: str) -> str:
    """a small file's text, read whole: ``/proc``'s, here.

    :param path: the file
    :ptype path: str
    :return: its text
    :rtype: str
    :raises OSError: when it cannot be read (no ``/proc`` on macOS)
    """
    with open(path, encoding="ascii") as file:
        return file.read()


def _fields(text: str, wanted: tuple[tuple[str, str], ...]) -> tuple[tuple[str, int], ...]:
    """the ``kB`` fields of a ``/proc`` file that ``wanted`` names, as (bucket, bytes), in ``wanted``'s order; a field
    the file lacks is absent.

    :param text: the file's text
    :ptype text: str
    :param wanted: (field with its colon, bucket)
    :ptype wanted: tuple[tuple[str, str], ...]
    :return: the buckets found
    :rtype: tuple[tuple[str, int], ...]
    """
    seen: tuple[tuple[str, int], ...] = ()
    lines = text.splitlines()
    for field, bucket in wanted:
        for line in lines:
            if line.startswith(field):
                seen = (*seen, (bucket, int(line.split()[1]) * 1024))
                break
    return seen


def rss_anon_kib(status: bytes | bytearray, length: int) -> int | None:
    """the ``RssAnon`` figure in the first ``length`` bytes of a status file's text, parsed where it lies: no line, no
    slice, no string made: a shared Arrow worker's memory sampler reads it every 20 ms while a job runs, and a worker
    tracing a job's allocations counts what the read makes (:mod:`threetears.core.shared_arrow`).

    :param status: the status file's bytes, as read
    :ptype status: bytes | bytearray
    :param length: how many of them were read
    :ptype length: int
    :return: KiB; None when the field is not there, or its digits run to ``length`` (it may go on past what was read)
    :rtype: int | None
    """
    at = status.find(_RSS_ANON_BYTES, 0, length)
    if at < 0:
        return None
    index = at + len(_RSS_ANON_BYTES)
    while index < length and status[index] in b" \t":
        index += 1
    kib = 0
    digits = 0
    while index < length and 0x30 <= status[index] <= 0x39:
        kib = kib * 10 + status[index] - 0x30
        digits += 1
        index += 1
    if digits == 0 or index >= length:
        return None
    return kib


class _Cursor(Protocol):
    """what the reporter needs of a DuckDB cursor."""

    def execute(self, query: str) -> _Cursor:
        """run a statement.

        :param query: the statement
        :ptype query: str
        :return: the cursor
        :rtype: _Cursor
        """
        ...

    def fetchone(self) -> tuple[int] | None:
        """the statement's first row.

        :return: the row
        :rtype: tuple[int] | None
        """
        ...

    def close(self) -> None:
        """close the cursor.

        :return: nothing
        :rtype: None
        """
        ...


class _Connection(Protocol):
    """what the reporter needs of a DuckDB connection: a cursor of its own (``DuckDBPyConnection.cursor``)."""

    def cursor(self) -> _Cursor:
        """a new connection to the same database.

        :return: the cursor
        :rtype: _Cursor
        """
        ...


@dataclass(frozen=True)
class MemoryReading:
    """one reading of a process's memory: each bucket it could read, as (name, value), in a fixed order. Bytes for
    every bucket but ``python_blocks`` (a count).

    :ivar buckets: the buckets read
    """

    buckets: tuple[tuple[str, int], ...]

    def get(self, bucket: str) -> int | None:
        """one bucket's value.

        :param bucket: its name
        :ptype bucket: str
        :return: the value; None when it was not read
        :rtype: int | None
        """
        found: int | None = None
        for name, value in self.buckets:
            if name == bucket:
                found = value
                break
        return found


@dataclass(frozen=True)
class _Duck:
    """a DuckDB connection a process registered, and the reporter's own cursor of it.

    :ivar owner: the connection the process registered (matched by identity on unregister)
    :ivar cursor: the reporter's cursor, made on the registering thread
    """

    owner: object
    cursor: _Cursor


class _MemoryReader:
    """reads this process's memory (:class:`MemoryReading`), and its resident memory alone for a sample.

    :param read: reads a ``/proc`` file whole, raising ``OSError`` where it cannot (a test's stand-in)
    :ptype read: Callable[[str], str]
    :param heap: glibc's heap as (in use, freed and held, mmapped) bytes, or None (a test's stand-in)
    :ptype heap: Callable[[], tuple[int, int, int] | None]
    """

    def __init__(
        self,
        *,
        read: Callable[[str], str] = _read_text,
        heap: Callable[[], tuple[int, int, int] | None] = _glibc_heap,
    ) -> None:
        self._read = read
        self._heap = heap
        #: held while the registered connections are read, added or removed: by the reporter's thread and the
        #: registering thread, a few milliseconds at most
        self._duck_lock = threading.Lock()
        #: the registered connections, replaced whole under ``_duck_lock``
        self._ducks: tuple[_Duck, ...] = ()
        #: whether any connection was ever registered: the DuckDB bucket is present from then on
        self._ducked = False

    def resident(self) -> int | None:
        """this process's resident bytes now: one read of ``/proc/self/statm``; None where there is no ``/proc``.

        :return: bytes, or None
        :rtype: int | None
        """
        resident: int | None = None
        try:
            resident = int(self._read("/proc/self/statm").split()[1]) * _PAGE
        except OSError:
            # NOSILENT: no /proc (macOS): no resident sample, so no high-water
            resident = None
        return resident

    def _proc(self, path: str, wanted: tuple[tuple[str, str], ...]) -> tuple[tuple[str, int], ...]:
        """the buckets one ``/proc`` file gives; none where it cannot be read.

        :param path: the file
        :ptype path: str
        :param wanted: (field, bucket)
        :ptype wanted: tuple[tuple[str, str], ...]
        :return: the buckets
        :rtype: tuple[tuple[str, int], ...]
        """
        found: tuple[tuple[str, int], ...] = ()
        try:
            found = _fields(self._read(path), wanted)
        except OSError:
            # NOSILENT: no such file here (macOS has no /proc; an old kernel no smaps_rollup): its buckets are absent
            found = ()
        return found

    def _duckdb(self) -> tuple[tuple[str, int], ...]:
        """the DuckDB bucket: the registered connections' buffer managers summed, on the reporter's own cursors.

        :return: the bucket, or none before any connection was registered
        :rtype: tuple[tuple[str, int], ...]
        """
        total = 0
        with self._duck_lock:
            ducked = self._ducked
            for duck in self._ducks:
                try:
                    row = duck.cursor.execute(_DUCKDB_MEMORY).fetchone()
                except _DUCKDB_ERRORS as error:
                    log.warning(
                        "a registered DuckDB could not say its memory; unregister it before closing it",
                        extra={"extra_data": {"error": str(error)}},
                    )
                    row = None
                total += 0 if row is None else int(row[0])
        return (("duckdb", total),) if ducked else ()

    def read(self) -> MemoryReading:
        """this process's memory now, every bucket it can read (the module's docstring names them).

        :return: the reading
        :rtype: MemoryReading
        """
        buckets = self._proc("/proc/self/status", _STATUS_FIELDS) + self._proc(
            "/proc/self/smaps_rollup", _ROLLUP_FIELDS
        )
        heap = self._heap()
        if heap is not None:
            buckets += (("heap_in_use", heap[0]), ("heap_free_held", heap[1]), ("heap_mmapped", heap[2]))
        if _PYARROW:
            pool = pa.default_memory_pool()
            buckets += (("arrow_allocated", int(pool.bytes_allocated())), ("arrow_peak", int(pool.max_memory())))
        buckets += (("python_blocks", sys.getallocatedblocks()),)
        return MemoryReading(buckets=buckets + self._duckdb())

    def register_duckdb(self, connection: _Connection) -> None:
        """read a DuckDB connection's memory in each report until :meth:`unregister_duckdb`. Call it on the thread
        that uses the connection, once per database: the reporter's cursor is made here.

        Why a cursor of our own, made here: DuckDB's Python guide ("Multiple Python Threads",
        duckdb.org/docs/2.0/guides/python/multiple_threads) says each thread must use ``.cursor()`` to make a
        thread-local connection to the same database, and that a connection serves one call at a time: a call from a
        second thread while another runs raises ``ResourceInUseException`` rather than waiting. So the reporter never
        touches the owner's connection: it runs ``duckdb_memory()`` on its own cursor, made by the owner's thread here
        (``cursor()`` is itself a call on the owner's connection). ``duckdb_memory()`` reports the database's buffer
        manager (duckdb.org/docs/2.0/sql/meta/duckdb_table_functions), so a cursor reads the whole database's.

        :param connection: the connection (``duckdb.DuckDBPyConnection``)
        :ptype connection: _Connection
        :return: nothing
        :rtype: None
        """
        cursor = connection.cursor()
        with self._duck_lock:
            self._ducks = (*self._ducks, _Duck(owner=connection, cursor=cursor))
            self._ducked = True

    def unregister_duckdb(self, connection: object) -> None:
        """stop reading a registered connection, its reporter's cursor closed; before the connection is closed. One
        never registered changes nothing.

        :param connection: the connection registered
        :ptype connection: object
        :return: nothing
        :rtype: None
        """
        with self._duck_lock:
            gone = tuple(duck for duck in self._ducks if duck.owner is connection)
            self._ducks = tuple(duck for duck in self._ducks if duck.owner is not connection)
            for duck in gone:
                duck.cursor.close()


@dataclass(frozen=True, slots=True)
class HolderSize:
    """what one holder holds now (the module's docstring, "The holders").

    :ivar nbytes: its bytes; None for a holder that can say only a count (one small Python object an entry, whose
        bytes no owner keeps): its count is reported, never a made-up size
    :ivar count: how many rows, keys, files or entries it holds; None when it does not say
    :ivar top: the part of it that holds most (a table's name), for the log; None when it does not say
    """

    nbytes: int | None
    count: int | None = None
    top: str | None = None


#: a holder's measure: the owner, read on the reporter's thread, to its size now
type HolderMeasure[T] = Callable[[T], HolderSize]


@dataclass(frozen=True, slots=True, eq=False)
class _Holder:
    """one registered holder: its name, its owner held weakly, its measure, and the process that registered it (a
    process forked from it inherits the registry and reports none of its parent's holders).

    :ivar name: the holder's name, the gauge's label: a bounded value (``copy_follower.heard``), never one a table
    :ivar owner: its owner, weakly
    :ivar measure: its owner to its size now
    :ivar pid: the process that registered it
    """

    name: str
    owner: weakref.ref[Any]
    measure: Callable[[Any], HolderSize]
    pid: int


@dataclass(frozen=True, slots=True)
class _HolderRead:
    """the holders as one report read them.

    :ivar sizes: each holder's name and size, the same name's owners summed, largest bytes first (count-only holders
        last, by count)
    :ivar failed: each holder whose measure raised, and why
    :ivar seconds: how long the read took, on the reporter's thread
    """

    sizes: tuple[tuple[str, HolderSize], ...] = ()
    failed: tuple[tuple[str, str], ...] = ()
    seconds: float = 0.0


def _summed(first: HolderSize, second: HolderSize) -> HolderSize:
    """two owners' sizes under one holder name, summed; the largest part is the one of the larger.

    :param first: one
    :ptype first: HolderSize
    :param second: the other
    :ptype second: HolderSize
    :return: their sum
    :rtype: HolderSize
    """
    nbytes = None if first.nbytes is None and second.nbytes is None else (first.nbytes or 0) + (second.nbytes or 0)
    count = None if first.count is None and second.count is None else (first.count or 0) + (second.count or 0)
    larger = first if (first.nbytes or 0, first.count or 0) >= (second.nbytes or 0, second.count or 0) else second
    return HolderSize(nbytes=nbytes, count=count, top=larger.top)


def _largest_first(item: tuple[str, HolderSize]) -> tuple[int, int, int, str]:
    """the order of the report's holders: bytes first, largest first; then the count-only, by count.

    :param item: a holder's name and size
    :ptype item: tuple[str, HolderSize]
    :return: its sort key
    :rtype: tuple[int, int, int, str]
    """
    name, size = item
    return (0 if size.nbytes is not None else 1, -(size.nbytes or 0), -(size.count or 0), name)


class _Holders:
    """this process's registered holders: a tuple replaced whole under a lock, by the registering thread (an
    owner's, on the event loop or a thread) and the reporter's (which lets go of those whose owner is gone)."""

    def __init__(self) -> None:
        #: held while the holders are replaced: a few microseconds at most, never across a measure
        self._lock = threading.Lock()
        #: the holders registered, replaced whole under ``_lock``
        self._held: tuple[_Holder, ...] = ()

    def register(self, owner: object, name: str, measure: Callable[[Any], HolderSize]) -> None:
        """hold ``owner`` (weakly) as holder ``name``, measured by ``measure``.

        :param owner: the owner
        :ptype owner: object
        :param name: the holder's name
        :ptype name: str
        :param measure: the owner to its size
        :ptype measure: Callable[[Any], HolderSize]
        :return: nothing
        :rtype: None
        :raises TypeError: when ``owner`` cannot be held weakly
        """
        holder = _Holder(name=name, owner=weakref.ref(owner), measure=measure, pid=os.getpid())
        with self._lock:
            self._held = (*self._held, holder)

    def unregister(self, owner: object) -> None:
        """let every holder of ``owner`` go; one never registered changes nothing.

        :param owner: the owner
        :ptype owner: object
        :return: nothing
        :rtype: None
        """
        with self._lock:
            self._held = tuple(holder for holder in self._held if holder.owner() is not owner)

    def read(self) -> _HolderRead:
        """ask every live holder of this process once, on the reporter's thread; those whose owner is gone are let go.

        :return: what they hold
        :rtype: _HolderRead
        """
        began = time.perf_counter()
        pid = os.getpid()
        with self._lock:
            held = self._held
            live = tuple(holder for holder in held if holder.owner() is not None)
            if len(live) != len(held):
                self._held = live
        # function-local: one entry a holder name, the same name's owners summed
        sizes: dict[str, HolderSize] = {}
        failed: tuple[tuple[str, str], ...] = ()
        for holder in live:
            owner = holder.owner()
            if owner is None or holder.pid != pid:
                continue
            try:
                size = holder.measure(owner)
            # a holder's fault is named in the report, never breaks it. Broad on purpose: a measure is any owner's
            # code (register_holder), so no list of types can name what it raises; the fault is contained (logged
            # and counted) as well as named under holders_failed
            except Exception as error:  # prawduct:allow prawduct/broad-except -- contained, named under holders_failed
                contain(error, log=log, what=f"process memory: holder {holder.name} could not be measured")
                failed = (*failed, (holder.name, f"{type(error).__name__}: {error}"))
                continue
            had = sizes.get(holder.name)
            sizes[holder.name] = size if had is None else _summed(had, size)
        ordered = tuple(sorted(sizes.items(), key=_largest_first))
        return _HolderRead(sizes=ordered, failed=failed, seconds=time.perf_counter() - began)


#: this process's holders (:func:`register_holder`): read by its reporter, whenever that starts
_HOLDERS: Final = _Holders()


def register_holder[T](owner: T, name: str, measure: HolderMeasure[T]) -> None:
    """report ``owner``'s holder ``name`` in this process's memory report, its size ``measure(owner)``, until the owner
    is let go or :func:`unregister_holders` (at its close). The owner is held weakly; ``measure`` must not hold it (a
    module function, or a lambda of its argument): it runs on the reporter's thread once a minute, reading state the
    owner replaces whole, and must answer from what the owner keeps or sums cheaply, never a walk per row or key.
    Registered where no reporter runs, it costs nothing.

    :param owner: the owner (anything that can be held weakly)
    :ptype owner: T
    :param name: the holder's name, the gauge's label: bounded (``copy_follower.heard``), never one a table or a pid
    :ptype name: str
    :param measure: the owner to what it holds now
    :ptype measure: HolderMeasure[T]
    :return: nothing
    :rtype: None
    :raises TypeError: when ``owner`` cannot be held weakly
    """
    _HOLDERS.register(owner, name, measure)


def unregister_holders(owner: object) -> None:
    """stop reporting every holder of ``owner`` (:func:`register_holder`): at its close.

    :param owner: the owner
    :ptype owner: object
    :return: nothing
    :rtype: None
    """
    _HOLDERS.unregister(owner)


def _root_buffers(value: Any) -> tuple[tuple[int, int], ...]:
    """the root buffers an Arrow table, record batch, chunked array or array keeps alive: each buffer followed to the
    buffer it is a slice of, as (address, size), each root once. One step a buffer of a column's chunk, never one a row.
    A table read over one reply has one root, so a later read of it costs one entry, not one a buffer.

    :param value: the Arrow value
    :ptype value: Any
    :return: its distinct roots
    :rtype: tuple[tuple[int, int], ...]
    """
    if isinstance(value, (pa.Table, pa.RecordBatch)):
        arrays: Iterable[Any] = (chunk for column in value.columns for chunk in _chunks_of(column))
    else:
        arrays = _chunks_of(value)
    # function-local: one entry a root buffer
    roots: dict[int, int] = {}
    for array in arrays:
        for buffer in array.buffers():
            if buffer is None:
                continue
            while buffer.parent is not None:
                buffer = buffer.parent
            roots[buffer.address] = buffer.size
    return tuple(roots.items())


def _chunks_of(value: Any) -> tuple[Any, ...]:
    """an array's chunks: a chunked array's, or the array itself.

    :param value: an array or a chunked array
    :ptype value: Any
    :return: its chunks
    :rtype: tuple[Any, ...]
    """
    return tuple(value.chunks) if isinstance(value, pa.ChunkedArray) else (value,)


class ArrowHeld:
    """the bytes a set of Arrow values keeps alive: their distinct root buffers, each counted once by its address.

    Why roots, not ``nbytes``: a table read over a worker's reply bytes (``copy_key_work.from_ipc``) is slices of one
    buffer, the reply's, and a ``select`` of some of its columns keeps the whole reply; ``get_total_buffer_size`` counts
    the slices (55 KiB of a 306 KiB reply, measured), and ``nbytes`` walks each string column's offsets (144 ms for one
    100,000-row table read over IPC, macOS arm64, pyarrow 25, 2026-12-07). A root is found by following each buffer's
    ``parent``: one step a buffer of a chunk, never one a row.

    Cheap at size: each value's roots are remembered by its identity (weakly) from one read to the next, so a value
    already seen costs a lookup: 4M keys held as 1,000 tables of 4,000 keys over worker replies took 12 ms the first
    time and 0.29 ms after (0.31 ms with one batch heard since); as 40 answers of 100,000 keys, 0.62 ms and 0.01 ms
    (macOS arm64, pyarrow 25, 2026-12-07). One instance per caller thread: the remembered roots are replaced
    whole by each :meth:`measure`, read by nothing else.
    """

    def __init__(self) -> None:
        #: each value seen at the last read, by its identity: the value weakly (an identity reused by a new value is
        #: told apart) and its roots. Read-only, replaced whole by :meth:`measure`
        self._known: Mapping[int, tuple[weakref.ref[Any], tuple[tuple[int, int], ...]]] = MappingProxyType({})

    def measure(self, values: Iterable[Any]) -> int:
        """the bytes ``values`` keep alive, each root buffer counted once.

        :param values: Arrow tables, record batches, chunked arrays or arrays; None is skipped
        :ptype values: Iterable[Any]
        :return: bytes
        :rtype: int
        """
        return sum(self.measure_by((("", values),)).values())

    def measure_by(self, parts: Iterable[tuple[str, Iterable[Any]]]) -> dict[str, int]:
        """the bytes each part's values keep alive, each root buffer counted once within its part (a table's batches,
        say, by the table's name); the values of every part remembered together for the next call.

        :param parts: each part's name and its Arrow values (None skipped); a name given twice adds to the first
        :ptype parts: Iterable[tuple[str, Iterable[Any]]]
        :return: each part's bytes (function-local, read-only after)
        :rtype: dict[str, int]
        """
        found: dict[str, int] = {}
        if not _PYARROW:
            return found
        known = self._known
        # function-local: one entry a value seen now (a piece: a batch of keys, never a key), and one a root buffer
        kept: dict[int, tuple[weakref.ref[Any], tuple[tuple[int, int], ...]]] = {}
        for name, values in parts:
            roots: dict[int, int] = {}
            for value in values:
                if value is None:
                    continue
                seen = kept.get(id(value)) or known.get(id(value))
                if seen is None or seen[0]() is not value:
                    seen = (weakref.ref(value), _root_buffers(value))
                kept[id(value)] = seen
                for address, size in seen[1]:
                    roots[address] = size
            found[name] = found.get(name, 0) + sum(roots.values())
        self._known = MappingProxyType(kept)
        return found


@dataclass(frozen=True)
class MemoryReport:
    """one report of a process's memory.

    :ivar role: the process's role (``serving``, a pool's name): the gauges' one label
    :ivar pid: its process id
    :ivar reading: its buckets
    :ivar high_water: the most resident bytes sampled since the last report, now's among them; None without ``/proc``
    :ivar job_now: the job running as it was read; None for none
    :ivar largest_job: the job that grew resident memory most since the last report (the one running now among
        them, by its growth so far); None for none
    :ivar largest_growth: that job's growth in resident bytes, from its start to the most sampled during it
    :ivar holders: each registered holder's size, largest first (:func:`register_holder`)
    :ivar holders_failed: each holder whose measure raised, and why
    :ivar holders_seconds: how long the holders took to answer, on the reporter's thread
    """

    role: str
    pid: int
    reading: MemoryReading
    high_water: int | None
    job_now: str | None
    largest_job: str | None
    largest_growth: int | None
    holders: tuple[tuple[str, HolderSize], ...] = ()
    holders_failed: tuple[tuple[str, str], ...] = ()
    holders_seconds: float = 0.0


@dataclass(frozen=True)
class _Since:
    """what the reporter saw since its last report, replaced whole under its lock (never changed in place).

    :ivar high_water: the most resident bytes sampled; None before a sample
    :ivar job: the job running; None for none
    :ivar job_token: the running job's own mark, so only its own end clears it
    :ivar job_start: resident bytes as it began; None without ``/proc``
    :ivar job_peak: the most resident bytes sampled while it runs; None before a sample
    :ivar largest_job: the job that grew most since the last report, ended; None for none
    :ivar largest_growth: its growth
    """

    high_water: int | None = None
    job: str | None = None
    job_token: object = None
    job_start: int | None = None
    job_peak: int | None = None
    largest_job: str | None = None
    largest_growth: int | None = None


def _most(first: int | None, second: int | None) -> int | None:
    """the larger of two, either possibly unknown.

    :param first: one
    :ptype first: int | None
    :param second: the other
    :ptype second: int | None
    :return: the larger known one; None when neither is
    :rtype: int | None
    """
    known = tuple(value for value in (first, second) if value is not None)
    return max(known) if known else None


def _growth(since: _Since, resident: int | None) -> int | None:
    """the running job's resident growth so far: the most seen during it, now's among it, less its start.

    :param since: what was seen
    :ptype since: _Since
    :param resident: resident bytes now
    :ptype resident: int | None
    :return: bytes; None without a start or a sample
    :rtype: int | None
    """
    peak = _most(since.job_peak, resident)
    return None if since.job_start is None or peak is None else peak - since.job_start


class MemoryReporter:
    """a process's memory report (the module's docstring): a daemon thread samples resident memory every
    ``sample_seconds`` and reports every ``report_seconds``, once :meth:`start` is called; :meth:`close` stops it.

    :param role: the process's role, the gauges' one label: a bounded value (``serving``, a pool's name), never a pid
    :ptype role: str
    :param report_seconds: seconds between reports
    :ptype report_seconds: float
    :param sample_seconds: seconds between resident samples (at most ``report_seconds``)
    :ptype sample_seconds: float
    :param read: reads a ``/proc`` file whole, raising ``OSError`` where it cannot (a test's stand-in)
    :ptype read: Callable[[str], str]
    :param heap: glibc's heap as (in use, freed and held, mmapped) bytes, or None where it cannot be read (a test's
        stand-in)
    :ptype heap: Callable[[], tuple[int, int, int] | None]
    :param clock: monotonic seconds (a test's stand-in)
    :ptype clock: Callable[[], float]
    """

    def __init__(
        self,
        role: str,
        *,
        report_seconds: float = REPORT_SECONDS,
        sample_seconds: float = SAMPLE_SECONDS,
        read: Callable[[str], str] = _read_text,
        heap: Callable[[], tuple[int, int, int] | None] = _glibc_heap,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if report_seconds <= 0 or sample_seconds <= 0:
            raise ValueError("a memory report needs a positive interval")
        self.role = role
        self.reader = _MemoryReader(read=read, heap=heap)
        self._report_seconds = report_seconds
        self._sample_seconds = min(sample_seconds, report_seconds)
        self._clock = clock
        #: held while :attr:`_since` is replaced: by the reporter's thread and a job's
        self._lock = threading.Lock()
        self._since = _Since()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        #: the last report made; None before one
        self.last: MemoryReport | None = None
        #: the holders the last report named: one no longer named has its gauge set to zero. The reporter's alone
        self._holder_names: frozenset[str] = frozenset()

    @property
    def running(self) -> bool:
        """whether the reporter's thread runs.

        :return: True from :meth:`start` until :meth:`close`
        :rtype: bool
        """
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def start(self) -> MemoryReporter:
        """start the reporter's daemon thread; started already, nothing more.

        :return: this reporter
        :rtype: MemoryReporter
        """
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="memory-report", daemon=True)
            self._thread.start()
        return self

    def close(self) -> None:
        """stop the reporter's thread and wait for it (a sample or report in flight ends first).

        :return: nothing
        :rtype: None
        """
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()

    async def aclose(self) -> None:
        """:meth:`close` from the event loop: the stop and the wait for the reporter's thread run on a thread, awaited,
        so the loop runs while a sample or report in flight (a ``/proc`` read, a DuckDB size query) ends. Harmless
        twice.

        WHY here (2026-12-11, the owner's ruling: 3tears gains awaitable forms of its blocking calls): a consumer's
        serving process may await IO but may not hand work to a thread itself (reports' rule counts its
        ``asyncio.to_thread(reporter.close)`` at shutdown as a breach). The join is a real blocking wait on another
        thread, so the hand-off to a thread is the reporter's own, as the shared Arrow store's let-gos
        (``MappedSegment.aclose``) run theirs.

        A close that fails is raised here. A caller cancelled while it runs leaves it to finish on its thread (a thread
        cannot be stopped half way); a failure then is logged and counted, since nobody is left to raise it to.

        :return: nothing
        :rtype: None
        """
        running = asyncio.ensure_future(asyncio.to_thread(self.close))
        try:
            await asyncio.shield(running)
        except asyncio.CancelledError:
            running.add_done_callback(_said_if_close_failed)
            raise
        finally:
            # it holds the close's error, which raises through this frame: let go, or the two are a cycle only a full
            # collection frees (frames_released's WHY)
            del running

    def _run(self) -> None:
        """the reporter's thread: a sample every ``sample_seconds``, a report every ``report_seconds``, until closed.

        :return: nothing
        :rtype: None
        """
        due = self._clock() + self._report_seconds
        while not self._stop.wait(self._sample_seconds):
            if self._clock() >= due:
                self.report()
                due = self._clock() + self._report_seconds
            else:
                self.sample()

    def sample(self) -> int | None:
        """sample resident memory once, for the high-water and the running job's peak.

        :return: resident bytes; None where there is no ``/proc``
        :rtype: int | None
        """
        resident = self.reader.resident()
        if resident is not None:
            with self._lock:
                since = self._since
                self._since = replace(
                    since,
                    high_water=_most(since.high_water, resident),
                    job_peak=_most(since.job_peak, resident) if since.job is not None else since.job_peak,
                )
        return resident

    @contextlib.contextmanager
    def job(self, name: str) -> Iterator[None]:
        """mark a job running for its length: the report names it, and the largest job by the resident growth across
        it. One job at a time (a pool worker's); one begun while another runs is not marked.

        :param name: the job's name (its function's qualified name)
        :ptype name: str
        :return: the job's context
        :rtype: Iterator[None]
        """
        token = object()
        start = self.reader.resident()
        with self._lock:
            if self._since.job is None:
                self._since = replace(self._since, job=name, job_token=token, job_start=start, job_peak=start)
        try:
            yield
        finally:
            end = self.reader.resident()
            with self._lock:
                since = self._since
                if since.job_token is token:
                    growth = _growth(since, end)
                    larger = growth is not None and (since.largest_growth is None or growth > since.largest_growth)
                    self._since = replace(
                        since,
                        high_water=_most(since.high_water, end),
                        job=None,
                        job_token=None,
                        job_start=None,
                        job_peak=None,
                        largest_job=name if larger else since.largest_job,
                        largest_growth=growth if larger else since.largest_growth,
                    )

    def report(self) -> MemoryReport:
        """read every bucket, set its gauge and log the one line; the high-water and the largest job start again.

        :return: the report
        :rtype: MemoryReport
        :raises RuntimeError: on a thread running an event loop: a report is the reporter thread's work
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # NOSILENT: no loop on this thread: the one place a report may run
            on_loop = False
        else:
            on_loop = True
        if on_loop:
            raise RuntimeError("a memory report never runs on an event loop's thread")
        reading = self.reader.read()
        resident = reading.get("resident")
        with self._lock:
            since = self._since
            running_growth = _growth(since, resident) if since.job is not None else None
            largest: str | None = since.largest_job
            growth: int | None = since.largest_growth
            if running_growth is not None and (growth is None or running_growth > growth):
                largest, growth = since.job, running_growth
            self._since = replace(since, high_water=None, largest_job=None, largest_growth=None)
        holders = _HOLDERS.read()
        made = MemoryReport(
            role=self.role,
            pid=os.getpid(),
            reading=reading,
            high_water=_most(since.high_water, resident),
            job_now=since.job,
            largest_job=largest,
            largest_growth=growth,
            holders=holders.sizes,
            holders_failed=holders.failed,
            holders_seconds=holders.seconds,
        )
        named = frozenset(name for name, _ in holders.sizes)
        _emit(made, gone=self._holder_names - named)
        self._holder_names = named
        self.last = made
        return made


def _said_if_close_failed(done: asyncio.Future[None]) -> None:
    """contain what a close whose caller stopped waiting raised on its thread (:meth:`MemoryReporter.aclose`), so a
    failure is logged and counted, not left to a warning at collection.

    :param done: the close's future, done
    :ptype done: asyncio.Future[None]
    :return: nothing
    :rtype: None
    """
    failed = None if done.cancelled() else done.exception()
    if isinstance(failed, Exception):
        contain(failed, log=log, what="process memory: a cancelled memory report's close failed")


def _gauge_name(bucket: str) -> str:
    """the gauge a bucket is set on.

    :param bucket: the bucket
    :ptype bucket: str
    :return: its gauge's name
    :rtype: str
    """
    return "threetears_process_python_blocks" if bucket == "python_blocks" else f"threetears_process_{bucket}_bytes"


def _mib(value: int | None) -> float | None:
    """bytes in MiB, to a tenth.

    :param value: bytes
    :ptype value: int | None
    :return: MiB; None for None
    :rtype: float | None
    """
    return None if value is None else round(value / _MIB, 1)


def _holder_logged(size: HolderSize) -> dict[str, Any]:
    """one holder as the log line says it: MiB, count, and the part that holds most, each where it says one.

    :param size: its size
    :ptype size: HolderSize
    :return: its entry (function-local, read-only after)
    :rtype: dict[str, Any]
    """
    entry: dict[str, Any] = {"mib": _mib(size.nbytes)}
    if size.count is not None:
        entry["count"] = size.count
    if size.top is not None:
        entry["top"] = size.top
    return entry


def _emit(made: MemoryReport, gone: frozenset[str] = frozenset()) -> None:
    """a report's gauges, one a bucket labelled by its role and one a holder labelled by its role and name, and its one
    log line, every bucket and holder in MiB.

    :param made: the report
    :ptype made: MemoryReport
    :param gone: holders the last report named that this one does not: their gauges are set to zero
    :ptype gone: frozenset[str]
    :return: nothing
    :rtype: None
    """
    for bucket, value in made.reading.buckets:
        gauge(_gauge_name(bucket), description=f"a process's {bucket}, by its role", label_names=("role",)).labels(
            role=made.role
        ).set(value)
    if made.high_water is not None:
        gauge(
            "threetears_process_high_water_resident_bytes",
            description="a process's most resident memory since its last report, by its role",
            label_names=("role",),
        ).labels(role=made.role).set(made.high_water)
    holder_gauge = gauge(
        "threetears_process_holder_bytes",
        description="the bytes a named structure of a process holds (register_holder), by role and holder",
        label_names=("role", "holder"),
    )
    for name, size in made.holders:
        if size.nbytes is not None:
            holder_gauge.labels(role=made.role, holder=name).set(size.nbytes)
    for name in sorted(gone):
        holder_gauge.labels(role=made.role, holder=name).set(0)
    logged: dict[str, Any] = {
        bucket if bucket == "python_blocks" else f"{bucket}_mib": value if bucket == "python_blocks" else _mib(value)
        for bucket, value in made.reading.buckets
    }
    if made.holders or made.holders_failed:
        logged["holders"] = {name: _holder_logged(size) for name, size in made.holders}
        logged["holders_read_ms"] = round(made.holders_seconds * 1000, 3)
    if made.holders_failed:
        logged["holders_failed"] = dict(made.holders_failed)
    log.info(
        "process memory report",
        extra={
            "extra_data": {
                "role": made.role,
                "pid": made.pid,
                "job_now": made.job_now,
                "high_water_resident_mib": _mib(made.high_water),
                "largest_job": made.largest_job,
                "largest_job_growth_mib": _mib(made.largest_growth),
                **logged,
            }
        },
    )


#: this process's reporter, by its pid: a process forked from a reporting one (whose thread it does not have) starts
#: its own
_PROCESS: BuildOnce[int, MemoryReporter] = BuildOnce(is_current=lambda reporter: reporter.running)


def start_memory_report(
    role: str, *, report_seconds: float = REPORT_SECONDS, sample_seconds: float = SAMPLE_SECONDS
) -> MemoryReporter:
    """start this process's memory report (the module's docstring), once: a serving process calls it at its start,
    each pool worker's start calls it with its pool's role. Started already, the one running is returned.

    :param role: the process's role: a bounded label (``serving``, a pool's name), never a pid
    :ptype role: str
    :param report_seconds: seconds between reports
    :ptype report_seconds: float
    :param sample_seconds: seconds between resident samples
    :ptype sample_seconds: float
    :return: the process's reporter (:meth:`MemoryReporter.close` stops it)
    :rtype: MemoryReporter
    """
    return _PROCESS.get(
        os.getpid(),
        lambda: MemoryReporter(role, report_seconds=report_seconds, sample_seconds=sample_seconds).start(),
    )


def _reporter() -> MemoryReporter | None:
    """this process's running reporter; None for none.

    :return: the reporter, or None
    :rtype: MemoryReporter | None
    """
    reporter = _PROCESS.peek(os.getpid())
    return reporter if reporter is not None and reporter.running else None


def job_name(job: Callable[..., object]) -> str:
    """the name a report gives a pool's job: its function's qualified name. A ``functools.partial`` is named by the
    function it wraps (it has no name of its own), and any other callable object by its class.

    Why (2026-12-06): a pool named each job by ``job.__qualname__``; the hub hands its record encoding as a partial,
    so every such job failed in its worker with ``AttributeError`` and a whole load failed on it.

    :param job: the job a pool runs
    :ptype job: Callable[..., object]
    :return: its name
    :rtype: str
    """
    while isinstance(job, functools.partial):
        job = job.func
    name = getattr(job, "__qualname__", None)
    return name if isinstance(name, str) else type(job).__qualname__


@contextlib.contextmanager
def job_running(name: str) -> Iterator[None]:
    """mark a job running in this process for its report (:meth:`MemoryReporter.job`); nothing where this process
    reports nothing. A pool's worker runs each job inside it.

    :param name: the job's name
    :ptype name: str
    :return: the job's context
    :rtype: Iterator[None]
    """
    reporter = _reporter()
    if reporter is None:
        yield
    else:
        with reporter.job(name):
            yield


def register_duckdb(connection: _Connection) -> bool:
    """read a long-lived DuckDB connection's memory in this process's report (:meth:`_MemoryReader.register_duckdb`,
    which says why it is safe); on the thread that uses it. Unregister it before closing it.

    :param connection: the connection
    :ptype connection: _Connection
    :return: whether it was registered (False where this process reports nothing)
    :rtype: bool
    """
    reporter = _reporter()
    if reporter is not None:
        reporter.reader.register_duckdb(connection)
    return reporter is not None


def unregister_duckdb(connection: object) -> None:
    """stop reading a connection :func:`register_duckdb` registered; before it is closed.

    :param connection: the connection
    :ptype connection: object
    :return: nothing
    :rtype: None
    """
    reporter = _PROCESS.peek(os.getpid())
    if reporter is not None:
        reporter.reader.unregister_duckdb(connection)
