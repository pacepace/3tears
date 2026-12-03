"""The CPU-clock timing rule a performance test leans on: ``best_cpu_seconds``, ``thread_cpu_seconds``, ``CpuStopwatch``.

A fake clock stands in for the CPU clock, so what is proven is the rule itself (warm-up discarded, fastest run kept,
a slow run cannot fail it, a slow code path still does), not this machine's speed. Moved from survey's
``tests/support/cpu_budget.py`` (d93c8691) with its tests.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from threetears.core.testing.calibrate import (
    CpuStopwatch,
    best_cpu_seconds,
    best_tree_cpu_interleaved,
    thread_cpu_seconds,
    tree_cpu_seconds,
)


class _ScriptedOperation:
    """an operation whose every await advances a fake clock by the next scripted cost."""

    def __init__(self, costs: list[float]) -> None:
        self._costs = list(costs)
        self.now = 0.0
        self.awaits = 0

    def clock(self) -> float:
        return self.now

    async def __call__(self) -> None:
        self.now += self._costs[self.awaits]
        self.awaits += 1


class TestBestCpuSeconds:
    """the fastest timed run is the cost; the warm-up and one-off stalls are not."""

    async def test_the_warm_up_is_run_and_not_counted(self) -> None:
        operation = _ScriptedOperation([5.0, 0.002, 0.002, 0.002])

        best = await best_cpu_seconds(operation, runs=3, clock=operation.clock)

        assert operation.awaits == 4
        assert best == pytest.approx(0.002)

    async def test_one_stalled_run_does_not_make_the_cost(self) -> None:
        # a full collection or another thread's CPU landing in one run: 0.149s against 0.0004s
        operation = _ScriptedOperation([0.0013, 0.149, 0.0004, 0.0005])

        best = await best_cpu_seconds(operation, runs=3, clock=operation.clock)

        assert best == pytest.approx(0.0004)

    async def test_a_slow_operation_is_slow_in_every_run_and_still_reads_slow(self) -> None:
        operation = _ScriptedOperation([0.3, 0.2, 0.25, 0.21])

        best = await best_cpu_seconds(operation, runs=3, clock=operation.clock)

        assert best == pytest.approx(0.2)

    async def test_no_runs_is_refused(self) -> None:
        operation = _ScriptedOperation([0.1])

        with pytest.raises(ValueError, match="at least 1"):
            await best_cpu_seconds(operation, runs=0, clock=operation.clock)

        assert operation.awaits == 0


class TestThreadCpuSeconds:
    """the calling thread's clock does not count another thread's CPU."""

    def test_another_threads_work_is_not_counted(self) -> None:
        def burn() -> None:
            total = 0
            for i in range(3_000_000):
                total += i

        process_began = time.process_time()
        began = thread_cpu_seconds()
        worker = threading.Thread(target=burn)
        worker.start()
        worker.join()
        spent = thread_cpu_seconds() - began
        process_spent = time.process_time() - process_began

        # the worker spends on the order of 100ms, which the process clock sees; this thread only started and joined it
        assert process_spent > 0.03, f"the worker spent only {process_spent * 1000:.1f}ms, too little to tell"
        assert spent < 0.02, f"the calling thread was charged {spent * 1000:.1f}ms for another thread's work"


class TestCpuStopwatch:
    """the CPU spent inside the block, in seconds and milliseconds."""

    def test_the_block_s_cpu_is_read_in_seconds_and_milliseconds(self) -> None:
        with CpuStopwatch() as spent:
            total = 0
            for i in range(1_000_000):
                total += i

        assert spent.seconds > 0
        assert spent.ms == pytest.approx(spent.seconds * 1000)


class TestTreeCpuSeconds:
    """the CPU of this process and every process descended from it, the reaped ones included."""

    def test_only_this_process_and_its_descendants_are_counted_from_a_process_listing(self) -> None:
        """Flips if, read from a process listing (macOS's ``ps``: no ``/proc``), a process outside this one's tree (a
        database, a neighbour) is counted, a grandchild (a worker a fork server started) is not, or ``ps``'s ``time``
        column (``m:ss.cc``, ``hh:mm:ss``, ``dd-hh:mm:ss``) is misread."""
        me = os.getpid()
        listing = "\n".join(
            [
                "    1     0 1-00:00:00",  # init, outside the tree
                f"{me:>5} {1:>5}   0:02.00",
                f"90001 {me:>5}   0:00.50",  # the fork server, its reaped workers' CPU summed in
                "90002 90001 00:00:01",  # a live worker
                "90003     1   0:40.00",  # another process on the host
                "",
            ]
        )
        assert tree_cpu_seconds(lambda: listing) == pytest.approx(3.5)

    def test_a_child_s_cpu_is_counted_while_it_lives_and_after_it_is_reaped(self) -> None:
        """Flips if a live child's CPU is not counted, or is lost once it exits and is reaped (the tree's reading
        would then fall)."""
        burn = (
            "import sys, time\n"
            "start = time.process_time()\n"
            "while time.process_time() - start < 0.2: pass\n"
            "print('burnt', flush=True)\n"
            "sys.stdin.read()\n"
        )

        def own() -> float:
            spent = os.times()
            return spent.user + spent.system

        began, began_own = tree_cpu_seconds(), own()
        child = subprocess.Popen([sys.executable, "-c", burn], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert child.stdin is not None and child.stdout is not None
        try:
            assert child.stdout.readline() == b"burnt\n"
            # this process's own CPU taken off: only the child's is asked about
            assert tree_cpu_seconds() - began - (own() - began_own) >= 0.15
        finally:
            child.stdin.close()
            child.wait(timeout=30)
            child.stdout.close()
        assert tree_cpu_seconds() - began - (own() - began_own) >= 0.15


class TestBestTreeCpuInterleaved:
    async def test_the_sides_run_turn_about_and_each_is_its_least_run(self) -> None:
        """Flips if one side's runs all go before the other's (a host's load would then land on one side), the sides
        are answered swapped, or a run the host stretched is taken over the side's least."""
        costs = {"bare": [0.30, 0.20, 0.25], "path": [0.31, 0.40, 0.29]}
        now = [0.0]
        order: list[str] = []

        def side(name: str) -> Any:
            async def run() -> None:
                order.append(name)
                now[0] += costs[name][order.count(name) - 1]

            return run

        bare, path = await best_tree_cpu_interleaved(side("bare"), side("path"), runs=3, clock=lambda: now[0])
        assert order == ["bare", "path"] * 3
        assert bare == pytest.approx(0.20)
        assert path == pytest.approx(0.29)

    async def test_no_runs_is_refused(self) -> None:
        async def nothing() -> None:
            return None

        with pytest.raises(ValueError, match="runs must be at least 1"):
            await best_tree_cpu_interleaved(nothing, nothing, runs=0)
