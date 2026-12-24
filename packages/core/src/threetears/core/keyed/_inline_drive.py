"""whether the code running now is a coroutine :func:`~threetears.core.keyed.run_inline` drives.

Such a coroutine must never suspend: no loop resumes it, whether or not one runs on this thread (synchronous code a
loop called may drive one too, so a running loop does not tell the two apart). A helper that hands work to a thread or
a worker process to keep it off a loop asks here first, and does the work where it stands when driven inline.
"""

from __future__ import annotations

from contextvars import ContextVar

__all__ = ["DRIVEN_INLINE"]

#: true while :func:`~threetears.core.keyed.run_inline` runs its coroutine; false everywhere else
DRIVEN_INLINE: ContextVar[bool] = ContextVar("threetears_keyed_driven_inline", default=False)
