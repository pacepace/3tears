"""the tasks that live as long as the connector: one that fails is shown, started again, and works again."""

from __future__ import annotations

import asyncio

from threetears.connector.lasting import Lasting


async def test_one_that_fails_is_shown_and_started_again_until_it_works() -> None:
    clock, runs, works = 0.0, 0, asyncio.Event()

    async def run() -> None:
        nonlocal runs
        runs += 1
        if runs < 3:
            raise KeyError("a word nobody should read in a status")
        works.set()
        await asyncio.Event().wait()

    tasks = Lasting(clock=lambda: clock, first_wait=0.001)
    assert tasks.trouble == ""
    tasks.start("looking", run)
    async with asyncio.timeout(5):
        await works.wait()
    assert tasks.trouble.startswith("looking (KeyError) failed in the last minute and was started again")
    clock = 61.0  # it has worked for a minute
    assert tasks.trouble == ""
    await tasks.end()  # and its old failure is not raised here
    assert runs == 3


async def test_one_that_returns_is_not_run_again_and_others_can_be_ended_alone() -> None:
    ran: list[str] = []
    tasks = Lasting(first_wait=0.001)

    async def once() -> None:
        ran.append("once")

    async def long() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            ran.append("ended")

    tasks.start("once", once)
    tasks.start("long", long)
    await asyncio.sleep(0.05)
    assert ran == ["once"]
    await tasks.end("long")
    assert ran == ["once", "ended"]
    await tasks.end()
