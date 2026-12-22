"""a virtual-time event loop for tests of code timed on the event loop's clock: idle waits cost no wall-clock time.

**Why it is public.** The lease tests here use it, and consumers testing their own lease-driven code (the reports
pod's ``tests/pod/test_cut_claims.py``, over ``pod/cut_claims.py``) need the same loop; they copied it while it was
a private test module. One copy, here, under :mod:`threetears.core.testing`, so a fix reaches every suite.

:class:`VirtualTimeLoop` is a stock selector loop whose clock stands still while work is ready and
jumps straight to the next timer when nothing is: the production code runs unchanged, and every
interleaving is a function of the schedule alone. Thread work (``asyncio.to_thread``, ``run_in_executor`` with the
default executor) costs no virtual time and is answered on the loop's next pass, every pending result at once in the
order it was asked, never as its thread happens to finish on the real clock; work outside the loop that
answers through a future no executor counts (a worker process's run) holds the clock while it runs by counting itself
in ``loop.virtual_clock.holding``.
Code timed on the event loop's clock
(``loop.time()``, ``asyncio.sleep``, ``asyncio.timeout``) runs on it; code that reads the wall clock
(``time.monotonic``, ``datetime.now``) does not, and a test of such code cannot use it for that clock.
"""

from __future__ import annotations

import asyncio
import functools
import selectors
import queue
from collections.abc import Callable, Coroutine
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any

__all__ = ["VirtualTimeLoop", "in_virtual_time"]

#: how long, on the REAL clock, the virtual loop waits for I/O when nothing at all is scheduled
#: before calling the test deadlocked -- rather than hanging the run.
_IDLE_REAL_SECONDS = 5.0
#: how long, on the REAL clock, the loop waits for thread or held work before calling the test stuck
_WORK_REAL_SECONDS = 60.0


class _VirtualClock:
    """the one clock a :class:`VirtualTimeLoop` and its selector share."""

    def __init__(self) -> None:
        self.now = 0.0
        #: how many pieces of work outside the loop hold the clock: the loop waits for them on the real clock
        self.holding = 0


# parity-exempt: a thread pool whose futures the loop completes, in the order asked, rather than its threads
class _OrderedPool(ThreadPoolExecutor):
    """the loop's default executor: each submitted call runs on a thread, but its future is completed only by
    :meth:`answer`, on the loop's own pass, every finished call in the order it was submitted."""

    def __init__(self) -> None:
        super().__init__(thread_name_prefix="virtual-time")
        #: (the thread's future, the future handed back), in the order submitted; thread-safe by the queue
        self._asked: queue.SimpleQueue[tuple[Future[Any], Future[Any]]] = queue.SimpleQueue()
        #: whether :meth:`shutdown` has joined every thread: the loop waits for it on the real clock
        self.joined = False

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        """join the threads, then mark the pool joined.

        :param wait: whether to wait for the threads
        :ptype wait: bool
        :param cancel_futures: whether to cancel calls not yet started
        :ptype cancel_futures: bool
        :return: nothing
        :rtype: None
        """
        super().shutdown(wait=wait, cancel_futures=cancel_futures)
        self.joined = True

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        """``fn`` on a thread, its result handed back through a future :meth:`answer` completes.

        :param fn: the call
        :ptype fn: Callable[..., Any]
        :param args: its positional arguments
        :ptype args: Any
        :param kwargs: its keyword arguments
        :ptype kwargs: Any
        :return: the future the loop completes in order
        :rtype: Future[Any]
        """
        handed: Future[Any] = Future()
        self._asked.put((super().submit(fn, *args, **kwargs), handed))
        return handed

    def answer(self) -> bool:
        """wait on the real clock for every call submitted so far, then complete each in the order submitted.

        :return: whether any call was answered
        :rtype: bool
        :raises RuntimeError: when a call does not finish within the real-clock bound
        """
        asked: list[tuple[Future[Any], Future[Any]]] = []
        while not self._asked.empty():
            asked.append(self._asked.get_nowait())
        if not asked:
            return False
        _, late = wait([work for work, _ in asked], timeout=_WORK_REAL_SECONDS)
        if late:
            raise RuntimeError("virtual-time loop waited for a thread that never answered: the test is stuck")
        for work, handed in asked:
            if not handed.set_running_or_notify_cancel():
                continue
            error = work.exception()
            if error is not None:
                handed.set_exception(error)
            else:
                handed.set_result(work.result())
        return True


# parity-exempt: a selector that delegates every registration to the platform's default selector and only changes how long select() waits
class _AdvancingSelector(selectors.BaseSelector):
    """polls the real selector without blocking, and advances virtual time instead of waiting.

    The loop asks ``select(timeout)`` with ``timeout`` the time until its next timer (``0`` when
    work is ready). Nothing arriving on a real file descriptor means nothing could happen before that
    timer, so the clock moves to it at once.
    """

    def __init__(self, clock: _VirtualClock, pool: _OrderedPool, joining: Callable[[], bool]) -> None:
        self._inner = selectors.DefaultSelector()
        self._clock = clock
        self._pool = pool
        #: whether the loop is joining its executor's threads: asyncio waits for that on a timer, which this clock
        #: would pass at once
        self._joining = joining

    def register(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        """register a file object with the real selector."""
        return self._inner.register(fileobj, events, data)

    def unregister(self, fileobj: Any) -> selectors.SelectorKey:
        """unregister a file object from the real selector."""
        return self._inner.unregister(fileobj)

    def modify(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        """change a registered file object's events or data on the real selector."""
        return self._inner.modify(fileobj, events, data)

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        """what is ready now, never waiting: with nothing ready, the clock moves ``timeout`` ahead instead."""
        ready = self._inner.select(0)
        # the thread work asked since the last pass, answered on this pass in the order asked, the clock standing: a
        # pass, not the real clock, says when a result lands, so a test spinning on ``sleep(0)`` sees it too
        if self._pool.answer() or ready or (timeout is not None and timeout <= 0):
            return ready
        if self._clock.holding or self._joining():
            # work outside the loop answers by waking it (a worker process's future): wait for it, the clock standing
            ready = self._inner.select(_WORK_REAL_SECONDS)
            if not ready:
                raise RuntimeError("virtual-time loop waited for held work that never answered: the test is stuck")
        elif timeout is not None:
            self._clock.now += timeout
        else:
            # nothing scheduled and nothing ready: only another thread could wake the loop now.
            ready = self._inner.select(_IDLE_REAL_SECONDS)
            if not ready:
                raise RuntimeError("virtual-time loop is idle with nothing scheduled: the test deadlocked")
        return ready

    def close(self) -> None:
        """close the real selector."""
        self._inner.close()

    def get_key(self, fileobj: Any) -> selectors.SelectorKey:
        """a registered file object's key, from the real selector."""
        return self._inner.get_key(fileobj)

    def get_map(self) -> Any:
        """the real selector's map of file objects to keys."""
        return self._inner.get_map()


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    """a selector event loop whose ``time()`` is virtual and skips every idle wait."""

    def __init__(self) -> None:
        self.virtual_clock = _VirtualClock()
        pool = _OrderedPool()
        super().__init__(selector=_AdvancingSelector(self.virtual_clock, pool, lambda: self._joining(pool)))
        self.set_default_executor(pool)

    def _joining(self, pool: _OrderedPool) -> bool:
        # asyncio's own flag, set by shutdown_default_executor before it starts the joining thread and arms its
        # 300 s timer (CPython since 3.9): the clock stands until the pool says its threads are joined
        return bool(getattr(self, "_executor_shutdown_called", False)) and not pool.joined

    def time(self) -> float:
        """the virtual clock's time."""
        return self.virtual_clock.now


def in_virtual_time(test: Callable[..., Coroutine[Any, Any, None]]) -> Callable[..., None]:
    """run an async test body to completion on a fresh :class:`VirtualTimeLoop`.

    :param test: the async test function
    :ptype test: Callable[..., Coroutine[Any, Any, None]]
    :return: a synchronous test pytest collects with the same fixtures
    :rtype: Callable[..., None]
    """

    @functools.wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        asyncio.run(test(*args, **kwargs), loop_factory=VirtualTimeLoop)

    return run
