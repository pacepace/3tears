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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from typing import Final, Protocol

from threetears.observe import BuildOnce, get_logger
from threetears.observe.metrics import gauge

try:
    import pyarrow as pa

    _PYARROW = True
except ImportError:  # NOSILENT: pyarrow is an optional extra of core; without it the Arrow buckets are absent
    _PYARROW = False

try:
    import duckdb

    #: what a registered connection's read may raise: a connection closed under it, said and skipped
    _DUCKDB_ERRORS: tuple[type[Exception], ...] = (duckdb.Error,)
except ImportError:  # NOSILENT: DuckDB is optional; without it no process can register a connection
    _DUCKDB_ERRORS = ()

__all__ = [
    "MemoryReporter",
    "job_name",
    "job_running",
    "register_duckdb",
    "start_memory_report",
    "unregister_duckdb",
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
    """

    role: str
    pid: int
    reading: MemoryReading
    high_water: int | None
    job_now: str | None
    largest_job: str | None
    largest_growth: int | None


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
        made = MemoryReport(
            role=self.role,
            pid=os.getpid(),
            reading=reading,
            high_water=_most(since.high_water, resident),
            job_now=since.job,
            largest_job=largest,
            largest_growth=growth,
        )
        _emit(made)
        self.last = made
        return made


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


def _emit(made: MemoryReport) -> None:
    """a report's gauges, one a bucket labelled by its role, and its one log line, every bucket in MiB.

    :param made: the report
    :ptype made: MemoryReport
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
    logged = {
        bucket if bucket == "python_blocks" else f"{bucket}_mib": value if bucket == "python_blocks" else _mib(value)
        for bucket, value in made.reading.buckets
    }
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
