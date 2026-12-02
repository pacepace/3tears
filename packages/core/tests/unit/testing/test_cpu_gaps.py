"""cpu_gaps_while: the gaps between a loop's ticks, with the process's CPU over each, so a hold is counted by what the
process spent while the loop could not run, never by how long the host kept it waiting."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from threetears.core.testing.loop_lateness import cpu_gaps_while, longest_hold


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


# bounds the process's CPU on the host (cpu_gaps_while): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_turn_that_spends_cpu_on_the_loop_is_one_gap_of_at_least_its_cpu() -> None:
    """Flips if the loop's own CPU in a turn is not counted in the gap it opens (lost, or split across gaps): one
    callback spinning 20 ms is a gap of at least its CPU."""
    spun: list[float] = []

    async def work() -> None:
        asyncio.get_running_loop().call_soon(lambda: spun.append(_spin(0.02)))
        await asyncio.sleep(0.01)

    wall, held = longest_hold(await cpu_gaps_while(work))
    assert held >= spun[0] * 0.9, (held, spun)
    assert wall >= held * 0.9, (wall, held)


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

    gaps = await cpu_gaps_while(work)
    longest_wall = max(wall for wall, _ in gaps)
    _, held = longest_hold(gaps)
    assert longest_wall >= 0.03, gaps
    assert held < 0.005, (held, longest_wall)


def test_the_longest_hold_is_the_gap_of_the_most_cpu_not_the_longest_wall() -> None:
    """Flips if the hold is picked by wall time (a gap the host stretched) or a window with no gap holds anything."""
    assert longest_hold([(0.040, 0.001), (0.006, 0.006), (0.002, 0.002)]) == (0.006, 0.006)
    assert longest_hold([]) == (0.0, 0.0)
