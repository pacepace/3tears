"""Arrow's memory pool in a serving process: the system allocator, and what the pool holds unused handed back.

pyarrow's default pool in our images is mimalloc. Its per-thread heaps keep the pages they freed for the next
allocation on that thread, and a serving process allocates from many threads (the event loop's executor, Arrow's own
pools): reports' pod held 946 MiB in it after a refresh against a fresh replica's 456 (``/proc/1/smaps``, 2026-10-26),
and ``release_unused`` did not reach the other threads' heaps. The system allocator returns freed pages to one place,
and under glibc ``release_unused`` also runs ``malloc_trim(0)``.

Only the serving process switches (:func:`use_system_pool_in_serving_process`, or
:func:`use_system_pool_if_installed` where pyarrow is optional; every tool pod's boot calls it): worker processes started by spawn
import pyarrow afresh and keep mimalloc, which is fastest for their short whole-batch work and is given back when the
worker ends.

A worker process tracing what its jobs allocate (a test's: ``process_workers.trace_job_allocations``) gives each job a
pool of its own (:class:`JobArrowPool`), whose high-water mark is the job's share in Arrow.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Final

from threetears.observe import get_logger

try:
    import pyarrow as pa

    _PYARROW = True
except ImportError:  # NOSILENT: the snapshot extra is optional; both calls refuse without it, saying so
    _PYARROW = False

__all__ = ["JobArrowPool", "release_unused", "use_system_pool_if_installed", "use_system_pool_in_serving_process"]

log = get_logger(__name__)


def _need_pyarrow() -> None:
    if not _PYARROW:
        raise ImportError("Arrow's memory pool needs pyarrow: install 3tears[snapshot]")


def use_system_pool_in_serving_process() -> str:
    """make the system allocator Arrow's default memory pool in the calling process.

    Call it once at the serving process's start, before any Arrow allocation: buffers already allocated stay in the
    pool that made them. It sets this process only: a worker started by spawn imports pyarrow afresh and keeps
    mimalloc; a child forked after the call inherits the system pool. A second call changes nothing.

    :return: the backend the default pool was before the call (``"system"`` on a second call)
    :rtype: str
    :raises ImportError: without pyarrow
    """
    _need_pyarrow()
    before = str(pa.default_memory_pool().backend_name)
    if before != "system":
        pa.set_memory_pool(pa.system_memory_pool())
    log.info(
        "Arrow's default memory pool in the serving process",
        extra={"extra_data": {"before": before, "after": str(pa.default_memory_pool().backend_name)}},
    )
    return before


def use_system_pool_if_installed() -> str | None:
    """:func:`use_system_pool_in_serving_process` for a serving start that runs with or without pyarrow.

    pyarrow is optional (the ``arrow`` and ``snapshot`` extras), and the starts every serving process passes through
    (:meth:`threetears.agent.tools.bootstrap.ToolServerBootstrap.run`, an agent pod's) serve both kinds. A process
    without pyarrow allocates no Arrow, so it has no pool to set and says so; one with it is switched.

    :return: the backend the default pool was before the call; None without pyarrow
    :rtype: str | None
    """
    if not _PYARROW:
        log.info("no pyarrow in this serving process: no Arrow memory pool to set")
        return None
    return use_system_pool_in_serving_process()


def release_unused() -> int:
    """hand back to the system what Arrow's default pool holds and no longer uses (on the system pool under glibc,
    ``malloc_trim(0)``); for a serving process once a large piece of work is over.

    :return: the bytes the pool still has allocated after it
    :rtype: int
    :raises ImportError: without pyarrow
    """
    _need_pyarrow()
    pool = pa.default_memory_pool()
    started = time.monotonic()
    pool.release_unused()
    allocated = int(pool.bytes_allocated())
    log.info(
        "Arrow's memory pool released what it held unused",
        extra={
            "extra_data": {
                "backend": pool.backend_name,
                "allocated_mib": allocated >> 20,
                "seconds": round(time.monotonic() - started, 3),
            }
        },
    )
    return allocated


#: each job's own pool (:class:`JobArrowPool`), kept for the process's life: a buffer the job made frees through the
#: pool that made it whenever it goes (after the job, in a later one, or never), an empty buffer too, so a pool let go
#: before every such buffer is a use after free (a crash, seen: a proxy pool set as the default and let go). Only in a
#: worker made to trace its jobs' allocations, which a test's pool is; one small object a job (57 bytes of Python
#: wrapper, measured, and Arrow's few of its own), tens of jobs a test worker. A worker ends by ``os._exit``
#: (multiprocessing's fork server), so no interpreter teardown drops this list first.
#:
#: WHY a tuple replaced whole (decisions 45/46, ``threetears.core.frozen_state``): pyarrow holds no reference to the
#: pool ``set_memory_pool`` makes the default, so this tuple is the only thing keeping each pool alive; letting one go
#: while a buffer it made lives crashed the worker (exit 139). Each new tuple is the old one plus the job's pool, built
#: and assigned under :data:`_KEPT_LOCK`, so no two jobs' replacements can race and drop a pool: every pool kept is in
#: every tuple after it
_KEPT_JOB_POOLS: tuple[Any, ...] = ()
#: held while :data:`_KEPT_JOB_POOLS` is replaced, so a replacement always starts from the newest tuple
_KEPT_LOCK: Final = threading.Lock()


def _keep_job_pool(pool: Any) -> None:
    """keep ``pool`` for the process's life: :data:`_KEPT_JOB_POOLS` replaced whole, under its lock (its WHY)."""
    global _KEPT_JOB_POOLS
    with _KEPT_LOCK:
        _KEPT_JOB_POOLS = (*_KEPT_JOB_POOLS, pool)


class JobArrowPool:
    """Arrow's default memory pool for one job of a worker process: a pool of the job's own (``pa.proxy_memory_pool``
    over the pool before it, every allocation passed through), made the default as the job starts, and the pool
    before put back as it ends (:meth:`ended`), which answers the most the job had allocated through Arrow at once
    (the proxy's own ``max_memory``, checked with pyarrow 25). One job at a time a process: the default pool is the
    process's. Without pyarrow, nothing is set and the job allocated nothing through Arrow.

    What it costs (2026-12-03, macOS, pyarrow 25): 1.00 to 1.07 times the CPU of a million-row sort and of 20,000 small
    arrays, and the pool kept for the process's life (:data:`_KEPT_JOB_POOLS`), which is why only a worker tracing its
    jobs' allocations makes one (``process_workers.trace_job_allocations``), never a production worker running jobs
    for days.
    """

    __slots__ = ("_before", "_job")

    def __init__(self) -> None:
        self._before: Any = None
        self._job: Any = None
        if _PYARROW:
            self._before = pa.default_memory_pool()
            self._job = pa.proxy_memory_pool(self._before)
            _keep_job_pool(self._job)
            pa.set_memory_pool(self._job)

    def ended(self) -> int:
        """put the pool before back as the default, and answer the job's high-water mark.

        :return: the most bytes the job had allocated through Arrow at once; 0 without pyarrow
        :rtype: int
        """
        if self._job is None:
            return 0
        pa.set_memory_pool(self._before)
        return int(self._job.max_memory())
