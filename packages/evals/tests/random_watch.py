"""What a block of code calls on :class:`random.Random`, in any thread: what a result cache watching the process sees.

A cache that cannot tell a seeded generator from an unseeded one counts every call on one as an entropy read and never
serves a test that makes it. :func:`random_calls` lists those calls through :mod:`sys.monitoring`, under a tool id of
its own, so a coverage tool or a profiler already watching keeps its hook.
"""

from __future__ import annotations

import random
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from types import CodeType

__all__ = ["random_calls"]

#: The ids tried, in turn: the two sys.monitoring leaves to tools that are not a debugger, coverage, a profiler or an
#: optimizer first, then those (a test runner's recorder may hold both free ones; a debugger or a profiler is rarely
#: attached to a test run, and one that is keeps its own id).
_TOOL_IDS = (3, 4, 5, 2, 0)


def _random_target(callable_: object, arg0: object) -> str | None:
    """The name of what a call of ``callable_`` with first argument ``arg0`` calls on :class:`random.Random`, or None
    when it is something else. A method called as ``obj.method()`` arrives as the plain function with ``obj`` as
    ``arg0``; one called through a bound method (``super().seed``, a stored ``draw.shuffle``) carries its owner."""
    if isinstance(callable_, type) and issubclass(callable_, random.Random):
        return f"{callable_.__name__}()"
    name = getattr(callable_, "__name__", "?")
    owner = getattr(callable_, "__self__", None)
    if isinstance(owner, random.Random):
        return f"{type(owner).__name__}.{name}"
    if isinstance(arg0, random.Random) and getattr(type(arg0), name, None) is not None:
        return f"{type(arg0).__name__}.{name}"
    return None


@contextmanager
def random_calls() -> Iterator[list[str]]:
    """Collect, into the list it yields, each construction of and method call on a :class:`random.Random` (or a
    subclass) made while the block runs, in any thread.

    :raises RuntimeError: When every id it tries is taken.
    """
    monitoring = sys.monitoring
    tool = next((tool for tool in _TOOL_IDS if monitoring.get_tool(tool) is None), None)
    if tool is None:
        raise RuntimeError("no sys.monitoring tool id is free to watch random calls with")
    seen: list[str] = []

    def on_call(code: CodeType, offset: int, callable_: object, arg0: object) -> None:
        target = _random_target(callable_, arg0)
        if target is not None:
            seen.append(target)

    monitoring.use_tool_id(tool, "evals-random-watch")
    try:
        monitoring.register_callback(tool, monitoring.events.CALL, on_call)
        monitoring.set_events(tool, monitoring.events.CALL)
        yield seen
    finally:
        monitoring.set_events(tool, monitoring.events.NO_EVENTS)
        monitoring.register_callback(tool, monitoring.events.CALL, None)
        monitoring.free_tool_id(tool)
