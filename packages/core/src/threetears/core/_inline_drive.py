"""whether the code running now is a coroutine :func:`~threetears.core.keyed.run_inline` drives.

Such a coroutine must never suspend: no loop resumes it, whether or not one runs on this thread (synchronous code a
loop called may drive one too, so a running loop does not tell the two apart). So work a keyed helper keeps off a loop
goes through :func:`off_loop`, which does it where it stands when driven inline; a helper that hands work anywhere
else (a worker process) asks :data:`DRIVEN_INLINE` first.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from typing import ParamSpec, TypeVar

__all__ = ["DRIVEN_INLINE", "off_loop"]

_P = ParamSpec("_P")
_T = TypeVar("_T")

#: true while :func:`~threetears.core.keyed.run_inline` runs its coroutine; false everywhere else
DRIVEN_INLINE: ContextVar[bool] = ContextVar("threetears_keyed_driven_inline", default=False)


async def off_loop(work: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """``work``'s answer, done on a thread so the loop runs beside it; done here when driven inline, where there is no
    loop to spare and nothing to resume the caller.

    :param work: the work, safe on any thread
    :ptype work: Callable[_P, _T]
    :param args: its arguments
    :ptype args: _P.args
    :param kwargs: its keyword arguments
    :ptype kwargs: _P.kwargs
    :return: its answer
    :rtype: _T
    """
    if DRIVEN_INLINE.get():
        return work(*args, **kwargs)
    return await asyncio.to_thread(work, *args, **kwargs)
