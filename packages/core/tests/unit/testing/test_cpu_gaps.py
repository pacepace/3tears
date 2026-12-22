"""cpu_gaps_while: the gaps between a loop's ticks, with the process's CPU over each, so a hold is counted by what the
process spent while the loop could not run, never by how long the host kept it waiting."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable

import pytest

from threetears.core.testing.loop_lateness import Gap, cpu_gaps_while, longest_hold


def _spin(seconds: float) -> float:
    """hold the thread on CPU for about ``seconds``, running Python; the CPU seconds it took."""
    began = time.thread_time()
    while time.thread_time() - began < seconds:
        sum(range(1000))
    return time.thread_time() - began


def _sorted_holding_the_lock(values: list[int]) -> float:
    """sort ``values`` in place in one C call, which keeps the interpreter lock throughout; the CPU seconds it took. In
    place, so nothing is allocated or freed after the call, where the loop may take the lock between two steps."""
    began = time.thread_time()
    values.sort()
    return time.thread_time() - began


async def _gaps_beside(work: Callable[[], Awaitable[None]]) -> tuple[list[Gap], float]:
    """the gaps of :func:`cpu_gaps_while` over ``work``, and the CPU every thread of the process but the loop's spent
    while ``work`` ran: the most of any gap's CPU that is not the loop thread's.

    Why: a gap carries every thread's CPU, as it must (a worker holding the interpreter lock holds the loop), so a
    thread of the runner's process that is no part of the test (a plugin's, a pool's left by a test before) is in it
    too. These tests' bounds are on what the loop and the test's own threads spent: on brooks-nas (2026-12-16) two of
    them failed in one batch with 5 ms and 23 ms of such CPU in their gaps (a 20 ms spin's gap 25 ms of CPU over 20 ms
    of wall; a 30 ms wait with no CPU 23 ms of it). Taken out, a bound still flips on the fault it is for: the wall
    counted as CPU, or CPU lost or counted twice, is the loop thread's own and is never taken out."""
    others: list[float] = []

    async def timed() -> None:
        cpu, own = time.process_time(), time.thread_time()
        try:
            await work()
        finally:
            others.append(max(0.0, (time.process_time() - cpu) - (time.thread_time() - own)))

    gaps = await cpu_gaps_while(timed)
    return gaps, others[0]


# bounds the process's CPU on the host (cpu_gaps_while): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_turn_that_spends_cpu_on_the_loop_is_one_gap_of_at_least_its_cpu() -> None:
    """Flips if the loop's own CPU in a turn is not counted in the gap it opens (lost, or split across gaps): one
    callback spinning 20 ms is a gap of at least its CPU."""
    spun: list[float] = []

    async def work() -> None:
        asyncio.get_running_loop().call_soon(lambda: spun.append(_spin(0.02)))
        await asyncio.sleep(0.01)

    gaps, others = await _gaps_beside(work)
    wall, held = longest_hold(gaps)
    assert held >= spun[0] * 0.9, (held, spun)
    # the gap's CPU over its wall is the loop's alone: a thread outside the test spends beside it (_gaps_beside)
    assert wall >= (held - others) * 0.9, (wall, held, others)


# bounds the process's CPU on the host (cpu_gaps_while): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_thread_holding_the_interpreter_lock_is_counted_as_the_loop_held() -> None:
    """Flips if only the loop thread's CPU is counted: a worker in one C call that keeps the interpreter lock (a sort
    of 300,000 values in no order) keeps the loop from running for as long, and the gap carries the worker's CPU."""
    # in no order, made on a thread: a step a value on the loop held it past the loop-stall guard's 0.25 s on the pool
    values = await asyncio.to_thread(lambda: [index * 7_919 % 300_007 for index in range(300_000)])
    taken: list[float] = []

    async def work() -> None:
        taken.append(await asyncio.to_thread(_sorted_holding_the_lock, values))

    _, held = longest_hold(await cpu_gaps_while(work))
    assert held >= taken[0] * 0.9, (held, taken)


# bounds the process's CPU on the host (cpu_gaps_while): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_loop_kept_waiting_without_cpu_counts_none_of_the_wait() -> None:
    """Flips if the wall clock leaks into the hold: the loop thread blocked 30 ms without a CPU (as an OS that stops
    the process on a loaded host keeps it), and a worker asleep beside it, is a gap 30 ms long that the process
    spent almost nothing over."""

    def blocked() -> None:
        time.sleep(0.03)

    async def work() -> None:
        sleeper = threading.Thread(target=time.sleep, args=(0.03,))
        sleeper.start()
        asyncio.get_running_loop().call_soon(blocked)
        await asyncio.sleep(0.01)
        await asyncio.to_thread(sleeper.join)

    gaps, others = await _gaps_beside(work)
    longest_wall = max(wall for wall, _ in gaps)
    _, held = longest_hold(gaps)
    assert longest_wall >= 0.03, gaps
    # the loop thread's wait counts none of it; what a thread outside the test spent meanwhile is not the wait's
    assert held - others < 0.005, (held, others, longest_wall)


def test_the_longest_hold_is_the_gap_of_the_most_cpu_not_the_longest_wall() -> None:
    """Flips if the hold is picked by wall time (a gap the host stretched) or a window with no gap holds anything."""
    assert longest_hold([(0.040, 0.001), (0.006, 0.006), (0.002, 0.002)]) == (0.006, 0.006)
    assert longest_hold([]) == (0.0, 0.0)
