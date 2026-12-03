"""the virtual-time event loop (:mod:`threetears.core.testing.virtual_time`): an idle wait moves the loop's clock to
its timer at once and costs no wall-clock time, work that is ready runs with the clock standing still, and a loop with
nothing scheduled says it is deadlocked rather than hanging the run."""

from __future__ import annotations

import asyncio

import pytest

from threetears.core.testing import VirtualTimeLoop, in_virtual_time


@in_virtual_time
async def test_an_idle_wait_moves_the_clock_to_its_timer() -> None:
    """an hour's sleep advances the loop's clock by the hour; timers fire in their order."""
    loop = asyncio.get_running_loop()
    assert isinstance(loop, VirtualTimeLoop)
    began = loop.time()
    fired: list[str] = []

    async def after(seconds: float, name: str) -> None:
        await asyncio.sleep(seconds)
        fired.append(name)

    await asyncio.gather(after(3600, "hour"), after(60, "minute"))
    assert fired == ["minute", "hour"]
    assert loop.time() - began == pytest.approx(3600)


@in_virtual_time
async def test_ready_work_runs_with_the_clock_standing_still() -> None:
    """yielding to ready work never moves the clock: only an idle wait does."""
    loop = asyncio.get_running_loop()
    began = loop.time()
    for _ in range(100):
        await asyncio.sleep(0)
    assert loop.time() == began


@in_virtual_time
async def test_a_timeout_expires_on_the_virtual_clock() -> None:
    """``asyncio.timeout`` runs on the loop's clock, so a wait past it is cut there."""
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(30):
            await asyncio.sleep(31)


def test_a_loop_with_nothing_scheduled_reports_a_deadlock() -> None:
    """waiting on a future nothing will ever resolve fails loudly, after the short real idle bound."""

    async def stuck() -> None:
        await asyncio.get_running_loop().create_future()

    with pytest.raises(RuntimeError, match="deadlocked"):
        asyncio.run(stuck(), loop_factory=VirtualTimeLoop)
