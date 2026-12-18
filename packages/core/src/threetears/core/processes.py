"""Worker processes started by a fork server of their own, each exiting when the serving process dies.

**Started by a server, never by the serving process.** A pool's worker started with ``spawn`` is a ``fork_exec`` of
the whole serving process, run with the interpreter lock held: on macOS, which has no ``vfork``, it lasts as long as
the process is large, and a pool started or replaced mid-load stalls the event loop (40-77 ms at 1.2-1.9 GB, reports
2026-11-17: faulthandler on the late tick, the loop's thread in ``spawnv_passfds``). :func:`start_worker_server`
starts multiprocessing's fork server, a small single-threaded process, and the resource tracker, once; every worker of
a pool made in its context (the one it returns) is then forked by that server over its socket, and the serving process
forks nothing more. ``preload`` names modules the server imports as it starts, so each worker it forks holds them
already: a worker's start then costs no imports, and the pod holds their pages once, shared until written (reports'
full start 30.0-30.8 s, 22.7-24.0 s with its job modules preloaded, 2026-11-17). Start it as the pod starts, on a
thread: its own start is the one ``fork_exec`` left.

**Exiting with the serving process.** A spawned pool's worker waits on its call queue. When its parent is killed
(SIGKILL, an out-of-memory kill, a test runner's worker that died), the queue never reports an end, so the worker
waits for ever: an orphan holding its memory. :func:`exit_with_parent`, called from the pool's ``initializer``, ends
it instead::

    ProcessPoolExecutor(mp_context=start_worker_server(), initializer=exit_with_parent, initargs=(1.0, os.getpid()))

A daemon thread compares :func:`os.getppid` with the parent the worker started under, once a second, and calls
:func:`os._exit` when it changes (the orphan is adopted by another process). A worker the fork server forked has the
server for its parent, and the server lives while any worker it forked does (each holds the server's liveness pipe):
watching its parent alone, such a worker outlived its killed serving process for ever. Given ``serving``, the thread
watches that process too and exits once it is gone; the server, its last worker gone, exits after it. Not given, it
is the process that started the worker (``multiprocessing.parent_process()``: the serving process for a worker the
server forked, the parent for a spawned one), named by the pid handed over at the start rather than read as the
parent when the watch begins: a parent killed while the worker still imported its modules has left it adopted by
init by then, and a watch of that parent never ends. It runs on every
platform. Linux's ``prctl(PR_SET_PDEATHSIG)`` is not used: it fires when the *thread* that spawned the worker exits,
and a pool spawns its workers from whichever thread submits first (often a short-lived one), so it would kill healthy
workers.
"""

from __future__ import annotations

import ctypes
import faulthandler
import gc
import multiprocessing
import multiprocessing.context
import os
import sys
import threading
import time
from collections.abc import Sequence
from multiprocessing import forkserver, resource_tracker
from typing import Final

from threetears.core.process_memory import REPORT_SECONDS, start_memory_report
from threetears.observe import BuildOnce, get_logger

__all__ = ["exit_with_parent", "name_process", "start_pool_worker", "start_worker_server"]

log = get_logger(__name__)

#: how often the watch compares the parent, in seconds
_INTERVAL: Final[float] = 1.0

#: how every pool's workers start: forked by multiprocessing's fork server, never by the serving process
_WORKER_START: Final = "forkserver"

#: the longest name a process holds (Linux's ``/proc/<pid>/comm``: 16 bytes with its terminating null); a longer one
#: is cut to it
_PROCESS_NAME_LENGTH: Final = 15

#: what ``prctl`` names the calling thread (the process, for its main thread) by: Linux's ``PR_SET_NAME``
_PR_SET_NAME: Final = 15

#: the variable numpy's OpenBLAS sizes the threads it starts as it loads by: one in a worker (:func:`start_pool_worker`)
_BLAS_THREADS: Final = "OPENBLAS_NUM_THREADS"

#: the variables Arrow sizes its CPU and I/O pools by as it makes them: a worker's bound (:func:`start_pool_worker`)
_ARROW_CPU_THREADS: Final = "OMP_NUM_THREADS"
_ARROW_IO_THREADS: Final = "ARROW_IO_THREADS"

#: whether this process already watches its parent
_watching = threading.Event()

#: held while the server's preload is set and the server started
_server_lock = threading.Lock()

#: the modules the server was asked to preload by the first start here, set once by that start
_server_preload: BuildOnce[None, frozenset[str]] = BuildOnce()


def _alive(pid: int) -> bool:
    """whether ``pid`` is a live process.

    :param pid: the process id
    :ptype pid: int
    :return: whether it lives
    :rtype: bool
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # the pid was taken by another user's process: the one watched is gone
        return False
    return True


def _watch(parent: int, serving: int | None, interval: float) -> None:
    """end the process once its parent is no longer ``parent``, or ``serving`` is gone.

    :param parent: the parent's pid at the start
    :ptype parent: int
    :param serving: the serving process's pid, watched too; None for the parent alone
    :ptype serving: int | None
    :param interval: seconds between looks
    :ptype interval: float
    :return: nothing (the process ends)
    :rtype: None
    """
    while os.getppid() == parent and (serving is None or _alive(serving)):
        time.sleep(interval)
    os._exit(0)


def exit_with_parent(interval: float = _INTERVAL, serving: int | None = None) -> None:
    """make this process exit when its parent dies, or ``serving`` does; a pool initializer. Once per process: a
    second call, with or without ``serving``, changes nothing.

    :param interval: seconds between looks at the parent
    :ptype interval: float
    :param serving: the serving process this worker works for, when its parent is another (the fork server); None
        for the process that started this one (``multiprocessing.parent_process()``), or the parent alone for a
        process multiprocessing did not start
    :ptype serving: int | None
    :return: nothing
    :rtype: None
    """
    if _watching.is_set():
        return
    _watching.set()
    parent = os.getppid()
    # the process that started this one, by the pid multiprocessing handed over at the start, never read as the
    # parent here: this runs after the start imported the worker's modules (1.6 s in the hub's read worker), and a
    # spawner killed meanwhile left this process adopted by init, which a watch of the parent begun now waited on
    # for ever (the hub's read worker, every one of four runs alone, 2026-11-18). For a worker the fork server forked it
    # is the serving process
    spawner = multiprocessing.parent_process()
    if serving is None and spawner is not None:
        serving = spawner.pid
    watched = None if serving == parent else serving
    threading.Thread(target=_watch, args=(parent, watched, interval), name="exit-with-parent", daemon=True).start()


def _at_most(variable: str, bound: int) -> None:
    """set ``variable`` to ``bound``, or keep the lower count the environment already gives it.

    :param variable: the environment variable
    :ptype variable: str
    :param bound: the most it may say
    :ptype bound: int
    :return: nothing
    :rtype: None
    """
    given = os.environ.get(variable, "")
    if not (given.isdigit() and 0 < int(given) <= bound):
        os.environ[variable] = str(bound)


def start_pool_worker(
    serving: int,
    process_name: str | None,
    cpu_threads: int,
    io_threads: int,
    role: str = "worker",
    report_seconds: float = REPORT_SECONDS,
) -> None:
    """a pool worker's start, its pool's ``initializer``: it exits when the serving process dies
    (:func:`exit_with_parent`, never an orphan waiting on its queue: its parent is the fork server, which outlives a
    killed serving process while any worker lives), bounds the native thread pools its jobs start, writes a native
    crash's traceback to its stderr, names itself, reports its memory under its pool's role
    (:func:`~threetears.core.process_memory.start_memory_report`), and is scheduled below the serving process, so the
    server stays responsive.

    Here, not beside the pools it serves: this module imports neither numpy nor Arrow, so the bounds are set before a
    job's import loads them, and each library sizes its pool by its own variable as it makes it.

    A process already at the lowest priority cannot go lower: macOS refuses ``nice`` past it with ``EPERM`` (Linux
    clamps). The worker then keeps the priority it has and says so once, at its start; raising there would fail the
    initializer and with it every worker of the pool (``BrokenProcessPool``).

    :param serving: the serving process's pid
    :ptype serving: int
    :param process_name: the name the worker gives itself (:func:`name_process`); None to keep the fork server's
    :ptype process_name: str | None
    :param cpu_threads: the most threads Arrow's CPU pool runs: the CPUs the process may use
        (:func:`~threetears.core.utils.cpu_quota.effective_cpu_count`)
    :ptype cpu_threads: int
    :param io_threads: the most threads Arrow's I/O pool runs (:func:`~threetears.core.utils.cpu_quota.arrow_io_threads`)
    :ptype io_threads: int
    :param role: the role its memory report is labelled by: its pool's (a bounded label, never a pid)
    :ptype role: str
    :param report_seconds: seconds between its memory reports
    :ptype report_seconds: float
    :return: nothing
    :rtype: None
    """
    exit_with_parent(serving=serving)
    # a job that aborts in native code (Arrow failing to start a thread, say) ends the worker with SIGABRT, and its
    # caller sees only BrokenProcessPool: its stderr (the pod's log) then holds the job's Python traceback, as pytest's
    # own faulthandler gives it for a test process. Without it the abort left nothing (2026-11-25)
    faulthandler.enable()
    # numpy's Linux OpenBLAS starts a thread a core as it loads (10 on a 10-CPU container, 0 with this, 2026-11-25),
    # each counted against the pod's thread limit, and no job here runs BLAS. An operator's own setting is kept
    os.environ.setdefault(_BLAS_THREADS, "1")
    # Arrow sizes its pools from the cores, never the quota: unsized, a worker's CPU pool ran a thread a core (32 on
    # monad-1's 32-core cpuset) and its I/O pool 8, beside the serving process's own, against the container's pid limit
    # (4096: test processes aborting in Arrow as a thread failed to start, 2026-11-25). A lower setting is kept
    _at_most(_ARROW_CPU_THREADS, cpu_threads)
    _at_most(_ARROW_IO_THREADS, io_threads)
    if process_name is not None:
        name_process(process_name)
    start_memory_report(role, report_seconds=report_seconds)
    try:
        os.nice(5)
    except OSError as error:
        log.warning(
            "process worker keeps its priority: it cannot be lowered further",
            extra={"extra_data": {"niceness": os.getpriority(os.PRIO_PROCESS, 0), "error": str(error)}},
        )


def freeze_start_heap() -> None:
    """leave what a pool worker holds at the end of its start out of the collector: its young generation collected,
    then the rest frozen (``gc.freeze``), so a full collection walks only what its jobs made. The last step of every
    pool worker's start, after its pool's initializer (``shared_arrow._worker_start``,
    ``process_workers._worker_start``).

    Why (2026-12-13): a shared Arrow worker runs a full collection after a job that grew it past its last release, before
    the job's value goes back (``shared_arrow._release_private``, run inside the job's call: a worker past its bound is
    judged by what it holds after it, which goes back with the value, and the executor has no step after the answer).
    A hub broker worker held ~755,000 tracked objects from the preloaded fork server, none frozen: that collection took
    115-146 ms on an M4 laptop where the job's own work took 35-45 ms, so a 12 MB copy came back in 165-225 ms
    (3.3-6.1x its bare copy, against a 2x bar); frozen, 1.5-1.8x. In ``test_shared_arrow_worker_start_heap`` (a worker
    holding 755,000 objects from its initializer, M4 laptop) the same job with a release answered in 114-116 ms against
    14-16 ms without (7.5-7.9x); frozen, 13.8-14.9 ms against 13.9-15.4 ms (1.0x). The young collection first lets the
    start's short-lived cycles go rather than keep them, and walks only that generation, as the SDK's
    ``settle_before_serving`` settles a pod before it serves.

    Never unfrozen, and safe so: what a worker's start made is held for its life (modules, its initializer's state),
    and a cycle of it that is garbage stays until the worker ends, once per worker. Every pool's worker is forked by
    the fork server and ends by ``os._exit`` (``shared_arrow._say_goodbye``'s why), so no interpreter shutdown runs
    the collector over the frozen heap: a test session's shutdown with a frozen heap aborted where DuckDB was loaded
    (``threetears.core.testing.loop_stall``'s "Unfrozen before the interpreter exits"), which a worker never runs.

    :return: nothing
    :rtype: None
    """
    gc.collect(0)
    gc.freeze()


def name_process(name: str) -> bool:
    """name this process as ``/proc/<pid>/comm`` (and ``ps``, ``top``) say it: Linux's ``prctl(PR_SET_NAME)`` on the
    calling thread, the process's main thread in a pool worker's initializer. Every worker the fork server forks has
    the server's command line, so its name is what tells one pool's workers from another's (an operator's fault aimed
    at a pool: ``aibots cluster fault kill-process --name``). Nothing elsewhere: macOS has no name another process
    reads so.

    :param name: the name, cut to :data:`_PROCESS_NAME_LENGTH` bytes
    :ptype name: str
    :return: whether the name was set (False off Linux, or when the call failed, said in the log)
    :rtype: bool
    """
    named = False
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        named = bool(libc.prctl(_PR_SET_NAME, name.encode()[:_PROCESS_NAME_LENGTH], 0, 0, 0) == 0)
        if not named:
            log.warning(
                "a worker process could not name itself",
                extra={"extra_data": {"name": name, "errno": ctypes.get_errno()}},
            )
    return named


def _preload(context: multiprocessing.context.BaseContext, wanted: frozenset[str]) -> frozenset[str]:
    """ask the fork server, before its first start, to preload ``wanted`` (on top of ``__main__``).

    :param context: the workers' context
    :ptype context: multiprocessing.context.BaseContext
    :param wanted: the modules
    :ptype wanted: frozenset[str]
    :return: ``wanted``, the modules the server starts with
    :rtype: frozenset[str]
    """
    if wanted:
        context.set_forkserver_preload(["__main__", *sorted(wanted)])
    return wanted


def start_worker_server(preload: Sequence[str] = ()) -> multiprocessing.context.BaseContext:
    """start the fork server, and the resource tracker, now (each a ``fork_exec`` of this process once: its first
    worker or first multiprocessing lock otherwise, mid-load); started already, it starts nothing. Blocking: a
    thread's work, or a pod's start, never a busy event loop's.

    ``preload`` is read by the server as it starts, on top of multiprocessing's own (``__main__``): a server already
    running keeps the modules it started with, and a worker imports what it lacks itself, as a spawned one does
    (said in the log).

    :param preload: modules the server imports as it starts, so every worker it forks holds them
    :ptype preload: Sequence[str]
    :return: the context every pool's workers start in (:data:`_WORKER_START`)
    :rtype: multiprocessing.context.BaseContext
    """
    context = multiprocessing.get_context(_WORKER_START)
    wanted = frozenset(preload)
    with _server_lock:
        started = _server_preload.get(None, lambda: _preload(context, wanted))
        if not wanted <= started:
            log.info(
                "worker fork server already started: its workers import these modules themselves",
                extra={"extra_data": {"modules": sorted(wanted - started)}},
            )
        resource_tracker.ensure_running()
        forkserver.ensure_running()
    return context
