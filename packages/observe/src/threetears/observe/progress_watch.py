"""say when awaited work stops making progress, and what it is waiting on.

the event-loop watchdog (:mod:`threetears.observe.loop_watchdog`) says when the loop itself is held. a loop that
runs freely can still carry a piece of work that never ends: a task parked on an await with no deadline, every
other task served around it. On cobalt dev (2026-12-16 11:35:39Z) a reports pod's browser-files move waited on a
NATS change-log read that had lost its records in a reconnect: nothing was logged for 20+ minutes, every later move
on both replicas waited behind it, and the loop watchdog had nothing to say, since the loop never stalled.

:class:`ProgressWatch` makes such a wait visible. the work tells it each step forward (:meth:`ProgressWatch.progressed`);
while it runs, when no step has come for ``quiet_seconds``, one WARNING names the work (the caller's own fields,
asked at that moment) and its await chain (:func:`_await_chain`), then again each ``quiet_seconds`` while it
stays stuck, and one INFO once it moves again. It costs one loop timer for the whole run (``call_later``), re-armed
only when it fires; a step forward stamps a float, nothing else. It polls nothing but its own memory.

:func:`_await_chain` is the chain itself: the innermost waits under a task (every task it awaits, however
deep, through ``asyncio.wait``, ``gather``, a ``TaskGroup`` or a plain ``await task``: Python's own call graph,
``asyncio.capture_call_graph``), each with its frames and the tasks that await it up to the root, bounded. Asked only
when a line is written: it walks the loop's tasks once.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any, Final

from threetears.observe.containment import contain
from threetears.observe.logging import get_logger

__all__ = ["ProgressWatch"]

log = get_logger(__name__)

#: the most frames of each task's call stack a chain carries, those nearest the wait (the loop watchdog's own bound)
_CHAIN_FRAMES: Final = 25
#: the most innermost waits a chain names; the rest are counted
_CHAIN_WAITS: Final = 8
#: the most characters a chain carries in all (the loop watchdog's own bound)
_CHAIN_CHARS: Final = 16_000


def _awaiters(graph: asyncio.FutureCallGraph | None) -> tuple[asyncio.Future[Any], ...]:
    """every future in ``graph``'s awaited-by tree, nearest first."""
    found: list[asyncio.Future[Any]] = []
    stack = [] if graph is None else list(graph.awaited_by)
    while stack:
        each = stack.pop(0)
        found.append(each.future)
        stack.extend(each.awaited_by)
    return tuple(found)


def _await_chain(
    task: asyncio.Future[Any],
    *,
    frames: int = _CHAIN_FRAMES,
    waits: int = _CHAIN_WAITS,
    chars: int = _CHAIN_CHARS,
) -> str:
    """what ``task`` is waiting on: each innermost wait under it (a task it awaits, however deep, that awaits no
    other task under it; ``task`` itself when it awaits none), as ``asyncio.format_call_graph`` writes it (its frames,
    then the tasks awaiting it up to ``task``), bounded. On the task's own loop; empty when it is done.

    :param task: the root of the work
    :ptype task: asyncio.Future[Any]
    :param frames: the most frames a task's stack carries, those nearest the wait
    :ptype frames: int
    :param waits: the most innermost waits named; the rest are counted
    :ptype waits: int
    :param chars: the most characters in all
    :ptype chars: int
    :return: the chain
    :rtype: str
    """
    if task.done():
        return ""
    under: list[asyncio.Task[Any]] = []
    awaiting: set[asyncio.Future[Any]] = set()
    for each in asyncio.all_tasks(task.get_loop()):
        if each is task or each.done():
            continue
        above = _awaiters(asyncio.capture_call_graph(each, limit=0))
        if task in above:
            under.append(each)
            # the task it waits on directly is not innermost
            awaiting.add(above[0])
    innermost: list[asyncio.Future[Any]] = [each for each in under if each not in awaiting] or [task]
    parts: list[str] = []
    used = 0
    for shown, waiting in enumerate(innermost[:waits]):
        text = asyncio.format_call_graph(waiting, limit=frames)
        if used + len(text) > chars:
            parts.append(f"... {len(innermost) - shown} more waits not shown (bounded at {chars} chars)\n")
            break
        parts.append(text)
        used += len(text)
    else:
        if len(innermost) > waits:
            parts.append(f"... {len(innermost) - waits} more waits not shown (bounded at {waits})\n")
    return "".join(parts)


class ProgressWatch:
    """one piece of work's watch: a WARNING while it makes no progress, an INFO when it moves again (the module's doc).

    :param what: the work, as each line names it ("browser files: a move")
    :ptype what: str
    :param quiet_seconds: how long the work may go without a step forward before it is said stuck, and how often it is
        said again while it stays so
    :ptype quiet_seconds: float
    :param said: the work's own fields for the WARNING, asked when it is written (on the loop; it must not block). A
        failure there is contained and the line is written without them
    :ptype said: Callable[[], Mapping[str, Any]]
    :param logger: the logger the lines are written to (the work's own module's); this module's by default
    :ptype logger: logging.Logger | None
    :raises ValueError: when ``quiet_seconds`` is not above zero
    """

    def __init__(
        self,
        what: str,
        *,
        quiet_seconds: float,
        said: Callable[[], Mapping[str, Any]],
        logger: logging.Logger | None = None,
    ) -> None:
        if quiet_seconds <= 0:
            raise ValueError(f"quiet_seconds must be above zero, not {quiet_seconds}")
        self._what = what
        self._quiet = quiet_seconds
        self._said = said
        self._log: logging.Logger = log if logger is None else logger
        self._task: asyncio.Future[Any] | None = None
        self._timer: asyncio.TimerHandle | None = None
        #: the loop's time the run began, of its last step forward (None for none yet), and when it was first said
        #: stuck in its current silence (None while it is not)
        self._began = 0.0
        self._last: float | None = None
        self._stuck_since: float | None = None
        self._steps = 0
        self._told = 0

    @property
    def stuck(self) -> bool:
        """whether the work is said stuck now (a WARNING written, no step forward since).

        :return: whether stuck
        :rtype: bool
        """
        return self._stuck_since is not None

    @property
    def told(self) -> int:
        """the WARNINGs written since the last :meth:`start`.

        :return: the count
        :rtype: int
        """
        return self._told

    def start(self, task: asyncio.Future[Any] | None = None) -> None:
        """the work begins: watched from now, on the running loop.

        :param task: the work's task, whose await chain the WARNING carries; the current task by default
        :ptype task: asyncio.Future[Any] | None
        :return: None
        :rtype: None
        """
        self.stop()
        loop = asyncio.get_running_loop()
        self._task = asyncio.current_task() if task is None else task
        self._began = loop.time()
        self._last, self._stuck_since, self._steps, self._told = None, None, 0, 0
        self._timer = loop.call_at(self._began + self._quiet, self._look)

    def progressed(self) -> None:
        """one step forward; said at INFO when it ends a silence that was said. Nothing while not started.

        :return: None
        :rtype: None
        """
        if self._timer is None:
            return
        now = asyncio.get_running_loop().time()
        before = self._began if self._last is None else self._last
        self._last = now
        self._steps += 1
        stuck, self._stuck_since = self._stuck_since, None
        if stuck is not None:
            self._log.info(
                f"{self._what}: moving again",
                extra={
                    "extra_data": {
                        "seconds_quiet": round(now - before, 3),
                        "said_stuck": self._told,
                        "steps": self._steps,
                    }
                },
            )

    def stop(self) -> None:
        """the work ended: watched no more. Said at INFO when it ended while said stuck.

        :return: None
        :rtype: None
        """
        timer, self._timer = self._timer, None
        if timer is None:
            return
        timer.cancel()
        self._task = None
        if self._stuck_since is not None:
            self._stuck_since = None
            self._log.info(f"{self._what}: ended while said stuck", extra={"extra_data": {"steps": self._steps}})

    def _look(self) -> None:
        """the timer: say the work stuck when no step has come for the bound, and look again one bound on."""
        loop = asyncio.get_running_loop()
        now = loop.time()
        since = self._began if self._last is None else self._last
        quiet = now - since
        if quiet < self._quiet:
            self._timer = loop.call_at(since + self._quiet, self._look)
            return
        self._timer = loop.call_at(now + self._quiet, self._look)
        if self._stuck_since is None:
            self._stuck_since = now
        self._told += 1
        fields: dict[str, Any] = {}
        try:
            fields.update(self._said())
        except (
            Exception
        ) as exc:  # prawduct:allow prawduct/broad-except -- the WARNING is the point; the work's own fields are a bonus
            contain(exc, log=self._log, what=f"{self._what}: the stuck line's own fields", level="warning")
        task = self._task
        self._log.warning(
            f"{self._what}: no progress for {round(quiet)} s",
            extra={
                "extra_data": {
                    **fields,
                    "seconds_quiet": round(quiet, 3),
                    "seconds_running": round(now - self._began, 3),
                    "steps": self._steps,
                    "said_stuck": self._told,
                    "await_chain": "" if task is None else _await_chain(task),
                }
            },
        )
