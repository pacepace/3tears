"""a virtual-time event loop for tests of code timed on the event loop's clock: idle waits cost no wall-clock time.

**Why it is public.** The lease tests here use it, and consumers testing their own lease-driven code (the reports
pod's ``tests/pod/test_cut_claims.py``, over ``pod/cut_claims.py``) need the same loop; they copied it while it was
a private test module. One copy, here, under :mod:`threetears.core.testing`, so a fix reaches every suite.

:class:`VirtualTimeLoop` is a stock selector loop whose clock stands still while work is ready and
jumps straight to the next timer when nothing is: the production code runs unchanged, and every
interleaving is a function of the schedule alone. Thread work (``asyncio.to_thread``, ``run_in_executor`` with the
default executor) costs no virtual time and is answered on the loop's next pass, every pending result at once in the
order it was asked, never as its thread happens to finish on the real clock; work outside the loop that
answers through a future no executor counts (a worker process's run) holds the clock with :meth:`VirtualTimeLoop.held`.
Code timed on the event loop's clock
(``loop.time()``, ``asyncio.sleep``, ``asyncio.timeout``) runs on it; code that reads the wall clock
(``time.monotonic``, ``datetime.now``) does not, and a test of such code cannot use it for that clock.
"""

from __future__ import annotations

import asyncio
import functools
import selectors
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import Executor, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from typing import Any, TypeVar, TypeVarTuple, Unpack

__all__ = ["VirtualTimeLoop", "in_virtual_time"]

#: how long, on the REAL clock, the virtual loop waits for I/O when nothing at all is scheduled
#: before calling the test deadlocked -- rather than hanging the run.
_IDLE_REAL_SECONDS = 5.0
#: how long, on the REAL clock, the loop waits for thread or held work before calling the test stuck
_WORK_REAL_SECONDS = 60.0
_T = TypeVar("_T")
_Args = TypeVarTuple("_Args")


class _VirtualClock:
    """the one clock a :class:`VirtualTimeLoop` and its selector share."""

    def __init__(self) -> None:
        self.now = 0.0


# parity-exempt: a selector that delegates every registration to the platform's default selector and only changes how long select() waits
class _AdvancingSelector(selectors.BaseSelector):
    """polls the real selector without blocking, and advances virtual time instead of waiting.

    The loop asks ``select(timeout)`` with ``timeout`` the time until its next timer (``0`` when
    work is ready). Nothing arriving on a real file descriptor means nothing could happen before that
    timer, so the clock moves to it at once.
    """

    def __init__(self, clock: _VirtualClock, loop: VirtualTimeLoop) -> None:
        self._inner = selectors.DefaultSelector()
        self._clock = clock
        self._loop = loop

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
        if self._loop.answer_threads() or ready or (timeout is not None and timeout <= 0):
            return ready
        if self._loop.holding:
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
        #: how many pieces of work outside the loop hold the clock (:meth:`held`)
        self.holding = 0
        self._pool = ThreadPoolExecutor(thread_name_prefix="virtual-time")
        #: the thread work asked and not yet answered, in the order asked: this loop's own, read only on its thread
        self._asked: list[tuple[Future[Any], asyncio.Future[Any]]] = []
        super().__init__(selector=_AdvancingSelector(self.virtual_clock, self))
        self.set_default_executor(self._pool)

    def time(self) -> float:
        """the virtual clock's time."""
        return self.virtual_clock.now

    def run_in_executor(
        self, executor: Executor | None, func: Callable[[Unpack[_Args]], _T], *args: Unpack[_Args]
    ) -> asyncio.Future[_T]:
        """``func`` run on a thread, answered on the loop's next pass (the default executor), or on ``executor`` with
        the clock held while it runs.

        :param executor: an executor, or None for the loop's own
        :ptype executor: Executor | None
        :param func: the work
        :ptype func: Callable
        :param args: its arguments
        :ptype args: Any
        :return: its answer
        :rtype: asyncio.Future
        """
        if executor is None:
            answer: asyncio.Future[_T] = self.create_future()
            self._asked.append((self._pool.submit(func, *args), answer))
            return answer
        self.holding += 1
        future = super().run_in_executor(executor, func, *args)
        future.add_done_callback(self._released)
        return future

    def _released(self, _: asyncio.Future[Any]) -> None:
        self.holding -= 1

    async def shutdown_default_executor(self, timeout: float | None = None) -> None:
        """join the loop's threads with no bound: ``asyncio.run``'s bound is a timer, which on this clock passes at once.

        :param timeout: ignored
        :ptype timeout: float | None
        :return: nothing
        :rtype: None
        """
        await super().shutdown_default_executor(timeout=None)

    @contextmanager
    def held(self) -> Iterator[None]:
        """hold the clock while work outside the loop runs (a worker process's run awaited through its future), so it
        costs no virtual time and the clock moves by the schedule alone.

        :return: a context that holds the clock
        :rtype: Iterator[None]
        """
        self.holding += 1
        try:
            yield
        finally:
            self.holding -= 1

    def answer_threads(self) -> bool:
        """wait on the real clock for every thread asked, then answer each in the order asked; whether any was.

        :return: whether any thread work was answered
        :rtype: bool
        :raises RuntimeError: when a thread does not answer within the real-clock bound
        """
        if not self._asked:
            return False
        asked, self._asked = self._asked, []
        _, late = wait([work for work, _ in asked], timeout=_WORK_REAL_SECONDS)
        if late:
            raise RuntimeError("virtual-time loop waited for a thread that never answered: the test is stuck")
        for work, answer in asked:
            if answer.cancelled():
                continue
            error = work.exception()
            if error is not None:
                answer.set_exception(error)
            else:
                answer.set_result(work.result())
        return True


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
