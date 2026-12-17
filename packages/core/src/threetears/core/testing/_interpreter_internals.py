"""the one owner of the CPython private names the loop-stall guard depends on: ``sys._current_frames``, and
``importlib._bootstrap._find_and_load_unlocked``.

:mod:`threetears.core.testing.loop_stall` names what held a test's event loop by sampling the loop thread's stack while
a long turn runs, from a thread of its own. Python has no public way to read another thread's current frame:
``sys._current_frames`` is documented ("for internal and specialized purposes only") and is what ``faulthandler``-free
samplers use. It is read with the interpreter lock held, so a thread cannot free its state under the read (the
lock-free all-threads walk of ``faulthandler`` can, which the SDK's loop watchdog avoids for that reason).

The guard also counts no CPU a turn spends running a module's first import (owner ruling 2026-12-15, first imports
and the loop-stall guard): a first import is paid once a process, so which test pays it depends on what ran before
it, never on the code under test. Python has no public event for "an import ran": the audit hook's ``import`` event
fires as one starts, never as it ends. Every import that loads a module, whether ``import``, ``from ... import`` or
``importlib.import_module``, runs ``importlib._bootstrap._find_and_load_unlocked``; an import of a module already
loaded never does. :func:`timed_first_imports` wraps it for the block, as
:func:`~threetears.core.testing._asyncio_internals.timed_handles` wraps asyncio's callback run, and times its
outermost run on the thread's CPU clock. Not :mod:`sys.monitoring`: its event for a function left by an exception
(``PY_UNWIND``) cannot be set on one function, and an import that fails is common (``try: import x`` for an optional
dependency).

**Verified against CPython 3.14.** Moving to a new release: run ``packages/core/tests/unit/testing/test_loop_stall.py``
on it.
"""

from __future__ import annotations

import importlib
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any

__all__ = ["thread_frames", "timed_first_imports"]


def thread_frames() -> dict[int, FrameType]:
    """every live thread's current frame, by thread id.

    :return: the frames, keyed by ``threading.get_ident()``
    :rtype: dict[int, FrameType]
    """
    return sys._current_frames()


@contextmanager
def timed_first_imports(record: Callable[[float], None]) -> Iterator[None]:
    """every import that loads a module inside the block, handed to ``record`` with its thread CPU seconds as it ends,
    on the thread that ran it. An import that a module's own import runs is inside the outer one, and only the outer
    one is handed over. An import that raised is never handed over: it leaves nothing in ``sys.modules``, so the next
    attempt at the name searches and runs again, and a hold that recurs is no first import.

    :param record: takes each outermost first import's CPU seconds, called on the importing thread
    :ptype record: Callable[[float], None]
    :return: nothing; the block
    :rtype: Iterator[None]
    """
    # untyped: its stub lists only part of what it holds, and a module's type takes no assignment
    bootstrap: Any = importlib._bootstrap
    original = bootstrap._find_and_load_unlocked
    local = threading.local()

    def timed(name: str, import_: Callable[..., object]) -> object:
        depth: int = getattr(local, "depth", 0)
        local.depth = depth + 1
        began = time.thread_time() if depth == 0 else 0.0
        try:
            module = original(name, import_)
        finally:
            local.depth = depth
        if depth == 0:
            record(time.thread_time() - began)
        return module

    # named as one of importlib's own frames, which is what Python skips by: a warning a module raises on its import for
    # its importer (``stacklevel=2``) is put down to that importer, as it is without this wrapper between them
    timed.__code__ = timed.__code__.replace(co_filename=original.__code__.co_filename)
    bootstrap._find_and_load_unlocked = timed
    try:
        yield
    finally:
        bootstrap._find_and_load_unlocked = original
