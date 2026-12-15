"""the one owner of every ``concurrent.futures`` private name ``threetears.core`` depends on.

:meth:`~threetears.core.shared_arrow.SharedArrowPool._shut_down` kills the live workers of a pool one of whose
workers died before its waiting shutdown, so the wait joins only processes already dead (why, with the numbers, at
that method). The executor's public ``kill_workers`` does the kill, but it shuts the executor down without waiting as
well (``_force_shutdown``: ``shutdown(wait=False, cancel_futures=True)``), which drops the executor's thread and
queues before the waiting shutdown can join them: the waiting shutdown then waits for nothing, and the sweep after it
runs before the processes are reaped. So this module kills the processes alone, as ``_force_shutdown`` does, and
leaves the one waiting shutdown to the caller.

**Verified against CPython 3.14.9** (``Lib/concurrent/futures/process.py``). Moving to a new release: read
``ProcessPoolExecutor._force_shutdown`` and ``shutdown`` in it, confirm ``_processes`` still maps each live worker's
pid to its ``multiprocessing`` process and is set to None by ``shutdown``, and run
``packages/core/tests/unit/shared_arrow/test_shared_arrow_replacement.py`` on it.

The surface, and why each is used:

``ProcessPoolExecutor._processes``
    :func:`kill_live_workers` and :func:`a_worker_died`. The executor's worker processes by pid; None once it is shut
    down. ``kill_workers`` reads the same map; the standard library offers no public view of an executor's processes.

``concurrent.futures.process._ExecutorManagerThread``
    :func:`executor_of`. The thread an executor answers its jobs on, and hears its workers' deaths on (it waits on
    their sentinels); the standard library names no such thread publicly. Read by
    :mod:`threetears.core.testing.unheard_deaths` alone, which holds that thread from hearing a death.

``ProcessPoolExecutor._pending_work_items``
    :func:`jobs_taken`. The jobs an executor has taken and not yet answered; no public count exists. Read by
    :mod:`threetears.core.testing.unheard_deaths` alone.
"""

from __future__ import annotations

import threading
from concurrent.futures import ProcessPoolExecutor, process as futures_process

__all__ = ["a_worker_died", "executor_of", "jobs_taken", "kill_live_workers"]


def kill_live_workers(pool: ProcessPoolExecutor) -> None:
    """kill every live worker of ``pool`` (``SIGKILL``), touching nothing else of the executor: its waiting
    shutdown, after, joins them. What ``ProcessPoolExecutor.kill_workers`` kills, without its shutdown.

    :param pool: the executor
    :ptype pool: ProcessPoolExecutor
    :return: nothing
    :rtype: None
    """
    # copied first: the executor's thread removes a worker it joined
    processes = tuple((pool._processes or {}).values())
    for process in processes:
        try:
            alive = process.is_alive()
        except ValueError:  # NOSILENT: joined and closed already (as _force_shutdown skips it): nothing to kill
            continue
        if alive:
            try:
                process.kill()
            except ProcessLookupError:  # NOSILENT: it ended between the two, which is what the kill was for
                continue


def a_worker_died(pool: ProcessPoolExecutor) -> bool:
    """whether a worker of ``pool`` has ended, as its process says it (``is_alive``): never blocks. A forked or
    spawned worker's end shows once its exit is collected (by the fork server for a forked one, which says it on the
    process's sentinel); the executor's own thread hears the same sentinel, on its own schedule.

    :param pool: the executor
    :ptype pool: ProcessPoolExecutor
    :return: whether one has
    :rtype: bool
    """
    # copied first: the executor's thread removes a worker it joined
    processes = tuple((pool._processes or {}).values())
    for process in processes:
        try:
            if not process.is_alive():
                return True
        except ValueError:  # NOSILENT: joined and closed already: it ended
            return True
    return False


def executor_of(thread: threading.Thread) -> ProcessPoolExecutor | None:
    """the executor whose own thread ``thread`` is: the one it answers jobs on and hears its workers' deaths on.

    :param thread: a thread
    :ptype thread: threading.Thread
    :return: its executor; None for any other thread, or once the executor is gone
    :rtype: ProcessPoolExecutor | None
    """
    if not isinstance(thread, futures_process._ExecutorManagerThread):
        return None
    executor: ProcessPoolExecutor | None = thread.executor_reference()
    return executor


def jobs_taken(pool: ProcessPoolExecutor) -> int:
    """the jobs ``pool`` has taken and not yet answered.

    :param pool: the executor
    :ptype pool: ProcessPoolExecutor
    :return: how many
    :rtype: int
    """
    return len(pool._pending_work_items)
