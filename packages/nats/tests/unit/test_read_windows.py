"""The read windows gate (:mod:`threetears.nats.read_windows`): sized under the server's limit, every wait bounded.

Cobalt dev 2026-12-16 11:35:39Z: change log reads on one connection together passed the server's 64 MiB
``max_pending`` and the server cut it. The gate holds every read to a narrow window and one at a time to the wide one;
these tests pin its sizing and that a wait for a window ends loudly, never silently.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest

from threetears.nats import ReadWindowWaitError
from threetears.nats.read_windows import SERVER_MAX_PENDING_BYTES, ReadWindows

_MIB = 1024 * 1024

#: a flow controlled consumer's widest window (nats-server v2.14.2 consumer.go JsFlowControlMaxPending)
_WIDEST_WINDOW = 32 * _MIB


def test_cobalts_limit_gives_nine_narrow_windows_and_one_wide_under_three_quarters_of_it() -> None:
    """64 MiB: 9 narrow windows of 2 MiB and the wide one's 30 MiB more, 48 MiB, 16 MiB kept for the connection's
    other traffic. Flips if the reads together may leave more than three quarters of the limit unread."""
    windows = ReadWindows()

    assert windows.narrow_slots == 9
    assert windows.most_unread_bytes == 48 * _MIB
    assert windows.most_unread_bytes <= SERVER_MAX_PENDING_BYTES * 3 // 4


def test_a_limit_with_no_room_for_one_read_is_refused() -> None:
    """Flips if a limit under which no read can be bounded is taken (a read's wide window is 32 MiB)."""
    with pytest.raises(ValueError, match="no room for one change log read"):
        ReadWindows(_WIDEST_WINDOW)


async def test_the_wide_window_is_held_by_one_read_at_a_time_and_handed_back_at_its_end() -> None:
    """Flips if two reads hold the wide window together, or the first's end does not hand it to the second."""
    windows = ReadWindows()
    order: list[str] = []
    first_wide = asyncio.Event()

    async def first() -> None:
        async with windows.read("first") as window:
            assert await window.widen() is True
            assert await window.widen() is False, "held already"
            first_wide.set()
            await asyncio.sleep(0.05)
            order.append("first ends")

    async def second() -> None:
        await first_wide.wait()
        async with windows.read("second") as window:
            await window.widen()
            order.append("second wide")

    async with asyncio.timeout(5):
        await asyncio.gather(first(), second())
    assert order == ["first ends", "second wide"]


async def test_a_wait_for_a_window_is_said_then_raises(caplog: pytest.LogCaptureFixture) -> None:
    """A read waiting on the wide window a stuck read holds. Flips if the wait is silent past its saying time, waits
    past its bound, or raises anything but ``ReadWindowWaitError`` naming who holds it; and the waiting read must
    still hand its narrow window back."""
    windows = ReadWindows(say_after_seconds=0.05, give_up_after_seconds=0.2)
    holding = asyncio.Event()
    release = asyncio.Event()

    async def stuck() -> None:
        async with windows.read("stuck read") as window:
            await window.widen()
            holding.set()
            await release.wait()

    holder = asyncio.create_task(stuck())
    await holding.wait()
    try:
        with caplog.at_level(logging.WARNING), pytest.raises(ReadWindowWaitError, match="held by stuck read"):
            async with asyncio.timeout(5), windows.read("waiting read") as window:
                await window.widen()
        assert any("has waited" in record.getMessage() for record in caplog.records)
    finally:
        release.set()
        await holder
    # every window is free again: every narrow slot open at once, and the wide one
    async with asyncio.timeout(1), contextlib.AsyncExitStack() as stack:
        held = [await stack.enter_async_context(windows.read(f"after {n}")) for n in range(windows.narrow_slots)]
        await held[0].widen()
