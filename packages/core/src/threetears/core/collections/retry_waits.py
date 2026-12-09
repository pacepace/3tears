"""The wait before a failed pass of the copy follower, or a failed round of the writer's fold, is tried again.

**Why a module of its own.** Both retry the same way: the same work again after a wait doubled each failure in a row,
from the first to the longest, never forced sooner by a poke (every key heard pokes a copy, every commit pokes the
fold). The fold took the copy follower's waits by importing them from ``copy_follower``; a leaf holding only the waits
lets each import them without the other's module.
"""

from __future__ import annotations

from typing import Final

__all__ = ["RETRY_WAITS"]

#: the wait before a failed pass or round is tried again: doubled each failure from the first, up to the second
#: (seconds)
RETRY_WAITS: Final = (1.0, 60.0)
