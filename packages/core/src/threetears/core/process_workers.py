"""CPU work in worker processes, plain data in and out: the one helper every serving process's CPU half goes through.

**Why.** CPU work in a serving process belongs in worker processes, never on threads: a thread running Python holds
the interpreter lock and the event loop waits behind it. The loop keeps the I/O; a job's CPU runs in a worker
process forked by multiprocessing's fork server (:func:`~threetears.core.processes.start_worker_server`), never by the
serving process: a serving process runs threads, whose locks a fork copies mid-hold, and a spawn is a ``fork_exec`` of
the whole serving process under the interpreter lock.

**Plain data across, checked.** A job's arguments and its answer are plain data -- bytes, text, numbers, booleans,
``None``, and tuples, lists and frozensets of them (an Arrow IPC stream is bytes) -- or a class, which pickles as
its name. Never an object graph: a pickled object is decoded on the receiving side by whatever its class does, and
a large one pickles on the executor's feeder thread holding the interpreter lock. Both directions are checked, so a
job that would hand over an object fails loudly, in development, rather than quietly costing the loop. Tables too
large for bytes cross through :mod:`threetears.core.shared_arrow` instead.

**One code path, two places.** :meth:`ProcessWorkers.run` takes ``inline=True`` for work small enough that the
round trip to a worker costs the loop more than the work: the same job runs on the caller's thread. The caller
decides by a measured bound, never a guess.

**One pool per kind of work, made at first use.** A :class:`ProcessWorkers` makes its pool at the first job that is
not inline -- on a thread, since a fresh pool starts its processes on submission, and the first one in a process
starts the fork server -- and keeps it. A worker that dies
fails the jobs it held (``BrokenProcessPool``) and the pool is replaced at the next job. :meth:`ProcessWorkers.close`
shuts it down; at interpreter exit ``concurrent.futures`` joins it anyway. Each worker starts below the serving
process's priority, with its native thread pools bounded by the CPUs it may use, and exits when the serving process
dies (:func:`~threetears.core.processes.start_pool_worker`).

**What a job cost, measured where it ran.** Every job reports a :class:`JobCost`, read in the worker around the job
itself and sent back with its answer, in the same message: the worker's CPU seconds (user and system, every thread of
the process: :func:`time.process_time`), the wall seconds inside the worker, and the peak memory the job reached. A
caller timing the call from the serving process measures the machine (the queue, the pipe, a busy host), not the job.
:meth:`ProcessWorkers.run_costed` and :meth:`ProcessWorkers.run_each_costed` give each answer with its cost;
:class:`~threetears.core.shared_arrow.SharedArrowPool` gives it as ``JobResult.cost``; a job that raises carries its
cost on the error it raises (:func:`job_cost`); a call that runs several jobs and raises carries every job's cost it
ran, the finished ones' and the raising one's (:func:`job_costs`); and each pool counts every job's cost by pool and job name
(:func:`meter_job_cost`). A worker that died sends nothing: its ``BrokenProcessPool`` carries no cost.

The peak is a high-water mark reset as the job starts, so it is this job's, never an earlier job's in a reused worker
(:class:`MemoryMeasure` says which, and :attr:`JobCost.added_bytes` is the peak less the job's start):

- Linux (production): ``5`` written to ``/proc/self/clear_refs`` resets the process's resident high-water mark
  (``VmHWM``) to its resident memory now (Linux 4.0+); ``VmHWM`` read after the job is the job's peak. It is resident
  memory, so it counts every page the job touched for the first time in the worker, the shared Arrow store's mapped
  files (``RssShmem``, ``RssFile``) among them, although those pages are the page cache's and not the job's own:
  measured, a job reading 40 MiB of a mapped ``/dev/shm`` file rose ``VmHWM`` by 40 MiB with ``RssAnon`` unmoved. A
  page the worker already held resident (a version kept mapped from its last job) is in the start, not the rise.
- macOS (development): ``proc_reset_footprint_interval`` resets the process's interval high-water of its physical
  footprint, and ``proc_pid_rusage`` (``RUSAGE_INFO_V4``) reads it after the job. The footprint is the process's
  own dirty and compressed memory: a read-only mapped file's clean pages are not in it.
- Elsewhere, or where the reset is refused (a sandbox): :attr:`MemoryMeasure.NOT_MEASURED`, and the bytes are None,
  never a zero. ``resource.getrusage``'s ``ru_maxrss`` is not used: it is the process's lifetime high-water (in KiB on
  Linux, bytes on macOS) and never resets on macOS, so a reused worker's second job would report its first job's peak.
  A job run ``inline`` runs on the caller's thread in the serving process: its CPU is that thread's
  (:func:`time.thread_time`) and its memory is not measured (the serving process's high-water is every thread's).

The cost of measuring, per job, in the worker (:class:`JobMeter`, 10,000 runs each, 2026-12-03): Linux (a container,
Python 3.14), the reset and two reads of ``/proc/self/status``, 18 microseconds; macOS, the reset and two
``proc_pid_rusage`` calls, 3 microseconds.
The cost crosses as a six-element tuple of plain data in the job's own result message: no extra round trip.

**What a job allocated, exactly: for tests that bound a job's memory** (:attr:`JobCost.allocated_bytes`). The peaks
above are the process's, by whole pages, and not repeatable on macOS: the footprint counts the pages the allocator
hands a thread, and when the OS moves a job's thread to another CPU cluster mid-job the allocator hands it pages it
never touched (measured 2026-12-03 on an M-series laptop: the same 5-row keyed read added 0 to 377 KB, 7 to 23 pages of
16 KiB, with no difference in data or code; pinned to the efficiency cores, 155 runs of 155 were identical). A test
bounding a job's memory asserts on the bytes the job allocated at its peak instead, counted by the allocators
themselves, so the same job on the same data in a fresh worker gives the same number every run (measured 2026-12-03:
150 fresh workers, one value, where the footprint of the same job took six):

- Arrow's share: every Arrow allocation of the job goes through a pool of its own
  (:class:`~threetears.core.arrow_pool.JobArrowPool`: ``pa.proxy_memory_pool`` over the worker's pool, set as Arrow's
  default for the job and the worker's put back at its end), and its high-water mark (``max_memory``: the proxy's own,
  checked with pyarrow 25) is the job's.
- Python's and NumPy's share: ``tracemalloc``'s peak, reset as the job starts (``tracemalloc.reset_peak``), less what
  it traced then. NumPy reports its buffers to ``tracemalloc``; zlib's state (``gzip``) comes from Python's allocator.
- The figure is the two peaks added: never less than the most the job held at once, the two peaks maybe at different
  moments. What it does not see: memory a native library takes from the system allocator itself (DuckDB's buffer
  manager, a C extension's own ``malloc``), and pages of a mapped file read without a copy (the mapped part itself).
- What still moves it is the job's own data: a name made of a ``uuid7`` (its random and clock-made integers differ
  in size run to run: 446 to 550 bytes for three names) or a longer path moves it by those bytes. In the stages
  ``testing.change_costs`` bounds, about a hundred bytes at most: over 40 runs, the moved keys' job 10,750 to 10,862
  and the writer's 314,097 to 314,192 (each names files by ``uuid7``); the keyed read 147,606 every run but one, the
  yardstick 58,088,460 every run.

It is on only in a pool made with ``trace_allocations=True`` (:class:`ProcessWorkers`, and
:class:`~threetears.core.shared_arrow.SharedArrowPool`), which starts ``tracemalloc`` in each worker as it starts
(:func:`trace_job_allocations`); elsewhere it is None. Never in production: ``tracemalloc`` records every Python
allocation, measured 2026-12-03 on macOS (Python 3.14) at 8.3 times the CPU of a job that makes a million small
strings (an Arrow sort of a million rows: unchanged, 0.97 times). Arrow's pool for the job costs nothing measurable
(1.00 to 1.07 times the CPU of a million-row sort and of 20,000 small arrays; the set-up and read, the type cache
cleared, 4 microseconds a job), but it is not on alone either: it must be kept for the worker's life (a buffer the job
made, even an empty one, frees through it whenever it goes, so a pool let go is a use after free: a crash, seen), one
small object a job (57 bytes of Python wrapper and Arrow's few of its own), which a production worker running jobs
for days would pile up; and Arrow's share alone, without Python's, bounds nothing.
"""

from __future__ import annotations

import asyncio
import ctypes
import enum
import os
import sys
import threading
import time
import traceback
import tracemalloc
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from typing import Any, Final

from threetears.core.arrow_pool import JobArrowPool
from threetears.core.process_memory import REPORT_SECONDS, HolderSize, job_name, job_running, register_holder
from threetears.core.processes import freeze_start_heap, start_pool_worker, start_worker_server
from threetears.core.utils.cpu_quota import arrow_io_threads, effective_cpu_count
from threetears.interfaces.errors import sendable_error
from threetears.observe import contain, get_logger
from threetears.observe.metrics import counter, gauge

__all__ = [
    "JobCost",
    "JobMeter",
    "MemoryMeasure",
    "ProcessWorkers",
    "job_cost",
    "job_costs",
    "meter_job_cost",
    "trace_job_allocations",
    "with_job_cost",
    "with_job_costs",
]

log = get_logger(__name__)

#: the scalar types that cross as they are
_PLAIN_SCALARS = (bytes, str, int, float, bool, type(None))

#: the containers that cross when everything in them does
_PLAIN_CONTAINERS = (tuple, list, frozenset)


def require_plain(value: Any, *, what: str) -> int:
    """refuse a value that is not plain data (see the module docstring); answer the bytes of its bytes and text, found
    in the same walk (what a job's arguments hold while it is out: :class:`ProcessWorkers`' memory-report holder).

    :param value: the value
    :ptype value: Any
    :param what: what it is, for the message
    :ptype what: str
    :return: the length of every bytes and text in it, summed
    :rtype: int
    :raises TypeError: when the value, or anything in it, is not plain data
    """
    pending = [value]
    size = 0
    while pending:
        item = pending.pop()
        if isinstance(item, (bytes, str)):
            size += len(item)
            continue
        if isinstance(item, _PLAIN_SCALARS) or isinstance(item, type):
            continue
        if isinstance(item, _PLAIN_CONTAINERS):
            pending.extend(item)
            continue
        raise TypeError(
            f"{what} holds a {type(item).__name__}: a worker process is handed plain data (bytes, text, numbers, "
            "and tuples, lists and frozensets of them), never an object"
        )
    return size


class MemoryMeasure(enum.StrEnum):
    """how a job's peak memory was measured (the module docstring says what each counts)."""

    #: Linux: the resident high-water mark (``VmHWM``), reset through ``/proc/self/clear_refs`` as the job starts;
    #: counts the shared pages the job touched
    RESIDENT_HIGH_WATER = "resident_high_water"
    #: macOS: the physical footprint's interval high-water, reset by ``proc_reset_footprint_interval``
    FOOTPRINT_HIGH_WATER = "footprint_high_water"
    #: no per-job peak on this platform (or the reset was refused, or the job ran inline): the bytes are None
    NOT_MEASURED = "not_measured"


#: what a job's cost crosses the process as: cpu seconds, wall seconds, how its memory was measured, the bytes at its
#: start and at its peak (None for not measured), and the bytes it allocated at its peak (None where its worker does
#: not trace allocations). Plain data (:func:`require_plain`)
PlainCost = tuple[float, float, str, int | None, int | None, int | None]


@dataclass(frozen=True, slots=True)
class JobCost:
    """what one job cost the process that ran it, measured there around the job.

    :ivar cpu_seconds: the CPU seconds, user and system, the worker process spent during the job, every thread of it
        (an inline job's: its thread's)
    :ivar wall_seconds: the seconds the job took inside the worker, from its start to its end
    :ivar memory: how the bytes were measured; :attr:`MemoryMeasure.NOT_MEASURED` with both bytes None
    :ivar start_bytes: the measure at the job's start (the high-water mark just reset: the memory held then)
    :ivar peak_bytes: the highest the measure reached while the job ran
    :ivar allocated_bytes: the bytes the job allocated at its peak, counted by the allocators (Arrow's pool for the
        job, and ``tracemalloc``'s peak less its start): the same for the same job every run, what a test bounds a
        job's memory by (the module docstring says what it sees). None where the worker does not trace allocations
        (a pool made without ``trace_allocations``, an inline job)
    """

    cpu_seconds: float
    wall_seconds: float
    memory: MemoryMeasure
    start_bytes: int | None
    peak_bytes: int | None
    allocated_bytes: int | None = None

    @property
    def added_bytes(self) -> int | None:
        """the memory the job added at its peak: its peak less its start; None where not measured.

        :return: bytes
        :rtype: int | None
        """
        if self.peak_bytes is None or self.start_bytes is None:
            return None
        return max(0, self.peak_bytes - self.start_bytes)

    @classmethod
    def of_plain(cls, plain: PlainCost) -> JobCost:
        """the cost a worker sent (:meth:`JobMeter.ended`).

        :param plain: the cost as it crossed
        :ptype plain: PlainCost
        :return: the cost
        :rtype: JobCost
        """
        cpu, wall, memory, start, peak, allocated = plain
        return cls(
            cpu_seconds=cpu,
            wall_seconds=wall,
            memory=MemoryMeasure(memory),
            start_bytes=start,
            peak_bytes=peak,
            allocated_bytes=allocated,
        )


class _RusageInfoV4(ctypes.Structure):
    """macOS ``struct rusage_info_v4`` (``<sys/resource.h>``): only the footprint fields are read."""

    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        *(
            (name, ctypes.c_uint64)
            for name in (
                "ri_user_time",
                "ri_system_time",
                "ri_pkg_idle_wkups",
                "ri_interrupt_wkups",
                "ri_pageins",
                "ri_wired_size",
                "ri_resident_size",
                "ri_phys_footprint",
                "ri_proc_start_abstime",
                "ri_proc_exit_abstime",
                "ri_child_user_time",
                "ri_child_system_time",
                "ri_child_pkg_idle_wkups",
                "ri_child_interrupt_wkups",
                "ri_child_pageins",
                "ri_child_elapsed_abstime",
                "ri_diskio_bytesread",
                "ri_diskio_byteswritten",
                "ri_cpu_time_qos_default",
                "ri_cpu_time_qos_maintenance",
                "ri_cpu_time_qos_background",
                "ri_cpu_time_qos_utility",
                "ri_cpu_time_qos_legacy",
                "ri_cpu_time_qos_user_initiated",
                "ri_cpu_time_qos_user_interactive",
                "ri_billed_system_time",
                "ri_serviced_system_time",
                "ri_logical_writes",
                "ri_lifetime_max_phys_footprint",
                "ri_instructions",
                "ri_cycles",
                "ri_billed_energy",
                "ri_serviced_energy",
                "ri_interval_max_phys_footprint",
                "ri_runnable_time",
            )
        ),
    ]


#: ``RUSAGE_INFO_V4``, the flavor ``proc_pid_rusage`` fills :class:`_RusageInfoV4` for
_RUSAGE_INFO_V4: Final = 4

#: Linux's file whose ``5`` resets the process's resident high-water mark (``VmHWM``) to its resident memory now
_CLEAR_REFS: Final = "/proc/self/clear_refs"


def _darwin_calls() -> tuple[Any, Any] | None:
    """macOS's ``proc_reset_footprint_interval`` and ``proc_pid_rusage``, from the C library this process loaded;
    None where they are not (not macOS, or a macOS without them).

    :return: the two calls
    :rtype: tuple[Any, Any] | None
    """
    if sys.platform != "darwin":
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    reset = getattr(libc, "proc_reset_footprint_interval", None)
    rusage = getattr(libc, "proc_pid_rusage", None)
    if reset is None or rusage is None:
        return None
    reset.argtypes = [ctypes.c_int]
    reset.restype = ctypes.c_int
    rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(_RusageInfoV4)]
    rusage.restype = ctypes.c_int
    return reset, rusage


#: macOS's footprint calls, found once as the module loads; None elsewhere
_DARWIN: Final = _darwin_calls()

#: how this platform measures a job's peak, before any reset is tried (a refused reset measures none)
_PLATFORM_MEASURE: Final = (
    MemoryMeasure.RESIDENT_HIGH_WATER
    if os.path.exists(_CLEAR_REFS)
    else MemoryMeasure.FOOTPRINT_HIGH_WATER
    if _DARWIN is not None
    else MemoryMeasure.NOT_MEASURED
)


def _status_bytes(field: str) -> int | None:
    """a ``kB`` field of ``/proc/self/status``, in bytes; None where it is not there.

    :param field: the field, with its colon (``VmHWM:``)
    :ptype field: str
    :return: bytes
    :rtype: int | None
    """
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith(field):
                return int(line.split()[1]) * 1024
    return None


def _footprint_high_water() -> int | None:
    """macOS: the physical footprint's interval high-water; None when the call fails.

    :return: bytes
    :rtype: int | None
    """
    if _DARWIN is None:
        return None
    info = _RusageInfoV4()
    if _DARWIN[1](os.getpid(), _RUSAGE_INFO_V4, ctypes.byref(info)) != 0:
        return None
    return int(info.ri_interval_max_phys_footprint)


def _reset_high_water() -> tuple[MemoryMeasure, int | None]:
    """reset this process's high-water mark to its memory now, and read it: a job's start.

    :return: how it is measured, and the bytes now; (``NOT_MEASURED``, None) where it cannot be reset
    :rtype: tuple[MemoryMeasure, int | None]
    """
    try:
        if _PLATFORM_MEASURE is MemoryMeasure.RESIDENT_HIGH_WATER:
            with open(_CLEAR_REFS, "w") as clear:
                clear.write("5")
            start = _status_bytes("VmHWM:")
        elif _PLATFORM_MEASURE is MemoryMeasure.FOOTPRINT_HIGH_WATER and _DARWIN is not None:
            start = None if _DARWIN[0](os.getpid()) != 0 else _footprint_high_water()
        else:
            return MemoryMeasure.NOT_MEASURED, None
    except OSError:
        # NOSILENT: the reset refused (a sandbox's /proc): this job's peak is not measured, said so on its cost
        return MemoryMeasure.NOT_MEASURED, None
    if start is None:
        return MemoryMeasure.NOT_MEASURED, None
    return _PLATFORM_MEASURE, start


def _high_water(memory: MemoryMeasure) -> int | None:
    """the high-water mark now, as ``memory`` measures it: a job's peak, read at its end.

    :param memory: how the job's start was measured
    :ptype memory: MemoryMeasure
    :return: bytes; None for not measured
    :rtype: int | None
    """
    try:
        if memory is MemoryMeasure.RESIDENT_HIGH_WATER:
            return _status_bytes("VmHWM:")
        if memory is MemoryMeasure.FOOTPRINT_HIGH_WATER:
            return _footprint_high_water()
    except OSError:
        # NOSILENT: /proc unreadable at the job's end: its peak is not measured, said so on its cost
        return None
    return None


def trace_job_allocations() -> None:
    """trace what each job of this worker allocates (:attr:`JobCost.allocated_bytes`): ``tracemalloc`` started for the
    process's life. A worker's start, in a pool made with ``trace_allocations=True``; a test's, never production's
    (the module docstring says what it costs). Started already, it changes nothing.

    :return: nothing
    :rtype: None
    """
    if not tracemalloc.is_tracing():
        tracemalloc.start()


class _TracedAllocations:
    """what one job allocates, counted by the allocators (the module docstring says how): set up just before the job,
    read just after (:meth:`ended`), which puts the worker's Arrow pool back. One job at a time a process, so the
    default Arrow pool and the traced peak it resets are the job's alone.
    """

    __slots__ = ("_arrow", "_python")

    def __init__(self) -> None:
        self._arrow = JobArrowPool()
        # the interpreter's type cache holds a reference to each attribute name it caches, and drops one as another
        # name takes its slot, by the names' addresses: a string made at import, held by the cache alone, was freed
        # mid-job in some workers and not others, and the same job's figure moved by 45 to 110 bytes (measured
        # 2026-12-03, 4 of 12 fresh processes). Cleared here (the C API's public ``PyType_ClearCache``), those strings
        # go before the start is read: 16 of 16 the same to the byte
        ctypes.pythonapi.PyType_ClearCache()
        # last, so the set-up's own objects are in the start, not the job's peak
        tracemalloc.reset_peak()
        self._python = tracemalloc.get_traced_memory()[0]

    def ended(self) -> int | None:
        """the bytes the job allocated at its peak; the worker's Arrow pool put back whatever happens.

        :return: bytes; None when tracing stopped during the job (the job stopped it)
        :rtype: int | None
        """
        try:
            traced = tracemalloc.is_tracing()
            python_peak = tracemalloc.get_traced_memory()[1]
        finally:
            arrow_peak = self._arrow.ended()
        if not traced:
            return None
        return arrow_peak + max(0, python_peak - self._python)


class JobMeter:
    """a job's cost, measured in the process that runs it: started just before the job, ended just after
    (:meth:`ended`). One job at a time a process: the high-water mark it resets is the process's. In a worker that
    traces allocations (:func:`trace_job_allocations`) it counts what the job allocated too.

    :param inline: the job runs on a thread of the serving process (``inline=True``): that thread's CPU, and no memory
    :ptype inline: bool
    """

    __slots__ = ("_allocations", "_cpu", "_inline", "_memory", "_start", "_wall")

    def __init__(self, *, inline: bool = False) -> None:
        self._inline = inline
        if inline:
            self._memory, self._start = MemoryMeasure.NOT_MEASURED, None
        else:
            self._memory, self._start = _reset_high_water()
        # after the high-water reset and before the clocks: its set-up is in neither the job's figure nor its CPU
        self._allocations = _TracedAllocations() if not inline and tracemalloc.is_tracing() else None
        self._cpu = time.thread_time() if inline else time.process_time()
        self._wall = time.perf_counter()

    def ended(self) -> PlainCost:
        """the job's cost, as it crosses back (:meth:`JobCost.of_plain`).

        :return: the cost
        :rtype: PlainCost
        """
        wall = time.perf_counter() - self._wall
        cpu = (time.thread_time() if self._inline else time.process_time()) - self._cpu
        allocated = None if self._allocations is None else self._allocations.ended()
        peak = _high_water(self._memory)
        if peak is None:
            return cpu, wall, MemoryMeasure.NOT_MEASURED.value, None, None, allocated
        return cpu, wall, self._memory.value, self._start, peak, allocated


#: the attribute a job's error carries its cost on, in the serving process (:func:`with_job_cost`)
_COST_ATTRIBUTE: Final = "threetears_job_cost"


def with_job_cost(error: BaseException, cost: JobCost) -> BaseException:
    """``error``, carrying the cost of the job that raised it (:func:`job_cost`); set in the serving process, after
    the error crossed, so it never rides the error's own pickle.

    :param error: the job's error
    :ptype error: BaseException
    :param cost: the job's cost
    :ptype cost: JobCost
    :return: the error
    :rtype: BaseException
    """
    setattr(error, _COST_ATTRIBUTE, cost)
    return error


def job_cost(error: BaseException) -> JobCost | None:
    """the cost of the worker job that raised ``error``, as :class:`ProcessWorkers` and
    :class:`~threetears.core.shared_arrow.SharedArrowPool` raise it; None for an error no job raised (a worker that
    died, ``BrokenProcessPool``, sends none).

    :param error: the error a pool raised
    :ptype error: BaseException
    :return: the job's cost
    :rtype: JobCost | None
    """
    cost = getattr(error, _COST_ATTRIBUTE, None)
    return cost if isinstance(cost, JobCost) else None


#: the attribute a call that ran several jobs carries every job's cost on, in the serving process
#: (:func:`with_job_costs`)
_COSTS_ATTRIBUTE: Final = "threetears_job_costs"


def with_job_costs(error: BaseException, costs: Sequence[JobCost]) -> BaseException:
    """``error``, carrying the cost of every worker job the call that raised it ran (:func:`job_costs`): the jobs that
    finished and, when a job raised it, that job's, in the order the call gives them. Set in the serving process, after
    the error crossed, as :func:`with_job_cost` is; the raising job's own cost (:func:`job_cost`) is left as it is.

    :param error: the call's error
    :ptype error: BaseException
    :param costs: every job's cost the call ran, the raising job's included
    :ptype costs: Sequence[JobCost]
    :return: the error
    :rtype: BaseException
    """
    setattr(error, _COSTS_ATTRIBUTE, tuple(costs))
    return error


def job_costs(error: BaseException) -> tuple[JobCost, ...]:
    """every worker job's cost the call that raised ``error`` ran: the finished jobs' and the raising job's, in the
    order the call gives them (``delta_list.delta_list_position`` the order run, ``delta_list.delta_file_ranges_at``
    the tables' order, :meth:`ProcessWorkers.run_each_costed` the sets' order). An error a single job raised answers
    that job's cost alone (:func:`job_cost`); an error no job raised and no multi-job call carried answers ``()``.

    :param error: the error a pool, or a call running several of its jobs, raised
    :ptype error: BaseException
    :return: the jobs' costs
    :rtype: tuple[JobCost, ...]
    """
    held = getattr(error, _COSTS_ATTRIBUTE, None)
    if isinstance(held, tuple) and all(isinstance(cost, JobCost) for cost in held):
        return held
    cost = job_cost(error)
    return () if cost is None else (cost,)


_JOBS = counter(
    "threetears_worker_jobs",
    description="worker jobs ended (returned or raised), by pool, job and how their peak memory was measured",
    label_names=("pool", "job", "memory"),
)
_JOB_CPU = counter(
    "threetears_worker_job_cpu_seconds",
    description="CPU seconds (user and system) worker processes spent in jobs, by pool and job",
    label_names=("pool", "job"),
)
_JOB_WALL = counter(
    "threetears_worker_job_wall_seconds",
    description="seconds worker jobs took inside their workers, by pool and job",
    label_names=("pool", "job"),
)
_JOB_ADDED = counter(
    "threetears_worker_job_peak_added_bytes",
    description="memory worker jobs added at their peak, summed over the jobs whose peak was measured, by pool and job",
    label_names=("pool", "job"),
)
_JOB_PEAK = gauge(
    "threetears_worker_job_peak_bytes",
    description="the last measured worker job's peak memory (its worker's high-water mark), by pool and job",
    label_names=("pool", "job"),
)


def _job_name(job: Callable[..., Any]) -> str:
    """a job's name for its metrics: its module and qualified name (a module function's, one per job in the code).

    :param job: the job
    :ptype job: Callable[..., Any]
    :return: the name
    :rtype: str
    """
    return f"{getattr(job, '__module__', None) or '?'}.{getattr(job, '__qualname__', type(job).__name__)}"


def meter_job_cost(pool: str, job: Callable[..., Any], cost: JobCost) -> None:
    """count a job's cost in the serving process's metrics, by pool and job name: jobs, CPU and wall seconds, and,
    where measured, the memory added at the peak and the last peak.

    :param pool: the pool's name
    :ptype pool: str
    :param job: the job
    :ptype job: Callable[..., Any]
    :param cost: what it cost
    :ptype cost: JobCost
    :return: nothing
    :rtype: None
    """
    name = _job_name(job)
    _JOBS.labels(pool=pool, job=name, memory=cost.memory.value).inc()
    _JOB_CPU.labels(pool=pool, job=name).inc(cost.cpu_seconds)
    _JOB_WALL.labels(pool=pool, job=name).inc(cost.wall_seconds)
    added = cost.added_bytes
    if added is not None and cost.peak_bytes is not None:
        _JOB_ADDED.labels(pool=pool, job=name).inc(added)
        _JOB_PEAK.labels(pool=pool, job=name).set(cost.peak_bytes)


class _RemoteTraceback(Exception):
    """the traceback a job's error had in its worker, set as the error's cause in the serving process (as
    ``concurrent.futures`` sets it for an error a worker raises).

    :param text: the formatted traceback
    :ptype text: str
    """

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text

    def __str__(self) -> str:
        """
        :return: the traceback
        :rtype: str
        """
        return self.text


def _private_bytes() -> int:
    """this process's private memory: its anonymous resident pages (Linux ``RssAnon``), never the shared files it maps;
    0 where there is no ``/proc`` (a laptop: nothing judged). As ``shared_arrow.private_bytes`` reads it.

    :return: bytes
    :rtype: int
    """
    try:
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("RssAnon:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        # NOSILENT: no /proc: nothing to judge a worker by
        pass
    return 0


#: what a worker sends back for one job: its answer (None when it raised); its error as it crosses (None when it
#: returned) and that error's traceback in the worker; its cost (:class:`JobMeter`); and the worker's private bytes
#: after it, for a pool that judges its workers by them (None for one that does not)
_Sent = tuple[Any, BaseException | None, str | None, PlainCost, int | None]


def _worker_call(job: Callable[..., Any], args: tuple[Any, ...], judged: bool) -> _Sent:
    """:func:`_plain_call` in a worker, measured (:class:`JobMeter`): what the job raises goes back, with its cost, as
    itself when it survives a pickle round trip, else as its text with its type named
    (:func:`~threetears.interfaces.errors.sendable_error`). An error the serving process cannot rebuild fails the
    executor's result thread, which breaks the whole pool (``BrokenProcessPool``) and every job it holds, for one
    job's error. The error is sent as part of the answer, not raised, so its cost crosses with it whatever the error
    pickles (as :class:`~threetears.core.shared_arrow.SharedArrowPool`'s jobs send theirs).

    :param job: the job, a module function
    :ptype job: Callable[..., Any]
    :param args: its arguments
    :ptype args: tuple[Any, ...]
    :param judged: the pool judges its workers by their private memory after a job (:func:`_private_bytes`)
    :ptype judged: bool
    :return: what the worker sends back (:data:`_Sent`)
    :rtype: _Sent
    """
    # the report's job mark outside the meter: its two resident reads are text reads of /proc (a 131,072-byte buffer
    # each on Python 3.14), the worker's report, not the job's cost (as SharedArrowPool's _run_job keeps it)
    with job_running(job_name(job)):
        meter = JobMeter()
        try:
            answer = _plain_call(job, args)
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- sent back and raised in the serving process: itself, or its text when it cannot cross
            cost = meter.ended()
            # any job's error, whatever its type: the worker stops it here only to send it, with its cost, to the
            # serving process, which raises it to the caller; contained (logged and counted in the worker) as
            # SharedArrowPool's jobs are. After the meter ends, so the log line is not counted in the job's cost
            contain(exc, log=log, what="a worker job failed; raised in the serving process", level="warning")
            trace = "".join(traceback.format_exception(exc))
            return None, sendable_error(exc), trace, cost, _private_bytes() if judged else None
        cost = meter.ended()
    return answer, None, None, cost, _private_bytes() if judged else None


def _worker_start(
    serving: int,
    process_name: str | None,
    cpu_threads: int,
    io_threads: int,
    initializer: Callable[..., object] | None,
    initargs: tuple[Any, ...],
    trace_allocations: bool = False,
    role: str = "worker",
    report_seconds: float = REPORT_SECONDS,
) -> None:
    """a worker's start: :func:`~threetears.core.processes.start_pool_worker`, then allocation tracing where the pool
    asks for it (:func:`trace_job_allocations`), then the pool's own initializer, then what it holds frozen out of the
    collector (:func:`~threetears.core.processes.freeze_start_heap`), so a collection walks only what its jobs made.

    :param serving: the serving process's pid
    :ptype serving: int
    :param process_name: the name the worker gives itself; None to keep the fork server's
    :ptype process_name: str | None
    :param cpu_threads: the most threads Arrow's CPU pool runs
    :ptype cpu_threads: int
    :param io_threads: the most threads Arrow's I/O pool runs
    :ptype io_threads: int
    :param initializer: the pool's initializer; None for none
    :ptype initializer: Callable[..., object] | None
    :param initargs: its arguments
    :ptype initargs: tuple[Any, ...]
    :param trace_allocations: trace what each job allocates (a test's pool)
    :ptype trace_allocations: bool
    :param role: the pool's name in the worker's memory report
    :ptype role: str
    :param report_seconds: seconds between the worker's memory reports
    :ptype report_seconds: float
    :return: nothing
    :rtype: None
    """
    start_pool_worker(serving, process_name, cpu_threads, io_threads, role, report_seconds)
    if trace_allocations:
        trace_job_allocations()
    if initializer is not None:
        initializer(*initargs)
    freeze_start_heap()


def _plain_call(job: Callable[..., Any], args: tuple[Any, ...]) -> Any:
    """run a job in a worker, refusing an answer that is not plain data.

    :param job: the job, a module function
    :ptype job: Callable[..., Any]
    :param args: its arguments
    :ptype args: tuple[Any, ...]
    :return: its answer
    :rtype: Any
    :raises TypeError: when the answer is not plain data
    """
    answer = job(*args)
    require_plain(answer, what=f"the answer of {job_name(job)}")
    return answer


class ProcessWorkers:
    """a pool of worker processes for one kind of CPU work, made at its first job.

    :param workers: the most processes, side by side
    :ptype workers: int
    :param name: the work, for the log
    :ptype name: str
    :param process_name: the name each worker gives itself as it starts, as ``ps`` and ``/proc/<pid>/comm`` say it
        on Linux (:func:`~threetears.core.processes.name_process`, cut to 15 bytes): every worker the fork server
        forks has its command line, so this tells this pool's workers from another's; None keeps the server's
    :ptype process_name: str | None
    :param private_bytes: a worker holding more private memory (``RssAnon``) than this after a job is replaced before
        the next: the pool is let go (its jobs running end first) and a fresh one made, so what a job's scratch
        allocated goes back to the system. None judges none
    :ptype private_bytes: int | None
    :param initializer: run once in each worker as it starts, after its own start (priority, thread bounds, name),
        as :class:`~threetears.core.shared_arrow.SharedArrowPool` takes it: a module function, to prepare what every
        job of the pool needs (a test rig's fixtures, a consumer's own setup); None for none
    :ptype initializer: Callable[..., object] | None
    :param initargs: the initializer's arguments: plain data
    :ptype initargs: tuple[Any, ...]
    :param trace_allocations: each worker traces what its jobs allocate (:attr:`JobCost.allocated_bytes`), from its
        start: a test's pool that bounds a job's memory, never production's (``tracemalloc``'s cost: the module
        docstring)
    :ptype trace_allocations: bool
    :param memory_report_seconds: seconds between each worker's memory reports
        (:func:`~threetears.core.process_memory.start_memory_report`, labelled by ``process_name``, else ``name``)
    :ptype memory_report_seconds: float
    """

    def __init__(
        self,
        *,
        workers: int,
        name: str,
        process_name: str | None = None,
        private_bytes: int | None = None,
        initializer: Callable[..., object] | None = None,
        initargs: tuple[Any, ...] = (),
        trace_allocations: bool = False,
        memory_report_seconds: float = REPORT_SECONDS,
    ) -> None:
        if workers < 1:
            raise ValueError("a pool needs a worker")
        require_plain(initargs, what=f"the initializer arguments of the {name!r} pool")
        self._initializer = initializer
        self._initargs = initargs
        self._trace_allocations = trace_allocations
        self._workers = workers
        self._name = name
        self._process_name = process_name
        self._private_bytes = private_bytes
        self._memory_report_seconds = memory_report_seconds
        #: held while a thread makes, replaces or shuts the pool: never by the event loop
        self._lock = threading.Lock()
        self._pool: ProcessPoolExecutor | None = None
        self._broken = False
        #: a worker held past ``private_bytes`` after a job: the pool is replaced at the next job. Set on the loop
        self._stale = False
        #: pools replaced for a worker past ``private_bytes``: a diagnostic, written under ``_lock``
        self.retired = 0
        #: the jobs given to workers and not yet answered, and their arguments' bytes (the joined keys a pass hands
        #: over, say), held here while they are out: kept by :meth:`run_each` on the loop, read by the process's memory
        #: report (:meth:`_in_flight_size`). Why (local run 16, 2026-12-07): each hand-off held a table's keys in the
        #: serving process three or four times over, and nothing measured it
        self._in_flight_jobs = 0
        self._in_flight_bytes = 0
        register_holder(self, f"process_workers.{name}", ProcessWorkers._in_flight_size)

    def _in_flight_size(self) -> HolderSize:
        """the jobs out with workers: their arguments' bytes, and how many.

        :return: its size
        :rtype: HolderSize
        """
        return HolderSize(nbytes=self._in_flight_bytes, count=self._in_flight_jobs)

    @property
    def workers(self) -> int:
        """the most processes the pool runs side by side.

        :return: the count
        :rtype: int
        """
        return self._workers

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        """``job(*args)`` in a worker, or on the caller's thread when ``inline``; the loop only waits. Its cost is
        counted (:func:`meter_job_cost`); :meth:`run_costed` gives it too.

        :param job: the job: a module function, importable by name in a fresh process
        :ptype job: Callable[..., Any]
        :param args: its arguments: plain data
        :ptype args: Any
        :param inline: run it here, for work below the caller's measured bound
        :ptype inline: bool
        :return: its answer: plain data
        :rtype: Any
        :raises TypeError: when an argument or the answer is not plain data
        :raises BrokenProcessPool: when its worker died (the pool is replaced at the next job)
        :raises Exception: what the job raised, carrying its cost (:func:`job_cost`)
        """
        answer, _ = await self.run_costed(job, *args, inline=inline)
        return answer

    async def run_costed(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> tuple[Any, JobCost]:
        """:meth:`run`, with what the job cost, measured where it ran (:class:`JobCost`).

        :param job: the job: a module function, importable by name in a fresh process
        :ptype job: Callable[..., Any]
        :param args: its arguments: plain data
        :ptype args: Any
        :param inline: run it here, for work below the caller's measured bound: its CPU is the caller's thread's, its
            memory not measured
        :ptype inline: bool
        :return: its answer, plain data, and its cost
        :rtype: tuple[Any, JobCost]
        :raises TypeError: when an argument or the answer is not plain data
        :raises BrokenProcessPool: when its worker died (the pool is replaced at the next job)
        :raises Exception: what the job raised, carrying its cost (:func:`job_cost`)
        """
        require_plain(args, what=f"the arguments of {job_name(job)}")
        if not inline:
            [costed] = await self.run_each_costed(job, [args])
            return costed
        meter = JobMeter(inline=True)
        try:
            answer = _plain_call(job, args)
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- re-raised as itself, its cost on it
            cost = JobCost.of_plain(meter.ended())
            meter_job_cost(self._name, job, cost)
            with_job_cost(exc, cost)
            raise
        cost = JobCost.of_plain(meter.ended())
        meter_job_cost(self._name, job, cost)
        return answer, cost

    async def run_each(self, job: Callable[..., Any], argument_sets: Sequence[tuple[Any, ...]]) -> list[Any]:
        """``job`` once per argument set, side by side across the workers; the answers in the sets' order. Each
        run's cost is counted (:func:`meter_job_cost`); :meth:`run_each_costed` gives them too.

        :param job: the job: a module function, importable by name in a fresh process
        :ptype job: Callable[..., Any]
        :param argument_sets: each run's arguments: plain data
        :ptype argument_sets: Sequence[tuple[Any, ...]]
        :return: each run's answer
        :rtype: list[Any]
        :raises TypeError: when an argument or an answer is not plain data
        :raises BrokenProcessPool: when a worker died (the pool is replaced at the next job)
        :raises Exception: what a run raised (the first in the sets' order), carrying its cost (:func:`job_cost`) and
            every run's (:func:`job_costs`)
        """
        return [answer for answer, _ in await self.run_each_costed(job, argument_sets)]

    async def run_each_costed(
        self, job: Callable[..., Any], argument_sets: Sequence[tuple[Any, ...]]
    ) -> list[tuple[Any, JobCost]]:
        """:meth:`run_each`, with what each run cost, measured in its worker (:class:`JobCost`).

        Every run ends before any error is raised: a run's error is the first in the sets' order, carrying its cost
        (:func:`job_cost`) and every run's, in the sets' order (:func:`job_costs`), and every run's cost is counted.

        :param job: the job: a module function, importable by name in a fresh process
        :ptype job: Callable[..., Any]
        :param argument_sets: each run's arguments: plain data
        :ptype argument_sets: Sequence[tuple[Any, ...]]
        :return: each run's answer and cost
        :rtype: list[tuple[Any, JobCost]]
        :raises TypeError: when an argument or an answer is not plain data
        :raises BrokenProcessPool: when a worker died (the pool is replaced at the next job)
        :raises Exception: what a run raised
        """
        sent = sum(require_plain(args, what=f"the arguments of {job_name(job)}") for args in argument_sets)
        if not argument_sets:
            return []
        self._in_flight_jobs += len(argument_sets)
        self._in_flight_bytes += sent
        try:
            sent_back = await self._answers(job, argument_sets)
        finally:
            self._in_flight_jobs -= len(argument_sets)
            self._in_flight_bytes -= sent
        costed: list[tuple[Any, JobCost]] = []
        failed: BaseException | None = None
        for answer, raised, trace, plain, _ in sent_back:
            cost = JobCost.of_plain(plain)
            meter_job_cost(self._name, job, cost)
            if raised is not None and failed is None:
                # the worker's traceback as the cause, as the executor sets it for an error raised in a worker
                raised.__cause__ = None if trace is None else _RemoteTraceback(trace)
                failed = with_job_cost(raised, cost)
            costed.append((answer, cost))
        self._judge(job, [private for *_, private in sent_back if private is not None])
        if failed is not None:
            try:
                raise with_job_costs(failed, [cost for _, cost in costed])
            finally:
                # the error raises through this frame, which holds it (``failed``, ``raised``, ``sent_back``): let
                # go here, or error -> traceback -> this frame -> error is a cycle only a full collection frees, with
                # every local of every frame in it (frames_released's WHY)
                del failed, raised, sent_back
        return costed

    async def _answers(self, job: Callable[..., Any], argument_sets: Sequence[tuple[Any, ...]]) -> list[_Sent]:
        """:meth:`run_each_costed`'s runs submitted and answered, a dead worker's death said in the pool's words.

        :param job: the job
        :ptype job: Callable[..., Any]
        :param argument_sets: each run's arguments, checked
        :ptype argument_sets: Sequence[tuple[Any, ...]]
        :return: what each run's worker sent back (:data:`_Sent`)
        :rtype: list[_Sent]
        :raises BrokenProcessPool: when a worker died (the pool is replaced at the next job)
        :raises Exception: what a run raised
        """
        futures = await asyncio.to_thread(self._submitted, job, list(argument_sets))
        try:
            return list(await asyncio.gather(*(asyncio.wrap_future(future) for future in futures)))
        except BrokenProcessPool as error:
            if not self._broken:
                log.warning(
                    "a worker process died; its pool is replaced at the next job",
                    extra={"extra_data": {"pool": self._name}},
                )
            self._broken = True
            # the executor's own words name no pool and no job: the caller's error says which, and where the cause is
            raise BrokenProcessPool(
                f"a worker process of the {self._name!r} pool died running {job_name(job)} (killed, or a crash in "
                "native code: its stderr holds the fault's traceback); the pool is replaced at the next job"
            ) from error
        finally:
            # each future holds its error, and the error raises through this frame: let go of them, or the two are a
            # cycle (run_each_costed's let-go)
            del futures

    def _judge(self, job: Callable[..., Any], privates: list[int]) -> None:
        """mark the pool stale when a worker held past ``private_bytes`` after a job: replaced at the next job.

        :param job: the job the runs ran, for the log
        :ptype job: Callable[..., Any]
        :param privates: each run's worker's private bytes after it (none for a pool that judges none)
        :ptype privates: list[int]
        :return: nothing
        :rtype: None
        """
        if self._private_bytes is None or not privates:
            return
        held = max(privates)
        if held > self._private_bytes and not self._stale:
            log.info(
                "a worker process held past its private memory after a job; its pool is replaced at the next job",
                extra={
                    "extra_data": {
                        "pool": self._name,
                        "job": job_name(job),
                        "private_bytes": held,
                        "bound": self._private_bytes,
                    }
                },
            )
            self._stale = True

    def _submitted(self, job: Callable[..., Any], argument_sets: list[tuple[Any, ...]]) -> list[Future[Any]]:
        """submit each run to the pool, made (or replaced, after a worker died) first: on a thread.

        :param job: the job
        :ptype job: Callable[..., Any]
        :param argument_sets: each run's arguments
        :ptype argument_sets: list[tuple[Any, ...]]
        :return: each run's future
        :rtype: list[Future[Any]]
        """
        with self._lock:
            if self._pool is not None and (self._broken or self._stale):
                # a stale pool's jobs running end first (shutdown without waiting lets them); none is given to it again
                self._pool.shutdown(wait=False)
                self._pool = None
                if self._stale:
                    self.retired += 1
                self._stale = False
            if self._pool is None:
                # the CPUs this process may use, read here (the workers share its cgroup and affinity) and handed to
                # each worker, which bounds its native pools by them before any job imports one (start_pool_worker)
                cpus = effective_cpu_count()
                self._pool = ProcessPoolExecutor(
                    max_workers=self._workers,
                    mp_context=start_worker_server(),
                    initializer=_worker_start,
                    initargs=(
                        os.getpid(),
                        self._process_name,
                        cpus,
                        arrow_io_threads(cpus),
                        self._initializer,
                        self._initargs,
                        self._trace_allocations,
                        self._process_name or self._name,
                        self._memory_report_seconds,
                    ),
                )
                self._broken = False
            pool = self._pool
            judged = self._private_bytes is not None
            return [pool.submit(_worker_call, job, args, judged) for args in argument_sets]

    async def close(self, *, wait: bool = True) -> None:
        """shut the workers down; the next job starts a fresh pool.

        ``wait=False`` is the stop bound's: a serving process stopping within a deadline cannot wait for a job that
        may run for minutes, so every job not started is cancelled and every worker terminated at once (``SIGTERM``,
        :meth:`~concurrent.futures.ProcessPoolExecutor.terminate_workers`); a job running fails its caller with
        ``BrokenProcessPool``. A job's work is left as a killed process leaves it, so a job that writes must leave
        nothing a reader takes until its last rename (every job of this kind does).

        :param wait: wait for the jobs running to end; False cancels and terminates them
        :ptype wait: bool
        :return: nothing
        :rtype: None
        """
        if wait:
            await asyncio.to_thread(self._close)
        else:
            self._terminate()

    def _close(self) -> None:
        """:meth:`close`, on a thread.

        :return: nothing
        :rtype: None
        """
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)

    def _terminate(self) -> None:
        """:meth:`close` without waiting: the pool taken, its queued jobs cancelled, its workers terminated. Never
        blocks: ``terminate_workers`` signals each process and shuts the pool down without joining it.

        The pool is taken without the lock (a thread making the pool holds it for as long as the fork server takes to
        start): one swap, on the event loop; a job submitted to the old pool meanwhile fails as broken, which is what a
        stopping process's job does.

        :return: nothing
        :rtype: None
        """
        pool, self._pool = self._pool, None
        if pool is None:
            return
        # shuts the pool down without waiting and cancels its queued jobs, then signals each live worker
        pool.terminate_workers()
        log.info(
            "process workers terminated without waiting (a bounded stop)", extra={"extra_data": {"pool": self._name}}
        )
