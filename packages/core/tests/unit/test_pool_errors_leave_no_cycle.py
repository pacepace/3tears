"""A failed pool job leaves nothing for the garbage collector: its error never sits in a reference cycle with the
frame that raised it.

A frame that holds a future (``concurrent.futures`` or ``asyncio``) while that future's error raises through it makes
error -> traceback -> frame -> future -> error: a cycle only a full collection frees, holding every local of every
frame in the traceback until then (the job's tables, a hand-off, a pickled call). Reports' worker pool held one so
(2026-12, reports b72c2161a: "Exception ignored while finalizing file <_io.BytesIO>: BufferError: Existing exports of
data" on dev pods). These are 3tears' own pools: :class:`~threetears.core.process_workers.ProcessWorkers` and
:class:`~threetears.core.shared_arrow.SharedArrowPool`, a job's own error and a worker's death, and a store call the
pool's store runs on a thread (``_off_loop_awaited``); and the SQLite backend's thread call (``_to_the_end``), the
same shape outside a pool.
"""

from __future__ import annotations

import asyncio
import gc
import os
import sys
import types
from collections.abc import AsyncIterator, Awaitable, Iterator
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import sqlite3

from threetears.core import process_workers, shared_arrow
from threetears.core.backends import sqlite_file
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import JobContext, SharedArrowFullError, SharedArrowPool, SharedArrowStore

#: the modules whose frames a failed job must never leave in a cycle
_POOL_FILES = {process_workers.__file__, shared_arrow.__file__, sqlite_file.__file__}


def fails_plain() -> None:
    """a process workers job that raises."""
    raise ValueError("the job's own failure")


def fails_shared(context: JobContext) -> None:
    """a shared Arrow job that raises."""
    raise ValueError("the job's own failure")


def pid_shared(context: JobContext) -> int:
    """a shared Arrow job that answers its worker's process id."""
    return os.getpid()


def dies_plain() -> None:
    """a process workers job whose worker dies, as one killed mid-job would."""
    os._exit(1)


def dies_shared(context: JobContext) -> None:
    """a shared Arrow job whose worker dies, as one killed mid-job would."""
    os._exit(1)


@contextmanager
def _nothing_left_for_the_collector() -> Iterator[None]:
    """fail on anything the collector finalizes (``sys.unraisablehook``) or finds in a cycle with a pool's frame, from
    what the block left."""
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
            if isinstance(o, types.FrameType) and o.f_code.co_filename in _POOL_FILES
        }
    )
    gc.garbage.clear()
    assert not unraisable, [f"{u.err_msg}: {u.exc_type.__name__}: {u.exc_value}" for u in unraisable]
    assert not cycled, f"a failed job's error was left in a cycle with these frames: {cycled}"


@pytest.fixture
async def plain() -> AsyncIterator[ProcessWorkers]:
    """one process worker, warm, shut down after the test."""
    made = ProcessWorkers(workers=1, name="cycle")
    try:
        await made.run(os.getpid)
        yield made
    finally:
        await made.close()


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    """a small shared Arrow store."""
    return SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20)


@pytest.fixture
async def shared(store: SharedArrowStore) -> AsyncIterator[SharedArrowPool]:
    """one shared Arrow worker over the store, warm, shut down after the test."""
    made = SharedArrowPool(store, workers=1, private_bytes=1 << 40, name="cycle")
    try:
        await made.run(pid_shared, read=False)
        yield made
    finally:
        await made.close()


async def _raises(called: Awaitable[Any], expected: type[BaseException], match: str = "") -> None:
    """await ``called``, which must raise ``expected`` (its text holding ``match``); the error then let go, as a
    caller that handled it would, and the loop given time for every callback the failure scheduled.

    Not ``pytest.raises``: what it keeps of the error, and the frames it may clear, would hide the cycle looked for.
    """
    try:
        await called
    except expected as error:
        assert match in str(error)
    else:
        pytest.fail(f"no {expected.__name__} raised")
    for _ in range(5):
        await asyncio.sleep(0.01)


class TestProcessWorkers:
    async def test_a_jobs_own_failure_leaves_no_cycle(self, plain: ProcessWorkers) -> None:
        with _nothing_left_for_the_collector():
            await _raises(plain.run(fails_plain), ValueError, "the job's own failure")

    async def test_a_dead_worker_leaves_no_cycle(self, plain: ProcessWorkers) -> None:
        with _nothing_left_for_the_collector():
            await _raises(plain.run(dies_plain), BrokenProcessPool)


class TestSharedArrowPool:
    async def test_a_jobs_own_failure_leaves_no_cycle(self, shared: SharedArrowPool) -> None:
        with _nothing_left_for_the_collector():
            await _raises(shared.run(fails_shared, read=False), ValueError, "the job's own failure")

    async def test_a_dead_worker_leaves_no_cycle(self, shared: SharedArrowPool) -> None:
        with _nothing_left_for_the_collector():
            await _raises(shared.run(dies_shared, read=False), BrokenProcessPool)

    async def test_a_result_the_store_has_no_room_for_leaves_no_cycle(self, shared: SharedArrowPool) -> None:
        with _nothing_left_for_the_collector():
            await _raises(shared.run(fails_shared, read=False, result_bytes=1 << 40), SharedArrowFullError)

    async def test_a_failed_store_call_leaves_no_cycle(self, store: SharedArrowStore) -> None:
        with _nothing_left_for_the_collector():
            await _raises(store.areserve(1 << 40), SharedArrowFullError)


def _refused(conn: sqlite3.Connection) -> None:
    """a statement the connection refuses."""
    conn.execute("select * from no_such_table")


async def test_a_failed_sqlite_thread_call_leaves_no_cycle() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        with _nothing_left_for_the_collector():
            # the backend's thread call that every statement runs through, called on its own
            calling = sqlite_file._to_the_end(_refused, conn)  # noqa: SLF001
            await _raises(calling, sqlite3.OperationalError, "no such table")
    finally:
        conn.close()
