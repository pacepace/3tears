"""A claimed result is let go from the event loop by awaiting :meth:`MappedSegment.aclose`: its files go, the loop
runs meanwhile, and a close that fails is raised to the caller, never swallowed.

Why: a consumer's rule forbids handing a close to a thread itself in product code (reports' pod lets go of lent
results inside its keyed pass); the let-go is 3tears' to run off the loop, handing the loop its turns while the
tables are freed (``_free_in_turns``: the loop it serves is passed).
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
import pytest

from threetears.core import shared_arrow
from threetears.core.shared_arrow import MappedSegment, SharedArrowStore

TABLE = "rows"


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20)


def _claimed(store: SharedArrowStore) -> MappedSegment:
    slot = store.reserve(1 << 20)
    slot.write({TABLE: pa.table({"a": pa.array(range(1000), pa.int64())})})
    segment = store.claim(slot)
    assert segment is not None
    return segment


async def test_awaiting_it_lets_the_result_go_and_twice_is_harmless(store: SharedArrowStore) -> None:
    """Flips if the result's files are still the store's once it is awaited, or a second await raises."""
    segment = _claimed(store)
    assert store.segments() != ()
    await segment.aclose()
    assert store.segments() == ()
    assert store.held_bytes() == 0
    await segment.aclose()
    with pytest.raises(ValueError, match="closed"):
        segment.lend((TABLE,))


async def test_the_close_runs_off_the_loop_which_runs_meanwhile_and_is_handed_its_turns(
    store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the close runs on the event loop's own thread (the loop held for the whole let-go), or is not given
    the loop it serves (its frees would only sleep their turns, ``_free_in_turns``). The close waits for a callback the
    loop runs: run on the loop, the callback could never run while it waits."""
    segment = _claimed(store)
    loop = asyncio.get_running_loop()
    ran = threading.Event()
    seen: dict[str, Any] = {}
    close = shared_arrow.MappedTables.close

    def waiting(self: shared_arrow.MappedTables, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        seen["thread"], seen["loop"] = threading.get_ident(), loop
        loop_ran = threading.get_ident() != loop_thread and ran.wait(timeout=30)
        seen["loop ran"] = loop_ran
        close(self, loop=loop)

    loop_thread = threading.get_ident()
    monkeypatch.setattr(shared_arrow.MappedTables, "close", waiting)
    loop.call_soon(ran.set)
    await segment.aclose()
    assert seen["thread"] != loop_thread, "the close ran on the event loop's thread"
    assert seen["loop"] is loop, "the close was not handed the loop it serves"
    assert seen["loop ran"], "the loop did not run while the close ran"
    assert store.segments() == ()


async def test_a_close_that_fails_is_raised_to_the_caller(
    store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a failed close is swallowed (logged only): the caller awaiting the let-go hears it."""
    segment = _claimed(store)

    def failing(self: shared_arrow.MappedTables, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        raise OSError("the files could not be unmapped")

    monkeypatch.setattr(shared_arrow.MappedTables, "close", failing)
    with pytest.raises(OSError, match="could not be unmapped"):
        await segment.aclose()
