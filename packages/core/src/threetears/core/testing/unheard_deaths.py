"""a :class:`~threetears.core.shared_arrow.SharedArrowPool` generation's threads held from hearing its workers' deaths.

Two threads of a generation hear a worker die, each on its own schedule: the executor's own thread (it waits on its
workers' sentinels) and the pool's watch on its workers' lifelines. A job given between the death and either of them
hearing it is the case :meth:`SharedArrowPool._given <threetears.core.shared_arrow.SharedArrowPool>` must still send
to the replacement (3tears CI, 2026-12-08). On a loaded host that gap lasts as long as a thread's wake-up; here it
lasts until the test says so, so a test of it fails on code that misses it every time, never once in many runs.

How: ``multiprocessing.connection.wait``, which both threads wait in, is replaced for the block. Each of them waits
on one more descriptor besides its own; :meth:`UnheardDeaths.hold` makes it ready, which wakes both out of the wait
they are in and parks them, and :meth:`UnheardDeaths.hear` lets them wait again, when they hear what they missed.
Every other caller of ``wait`` (another generation's threads, a process's ``is_alive``) waits as before.

The threads held are the pool's own, picked by identity: the executor thread of the pool's current generation
(:attr:`SharedArrowPool.generation <threetears.core.shared_arrow.SharedArrowPool.generation>`), never any executor
thread alive. A process holds others: a serving process's module-wide pools (``ProcessWorkers``) live as long as it
does, and so do a test process's once an earlier test used one; picked by kind, the hold found two executors and
failed (3tears pool, 2026-12-08 to 2026-12-15, four runs).
"""

from __future__ import annotations

import multiprocessing.connection
import os
import threading
from concurrent.futures import ProcessPoolExecutor
from typing import Any

from threetears.core._process_pool_internals import a_worker_died, executor_of, jobs_taken
from threetears.core.shared_arrow import SharedArrowPool

__all__ = ["UnheardDeaths"]


class UnheardDeaths:
    """a pool's generation's threads, held from hearing a death between :meth:`hold` and :meth:`hear`; a context
    manager, ``wait`` replaced for its block.

    :param pool: the pool (its current generation's executor, and its watch, named for the pool, are what is held)
    :ptype pool: SharedArrowPool
    """

    def __init__(self, pool: SharedArrowPool) -> None:
        self._pool = pool
        self._watch = f"shared-arrow-watch-{pool.name}"
        self._control, self._poke = os.pipe()
        self._heard = threading.Event()
        self._parked = threading.Semaphore(0)
        #: the threads held, named once by :meth:`hold` and never changed after
        self._held: frozenset[threading.Thread] = frozenset()
        #: the held generation's executor, named once by :meth:`hold`
        self._executor: ProcessPoolExecutor | None = None
        self._wait = multiprocessing.connection.wait

    def _listens(self, thread: threading.Thread) -> bool:
        # any executor's thread waits on the control descriptor too: which generation is the pool's is known only
        # at hold, and a thread not held is woken once and waits again as before
        return executor_of(thread) is not None or thread.name == self._watch

    def gated(self, objects: Any, timeout: float | None = None) -> list[Any]:
        """``multiprocessing.connection.wait`` for the block: a held thread parks; every other waits as before.

        :param objects: as ``wait``
        :ptype objects: Any
        :param timeout: as ``wait``
        :ptype timeout: float | None
        :return: as ``wait``
        :rtype: list[Any]
        """
        thread = threading.current_thread()
        if not self._listens(thread):
            return self._wait(objects, timeout)
        ready = self._wait([*objects, self._control], timeout)
        if self._control not in ready:
            return ready
        if thread in self._held:
            self._parked.release()
            self._heard.wait()
        return self._wait(objects, timeout)

    def hold(self) -> None:
        """park the current generation's executor thread and its watch: both out of their waits, neither hearing
        anything until :meth:`hear`. Call it with one generation alive.

        :return: nothing
        :rtype: None
        :raises AssertionError: when the two threads are not found, or do not park within 30 s
        """
        executor = self._pool.generation
        assert executor is not None, "the pool has a generation"
        held = frozenset(
            thread for thread in threading.enumerate() if thread.name == self._watch or executor_of(thread) is executor
        )
        assert len(held) == 2, f"the generation's executor thread and the watch, not {held}"
        self._held, self._executor = held, executor
        os.write(self._poke, b"x")
        for _ in held:
            assert self._parked.acquire(timeout=30), "a held thread parked"

    def died(self) -> bool:
        """whether a worker of the held generation has ended, as its processes say it (the fork server has written
        its exit to its sentinel): what the pool can observe.

        :return: whether one has
        :rtype: bool
        """
        assert self._executor is not None, "held first"
        return a_worker_died(self._executor)

    def given(self) -> bool:
        """whether the held generation's executor has taken a job on.

        :return: whether it has
        :rtype: bool
        """
        assert self._executor is not None, "held first"
        return jobs_taken(self._executor) > 0

    def hear(self) -> None:
        """let the held threads wait again: each hears what it missed.

        :return: nothing
        :rtype: None
        """
        self._heard.set()

    def __enter__(self) -> UnheardDeaths:
        """the hold for the block: enter it before the pool's first job, so every wait of its threads goes through it.

        :return: the hold
        :rtype: UnheardDeaths
        """
        multiprocessing.connection.wait = self.gated  # type: ignore[assignment]
        return self

    def __exit__(self, *_: object) -> None:
        """let the held threads hear, whatever the block did, put ``wait`` back and close the hold's descriptors.

        :return: nothing
        :rtype: None
        """
        self.hear()
        multiprocessing.connection.wait = self._wait
        os.close(self._control)
        os.close(self._poke)
