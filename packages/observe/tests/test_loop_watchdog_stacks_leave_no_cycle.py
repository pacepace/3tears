"""A stall's thread stacks leave nothing for the garbage collector: the frames the watchdog read are let go when the
line is written, never kept in a reference cycle with the watchdog's own frame.

``sys._current_frames()`` answers a dict holding the calling thread's own frame too, and that frame, once it returns,
holds its caller's frame (``f_back``), whose local the dict is: dict -> frame -> frame -> dict, a cycle only a full
collection frees. Every other thread's frame in the dict was kept with it, each holding its locals as they were when
it returned: a pool's feeder thread caught mid-send kept the pickled call's view (``Connection._send``'s ``buf``, a
``memoryview`` of the ``BytesIO`` ``ForkingPickler.dumps`` wrote), and the collector, finalizing that ``BytesIO`` while
the view was still there, printed "Exception ignored while finalizing file <_io.BytesIO>: BufferError: Existing
exports of data: object cannot be re-sized" (reports' dev pods, 2026-12-16 04:35:01Z, a 219 s browser-files move of
317 worker jobs, and 04:36:02Z; the frames printed were only where the collection ran).
"""

from __future__ import annotations

import gc
import io
import multiprocessing
import sys
import threading
import types
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from threetears.observe import loop_watchdog as module

from packages.observe.tests.loop_watchdog_test_support import Log, Watched

#: pytest-timeout's default method is SIGALRM, the signal the held-loop dump owns (test_loop_watchdog_threads.py)
pytestmark = pytest.mark.timeout(600, method="thread")

#: a pickled call bigger than a pipe holds, so its send waits for the reader, as a pool's feeder does for its worker
_CALL_BYTES = 4 << 20


@contextmanager
def _nothing_left_for_the_collector() -> Iterator[None]:
    """fail on anything the collector finalizes (``sys.unraisablehook``), or finds in a cycle with the watchdog's frame
    or holding a view of a ``BytesIO``, from what the block left."""
    gc.collect()
    unraisable: list[Any] = []
    before = sys.unraisablehook
    sys.unraisablehook = unraisable.append
    gc.disable()
    try:
        yield
        gc.set_debug(gc.DEBUG_SAVEALL)
        gc.collect()
    finally:
        gc.set_debug(0)
        gc.enable()
        sys.unraisablehook = before
    cycled = sorted(
        {
            o.f_code.co_qualname
            for o in gc.garbage
            if isinstance(o, types.FrameType) and o.f_code.co_filename == module.__file__
        }
    )
    views = sum(isinstance(o, memoryview | io.BytesIO) for o in gc.garbage)
    gc.garbage.clear()
    assert not unraisable, [f"{u.err_msg}: {u.exc_type.__name__}: {u.exc_value}" for u in unraisable]
    assert not cycled, f"the watchdog's frames were left in a cycle: {cycled}"
    assert not views, f"{views} memoryviews or BytesIOs were left in a cycle"


def _sending_a_pickled_call(writer: Any, started: threading.Event) -> None:
    """a pool's feeder thread's send: a pickled call written to its worker's pipe, waiting for the worker to read."""
    started.set()
    writer.send(b"x" * _CALL_BYTES)


async def test_a_stalls_thread_stacks_leave_a_sending_threads_frames_to_no_cycle() -> None:
    logged = Log()
    reader, writer = multiprocessing.Pipe(duplex=False)
    started = threading.Event()
    sender = threading.Thread(target=_sending_a_pickled_call, args=(writer, started), name="feeder-like")
    watched = Watched(stall_seconds=0.1, beat_seconds=0.02, repeat_seconds=60.0, logger=logged)
    try:
        with _nothing_left_for_the_collector():
            sender.start()
            assert started.wait(10)
            watched.watchdog.start()
            try:
                await watched.ran_again()
                watched.hold(0.4)
                await watched.ran_again()
            finally:
                watched.watchdog.stop()
            # the worker reads the call: the send returns, its frames done with, as the feeder's are between calls
            assert len(reader.recv_bytes()) > _CALL_BYTES
            sender.join()
            stalls = logged.stalls()
            assert len(stalls) == 1, logged.warnings
            # the stall's line was taken while the send waited: its frames were read, not missed
            assert "'feeder-like'" in stalls[0]["thread_stacks"] and "_send" in stalls[0]["thread_stacks"]
            del stalls
    finally:
        reader.close()
        writer.close()
