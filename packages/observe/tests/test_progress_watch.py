"""``progress_watch``: work that stops making progress is said, with what it waits on, and said again once it moves.

Real time with bounds of tens of milliseconds: the watch is one loop timer, so nothing here waits more than a few
bounds.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

import pytest

from threetears.observe.progress_watch import ProgressWatch

_LOGGER = "threetears.observe.progress_watch"


async def _never_answers(gate: asyncio.Event) -> None:
    await gate.wait()


async def _held_under_wait(gate: asyncio.Event) -> None:
    inner = asyncio.create_task(_never_answers(gate), name="reader-cut:items/TX")
    await asyncio.wait({inner})


async def _held_under_gather(gate: asyncio.Event) -> None:
    await asyncio.gather(_held_under_wait(gate))


def _lines(caplog: pytest.LogCaptureFixture, level: int) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _LOGGER and r.levelno == level]


def _data(record: logging.LogRecord) -> Mapping[str, Any]:
    data = getattr(record, "extra_data", None)
    assert isinstance(data, Mapping)
    return data


async def test_work_with_no_progress_is_said_with_its_await_chain_and_said_again_once_it_moves(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    gate = asyncio.Event()
    work = asyncio.create_task(_held_under_gather(gate), name="browser-files")
    watch = ProgressWatch("a move", quiet_seconds=0.05, said=lambda: {"step": "fulls"})
    watch.start(work)
    await asyncio.sleep(0.13)
    warned = _lines(caplog, logging.WARNING)
    assert len(warned) == 2 and watch.stuck and watch.told == 2, "not said once each bound while stuck"
    first = _data(warned[0])
    assert first["step"] == "fulls" and first["seconds_quiet"] >= 0.05 and first["steps"] == 0
    chain = first["await_chain"]
    # the innermost wait, its own frame, and the tasks awaiting it up to the root
    assert "reader-cut:items/TX" in chain and "_never_answers" in chain and "browser-files" in chain, chain
    watch.progressed()
    assert not watch.stuck
    (moving,) = [r for r in _lines(caplog, logging.INFO) if "moving again" in r.getMessage()]
    assert _data(moving)["seconds_quiet"] >= 0.1 and _data(moving)["said_stuck"] == 2
    gate.set()
    await work
    watch.stop()


async def test_work_that_steps_forward_within_its_bound_is_never_said(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    watch = ProgressWatch("a move", quiet_seconds=0.05, said=dict)
    watch.start()
    for _ in range(8):
        await asyncio.sleep(0.02)
        watch.progressed()
    watch.stop()
    await asyncio.sleep(0.08)  # stopped: its timer is gone
    assert [r for r in caplog.records if r.name == _LOGGER] == [] and watch.told == 0


async def test_a_stuck_line_is_written_even_when_the_work_s_own_fields_fail(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)

    def broken() -> Mapping[str, Any]:
        raise RuntimeError("no fields")

    watch = ProgressWatch("a move", quiet_seconds=0.03, said=broken)
    watch.start()
    await asyncio.sleep(0.045)
    watch.stop()
    assert any("no progress" in r.getMessage() for r in _lines(caplog, logging.WARNING))
    assert any("ended while said stuck" in r.getMessage() for r in _lines(caplog, logging.INFO))


async def _first_chain(work: asyncio.Task[None], caplog: pytest.LogCaptureFixture) -> str:
    """the await chain of the first stuck line a watch of ``work`` writes."""
    watch = ProgressWatch("a move", quiet_seconds=0.02, said=dict)
    watch.start(work)
    await asyncio.sleep(0.03)
    watch.stop()
    (first, *_more) = _lines(caplog, logging.WARNING)
    return str(_data(first)["await_chain"])


async def test_the_chain_of_a_task_that_awaits_no_other_is_its_own_stack(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    gate = asyncio.Event()
    work = asyncio.create_task(_never_answers(gate), name="alone")
    chain = await _first_chain(work, caplog)
    assert "alone" in chain and "_never_answers" in chain, chain
    gate.set()
    await work


async def test_a_chain_names_a_bounded_number_of_waits(caplog: pytest.LogCaptureFixture) -> None:
    """a move holding many claims at once waits on each: the line names eight, and counts the rest."""
    caplog.set_level(logging.INFO, logger=_LOGGER)
    gate = asyncio.Event()

    async def many() -> None:
        await asyncio.gather(*(asyncio.create_task(_never_answers(gate), name=f"w{n}") for n in range(11)))

    work = asyncio.create_task(many(), name="root")
    chain = await _first_chain(work, caplog)
    assert chain.count("_never_answers") == 8 and "3 more waits not shown" in chain, chain
    gate.set()
    await work


def test_a_bound_that_is_not_above_zero_is_refused() -> None:
    with pytest.raises(ValueError, match="above zero"):
        ProgressWatch("a move", quiet_seconds=0, said=dict)
