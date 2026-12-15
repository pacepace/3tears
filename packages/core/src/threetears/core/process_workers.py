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
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any

from threetears.core.process_memory import REPORT_SECONDS, HolderSize, job_name, job_running, register_holder
from threetears.core.processes import start_pool_worker, start_worker_server
from threetears.core.utils.cpu_quota import arrow_io_threads, effective_cpu_count
from threetears.observe import get_logger

__all__ = ["ProcessWorkers"]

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


def _measured_call(job: Callable[..., Any], args: tuple[Any, ...]) -> tuple[Any, int]:
    """:func:`_plain_call`, with the worker's private memory after the job (:func:`_private_bytes`).

    :param job: the job, a module function
    :ptype job: Callable[..., Any]
    :param args: its arguments
    :ptype args: tuple[Any, ...]
    :return: its answer, and the worker's private bytes after it
    :rtype: tuple[Any, int]
    """
    return _pooled_call(job, args), _private_bytes()


def _pooled_call(job: Callable[..., Any], args: tuple[Any, ...]) -> Any:
    """:func:`_plain_call` in a worker, marked as the job its memory report names
    (:func:`~threetears.core.process_memory.job_running`).

    :param job: the job, a module function
    :ptype job: Callable[..., Any]
    :param args: its arguments
    :ptype args: tuple[Any, ...]
    :return: its answer
    :rtype: Any
    """
    with job_running(job_name(job)):
        return _plain_call(job, args)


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
    require_plain(answer, what=f"the answer of {job.__qualname__}")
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
        memory_report_seconds: float = REPORT_SECONDS,
    ) -> None:
        if workers < 1:
            raise ValueError("a pool needs a worker")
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
        """``job(*args)`` in a worker, or on the caller's thread when ``inline``; the loop only waits.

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
        :raises Exception: what the job raised
        """
        require_plain(args, what=f"the arguments of {job.__qualname__}")
        if inline:
            return _plain_call(job, args)
        [answer] = await self.run_each(job, [args])
        return answer

    async def run_each(self, job: Callable[..., Any], argument_sets: Sequence[tuple[Any, ...]]) -> list[Any]:
        """``job`` once per argument set, side by side across the workers; the answers in the sets' order.

        :param job: the job: a module function, importable by name in a fresh process
        :ptype job: Callable[..., Any]
        :param argument_sets: each run's arguments: plain data
        :ptype argument_sets: Sequence[tuple[Any, ...]]
        :return: each run's answer
        :rtype: list[Any]
        :raises TypeError: when an argument or an answer is not plain data
        :raises BrokenProcessPool: when a worker died (the pool is replaced at the next job)
        :raises Exception: what a run raised
        """
        sent = sum(require_plain(args, what=f"the arguments of {job.__qualname__}") for args in argument_sets)
        if not argument_sets:
            return []
        self._in_flight_jobs += len(argument_sets)
        self._in_flight_bytes += sent
        try:
            answers = await self._answers(job, argument_sets)
        finally:
            self._in_flight_jobs -= len(argument_sets)
            self._in_flight_bytes -= sent
        if self._private_bytes is None:
            return answers
        held = max(private for _, private in answers)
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
        return [answer for answer, _ in answers]

    async def _answers(self, job: Callable[..., Any], argument_sets: Sequence[tuple[Any, ...]]) -> list[Any]:
        """:meth:`run_each`'s runs submitted and answered, a dead worker's death said in the pool's words.

        :param job: the job
        :ptype job: Callable[..., Any]
        :param argument_sets: each run's arguments, checked
        :ptype argument_sets: Sequence[tuple[Any, ...]]
        :return: each run's answer, as the worker gave it
        :rtype: list[Any]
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
                f"a worker process of the {self._name!r} pool died running {job.__qualname__} (killed, or a crash in "
                "native code: its stderr holds the fault's traceback); the pool is replaced at the next job"
            ) from error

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
                    initializer=start_pool_worker,
                    initargs=(
                        os.getpid(),
                        self._process_name,
                        cpus,
                        arrow_io_threads(cpus),
                        self._process_name or self._name,
                        self._memory_report_seconds,
                    ),
                )
                self._broken = False
            pool = self._pool
            call = _pooled_call if self._private_bytes is None else _measured_call
            return [pool.submit(call, job, args) for args in argument_sets]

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
