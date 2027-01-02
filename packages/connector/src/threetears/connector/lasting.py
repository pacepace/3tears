"""the tasks that live as long as the connector does, all started here.

One that fails is recorded, shown in ``status`` and started again, with longer and longer waits. So none of them is gone while the
session still says that it is connected.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType
from typing import Final

from threetears.observe import cancel_and_wait, contain, get_logger

__all__ = ["Lasting"]

log = get_logger(__name__)

#: the longest wait before one is started again, in seconds
_LONGEST: Final[float] = 30

#: one that has run for so long since it failed works again, in seconds
_WORKS: Final[float] = 60


class Lasting:
    """the tasks that are kept running. See the module."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, first_wait: float = 1.0) -> None:
        """keep nothing yet.

        :param clock: the time, in seconds, that is never set back
        :ptype clock: Callable[[], float]
        :param first_wait: how long it waits before one that failed is started again, in seconds
        :ptype first_wait: float
        """
        self._clock = clock
        self._first_wait = first_wait
        self._tasks: Mapping[str, asyncio.Task[None]] = MappingProxyType({})
        self._failed: Mapping[str, tuple[str, float]] = MappingProxyType({})

    def start(self, what: str, run: Callable[[], Awaitable[None]]) -> None:
        """run something until it returns or :meth:`end` is called.

        :param what: what it does, for people
        :ptype what: str
        :param run: it. It is called again after it failed
        :ptype run: Callable[[], Awaitable[None]]
        :return: nothing
        :rtype: None
        """
        self._tasks = MappingProxyType({**self._tasks, what: asyncio.create_task(self._keep(what, run), name=what)})

    async def _keep(self, what: str, run: Callable[[], Awaitable[None]]) -> None:
        """run it, and again whenever it fails.

        :param what: what it does
        :ptype what: str
        :param run: it
        :ptype run: Callable[[], Awaitable[None]]
        :return: nothing, once it returned
        :rtype: None
        """
        wait = self._first_wait
        while True:
            began = self._clock()
            try:
                await run()
                return
            except Exception as exc:  # noqa: BLE001 -- recorded and shown; it is started again
                contain(exc, log=log, what=f"{what} failed and is started again", level="error")
                now = self._clock()
                self._failed = MappingProxyType({**self._failed, what: (type(exc).__name__, now)})
                if now - began > _WORKS:
                    wait = self._first_wait
            await asyncio.sleep(wait)
            wait = min(wait * 2, _LONGEST)

    @property
    def trouble(self) -> str:
        """what failed lately and may not work.

        :return: a sentence without its end, or ``""`` when all of it works
        :rtype: str
        """
        now = self._clock()
        failed = [f"{what} ({why})" for what, (why, at) in self._failed.items() if now - at < _WORKS]
        return (
            f"{', '.join(failed)} failed in the last minute and was started again. Its log says more" if failed else ""
        )

    async def end(self, *whats: str) -> None:
        """stop them, and wait until they have ended.

        :param whats: which; all when none is named
        :ptype whats: str
        :return: nothing
        :rtype: None
        """
        ending = {what: task for what, task in self._tasks.items() if not whats or what in whats}
        self._tasks = MappingProxyType({what: task for what, task in self._tasks.items() if what not in ending})
        for task in ending.values():
            await cancel_and_wait(task)
