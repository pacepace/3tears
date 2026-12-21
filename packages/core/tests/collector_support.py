"""a test's setup that builds millions of Python objects on a thread pays the garbage collector's walk of them there, never
on the event loop (:func:`collected_where_built`).

Why: an automatic collection runs on whichever thread's allocation crosses its threshold, and a full one walks every
object the collector tracks. A setup that builds a stand-in log of change records on a thread (a ``ChangedRow`` a key,
a pydantic model: itself, a dict, a list and a set) leaves millions of them: 2.4 million at 600,000 keys, 3.6 million
at 1,100,000, a full walk 0.16 s and 0.33 s (2026-12-17, Python 3.14.9, an M-series laptop). The build thread paid
most of those walks, but not all: one ran on the loop, from a task's step the build's end woke (0.341 s of loop-thread
CPU in ``call_soon``) or from a pass's turn while the build ran beside the copy's 10 ms file polls (0.310 s in
``text_key_batch``, 0.290 s in ``_take_files_of``), past the stall guard's 0.25 s, on PR 1583's CI and before it, while
those turns spend 20-40 ms of their own. That walk is the setup's cost, as the guard's own ``gc.freeze`` before each
test makes an earlier test's heap: :func:`collected_where_built` keeps every automatic collection off while the block
builds (so none can land on the loop, whichever thread allocates), then walks what it built once, on the block's
thread, and starts the counters from zero, so a later full collection needs a quarter of the heap new.

That last bound did not hold: with the collection paid on the build thread, the held-cap test of the copy follower's
reset still stalled its catch-up 0.351 s in ``text_key_batch`` on the pool (one sample saw the whole turn: the
interpreter lock held throughout, as a collection holds it; the function's own work is 7 ms at 100,000 keys), its
million-key stand-in log walked again from the loop. So a setup whose records stay for the rest of its test builds
them ``frozen=True``: walked once on its thread, then frozen (``gc.freeze``, as the guard freezes an earlier test's
heap and a pod its start-up heap), so no later collection on any thread walks them. What it froze is put back and
walked on a thread as the test lets go of it (:func:`thawed_where_called`), so its cycles are freed with the test,
not at the session's end.
"""

from __future__ import annotations

import gc
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def collected_where_built(*, frozen: bool = False) -> Iterator[None]:
    """automatic collection off while the block runs, then one full collection on the block's thread as it ends.

    Run it on the thread that builds (inside the function given to ``asyncio.to_thread``), never on the loop: the
    collection it ends with walks the whole heap. The collector is put back as it was, the block raising or not.

    :param frozen: freeze the heap after the collection (``gc.freeze``), so no later collection walks what the block
        built: for records the test keeps, put back by :func:`thawed_where_called` as the test lets go of them
    :ptype frozen: bool
    :return: a context manager; the block's objects walked once as it ends
    :rtype: Iterator[None]
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        # collected (and frozen) before it is enabled again: enabled first, the loop's next allocation could start the
        # walk there
        gc.collect()
        if frozen:
            gc.freeze()
        if was_enabled:
            gc.enable()


def thawed_where_called() -> None:
    """what :func:`collected_where_built` froze put back (``gc.unfreeze``) and walked once, on the caller's thread.

    Run it on a thread (``asyncio.to_thread``), never on the loop, after the test has let go of what it built: the walk
    covers the whole heap and frees the cycles the freeze kept. It puts back what the loop-stall guard froze before the
    test too; the guard freezes the heap again before the next test.

    :return: nothing
    :rtype: None
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        gc.unfreeze()
        gc.collect()
    finally:
        if was_enabled:
            gc.enable()
