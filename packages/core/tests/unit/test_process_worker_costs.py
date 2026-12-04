"""What a worker job cost, measured in the worker around the job and sent back with its answer
(:class:`~threetears.core.process_workers.JobCost`, :meth:`ProcessWorkers.run_costed`).

Why: a consumer must show that a job is cheap (reports' browser file updates: CPU seconds and peak memory per job).
Timed from the serving process, a job measures the machine -- the queue, the pipe, a busy host -- never the job.
"""

from __future__ import annotations

import mmap
import os
import sys
import time
from collections.abc import AsyncIterator

import pytest
from prometheus_client import REGISTRY

from packages.core.tests.unit.shared_arrow.jobs import allocates_in_arrow, allocates_through_each
from threetears.core.process_workers import JobCost, MemoryMeasure, ProcessWorkers, job_cost, job_costs

#: the bytes the memory tests allocate
_MIB = 1 << 20
_BIG = 64 * _MIB

#: what a big job touches past :data:`_BIG`: the worker's other memory moves a little while a job runs (an arena
#: let go: 1 MiB measured on Linux), so the job touches more than it is held to have added
_SLACK = 4 * _MIB

#: how this platform measures a job's peak: a resettable high-water mark on Linux and macOS, none elsewhere
_EXPECTED = (
    MemoryMeasure.RESIDENT_HIGH_WATER
    if sys.platform.startswith("linux")
    else MemoryMeasure.FOOTPRINT_HIGH_WATER
    if sys.platform == "darwin"
    else MemoryMeasure.NOT_MEASURED
)

#: the loop :func:`_burns` turns, about 30 ms of one CPU on a laptop: the calibration's unit
_TURNS = 2_000_000


def _burns(turns: int) -> int:
    """spend CPU: ``turns`` additions.

    :param turns: how many
    :ptype turns: int
    :return: the worker's process id
    :rtype: int
    """
    total = 0
    for turn in range(turns):
        total += turn
    return os.getpid()


def _sleeps(seconds: float) -> int:
    """spend wall time and no CPU.

    :param seconds: how long
    :ptype seconds: float
    :return: the worker's process id
    :rtype: int
    """
    time.sleep(seconds)
    return os.getpid()


def _touches(nbytes: int) -> int:
    """map ``nbytes`` of anonymous memory, touch every page, and let it go: a peak the job holds only while it runs.

    :param nbytes: how much
    :ptype nbytes: int
    :return: the worker's process id
    :rtype: int
    """
    if nbytes:
        held = mmap.mmap(-1, nbytes)
        for index in range(0, nbytes, mmap.PAGESIZE):
            held[index] = 1
        held.close()
    return os.getpid()


def _burns_then_raises(turns: int) -> None:
    """spend CPU, then fail.

    :param turns: how many additions first
    :ptype turns: int
    :return: never
    :rtype: None
    :raises ValueError: always
    """
    _burns(turns)
    raise ValueError("burnt out")


def _burns_or_raises(turns: int, fails: bool) -> int:
    """spend CPU, then fail when told to.

    :param turns: how many additions first
    :ptype turns: int
    :param fails: whether it then fails
    :ptype fails: bool
    :return: the worker's process id
    :rtype: int
    :raises ValueError: when told to
    """
    if fails:
        _burns_then_raises(turns)
    return _burns(turns)


#: the rows ``allocates_through_each`` makes
_ROWS = 100_000


@pytest.fixture
async def one() -> AsyncIterator[ProcessWorkers]:
    """one worker, so every job of a test runs in the same reused process.

    :return: the pool, shut down after the test
    :rtype: AsyncIterator[ProcessWorkers]
    """
    made = ProcessWorkers(workers=1, name="costs")
    try:
        yield made
    finally:
        await made.close()


class TestCpu:
    async def test_a_job_s_cpu_seconds_scale_with_the_work_it_does(self, one: ProcessWorkers) -> None:
        """Flips if a job's CPU seconds are not the worker's own around the job: four times the work, measured on the
        same worker against a calibration run of one, reports about four times the CPU (2.5 to 6, for the machine)."""
        await one.run_costed(_burns, _TURNS)  # warm: the worker's first job imports this module
        calibration = (await one.run_costed(_burns, _TURNS))[1].cpu_seconds
        pid, four = await one.run_costed(_burns, 4 * _TURNS)

        assert pid != os.getpid()
        assert calibration > 0
        assert 2.5 * calibration <= four.cpu_seconds <= 6 * calibration, (calibration, four)
        assert four.wall_seconds > 0

    async def test_a_job_that_waits_reports_its_wall_seconds_and_little_cpu(self, one: ProcessWorkers) -> None:
        """Flips if CPU is the wall's (a sleeping job would look busy) or the wall is not the job's own inside its
        worker."""
        await one.run_costed(_burns, 1)
        _, slept = await one.run_costed(_sleeps, 0.2)

        assert slept.wall_seconds >= 0.2
        assert slept.cpu_seconds < slept.wall_seconds / 4, slept

    async def test_each_run_of_a_batch_reports_its_own_cost(self, one: ProcessWorkers) -> None:
        costed = await one.run_each_costed(_burns, [(1,), (4 * _TURNS,)])

        assert [type(cost) for _, cost in costed] == [JobCost, JobCost]
        assert costed[1][1].cpu_seconds > costed[0][1].cpu_seconds

    async def test_an_inline_job_reports_its_thread_s_cpu_and_no_memory(self, one: ProcessWorkers) -> None:
        """Flips if an inline job (on the serving process's thread) reports a memory figure: the serving process's
        high-water is every thread's, never the job's."""
        pid, cost = await one.run_costed(_burns, _TURNS, inline=True)

        assert pid == os.getpid()
        assert cost.cpu_seconds > 0
        assert cost.memory is MemoryMeasure.NOT_MEASURED
        assert (cost.start_bytes, cost.peak_bytes, cost.added_bytes) == (None, None, None)


def _assert_reported(cost: JobCost) -> None:
    """the platform's peak is reported where it can be measured, and only reported: present, whole bytes, never below
    0, and none where it cannot be measured. It is never held to a size here on macOS (``TestMemory``).

    :param cost: a worker job's cost
    :ptype cost: JobCost
    """
    assert cost.memory is _EXPECTED, cost
    if _EXPECTED is MemoryMeasure.NOT_MEASURED:
        assert (cost.start_bytes, cost.peak_bytes, cost.added_bytes) == (None, None, None), cost
        return
    assert isinstance(cost.start_bytes, int) and cost.start_bytes >= 0, cost
    assert isinstance(cost.peak_bytes, int) and cost.peak_bytes >= 0, cost
    assert cost.added_bytes is not None and cost.added_bytes >= 0, cost


class TestMemory:
    async def test_a_job_that_allocates_reports_that_many_bytes_more_than_one_that_allocates_nothing(self) -> None:
        """Flips if a job's memory is not its own, measured around it: a job that allocates 64 MiB reports at least
        that much more than one that allocates nothing, by the bytes it allocated (``allocated_bytes``, the same every
        run), and the platform's peak is reported beside it.

        The platform's peak is not held to a size here: it moved for reasons that are not the job. macOS's footprint
        moves by whole 16 KiB pages when the job's thread changes CPU cluster (``process_workers``' docstring); Linux's
        resident start fell during a job that touched 64 MiB and 68 MiB, so the job "added" 66,097,152 and 66,424,832
        bytes, less than the 67,108,864 it touched (2 of 12 runs on monad-1, 2026-12-03: 1.0 and 4.6 MiB the worker let
        go while the job ran). That a reset high-water mark sees a big job on Linux is proved by the reused worker's
        test below, with 32 MiB to spare."""
        traced = ProcessWorkers(workers=1, name="costs", trace_allocations=True)
        try:
            await traced.run_costed(allocates_in_arrow, None, 0)  # warm: the worker's first job imports the jobs
            _, nothing = await traced.run_costed(allocates_in_arrow, None, 0)
            _, big = await traced.run_costed(allocates_in_arrow, None, _BIG)
        finally:
            await traced.close()

        # the job's own few objects come on top of what it asks Arrow for, and are not quite the same for the two
        # sizes (the size's int, its answer: 1,464 bytes for 0 and 1,448 above 64 MiB measured): so at least 64 MiB
        # for the big job and under 1 MiB for nothing, not their difference to the byte
        assert nothing.allocated_bytes is not None and big.allocated_bytes is not None, (nothing, big)
        assert big.allocated_bytes >= _BIG, big
        assert nothing.allocated_bytes < _MIB, nothing
        _assert_reported(nothing)
        _assert_reported(big)

    async def test_a_reused_worker_s_small_job_does_not_inherit_a_big_job_s_peak(self, one: ProcessWorkers) -> None:
        """Flips if a worker's high-water mark is not reset as each job starts: ``ru_maxrss`` is the process's lifetime
        peak, so a reused worker's every job after a big one would report the big one's. Held to sizes on Linux only,
        where the change-cost bounds still read it; macOS's footprint is reported, never compared to a size (it moves
        by whole pages: ``process_workers``' docstring), and the bytes a job allocated prove the same reset on every
        platform (``TestAllocated``)."""
        first, big = await one.run_costed(_touches, _BIG + _SLACK)
        second, small = await one.run_costed(_touches, 0)

        assert first == second, "the same worker ran both"
        _assert_reported(big)
        _assert_reported(small)
        if _EXPECTED is not MemoryMeasure.RESIDENT_HIGH_WATER:
            return
        assert big.peak_bytes is not None and small.peak_bytes is not None and small.added_bytes is not None
        assert small.peak_bytes <= big.peak_bytes - _BIG // 2, (big, small)
        assert small.added_bytes < 8 * _MIB, small


class TestAllocated:
    async def test_a_pool_traces_no_allocation_unless_made_to(self, one: ProcessWorkers) -> None:
        """Flips if ``tracemalloc`` is on in a production pool's workers (it costs every Python allocation): a pool
        made without ``trace_allocations`` reports no allocated figure, never a 0."""
        _, cost = await one.run_costed(allocates_through_each, None, _ROWS)

        assert cost.allocated_bytes is None

    async def test_the_same_job_allocates_the_same_bytes_in_every_fresh_worker(self) -> None:
        """Flips if a job's allocated figure is not the job's own to the byte: the same job, warmed once, in five
        fresh workers reports one figure, at least the NumPy, Arrow and Python bytes it held at once (the process's
        footprint, on macOS, moved by whole pages from run to run: ``process_workers``' docstring)."""
        figures = []
        for _ in range(5):
            fresh = ProcessWorkers(workers=1, name="allocated", trace_allocations=True)
            try:
                await fresh.run_costed(allocates_through_each, None, _ROWS)
                _, cost = await fresh.run_costed(allocates_through_each, None, _ROWS)
            finally:
                await fresh.close()
            figures.append(cost.allocated_bytes)

        assert len(set(figures)) == 1, figures
        [allocated] = set(figures)
        # the two int64 columns, made in NumPy and sorted in Arrow (the sort's indices and its taken columns)
        assert allocated is not None and allocated >= 4 * 8 * _ROWS, figures

    async def test_a_reused_worker_s_job_allocates_its_own_bytes_not_the_last_job_s(self) -> None:
        """Flips if the figure is not reset as each job starts: a small job after a big one in the same worker reports
        its own few bytes."""
        traced = ProcessWorkers(workers=1, name="allocated", trace_allocations=True)
        try:
            await traced.run_costed(allocates_through_each, None, _ROWS)
            _, big = await traced.run_costed(allocates_through_each, None, _ROWS)
            _, small = await traced.run_costed(allocates_through_each, None, 10)
        finally:
            await traced.close()

        assert big.allocated_bytes is not None and small.allocated_bytes is not None
        assert small.allocated_bytes * 100 < big.allocated_bytes, (small, big)


class TestARaisingJob:
    async def test_a_job_that_raises_carries_its_cost_on_its_error(self, one: ProcessWorkers) -> None:
        """Flips if a failed job's cost is lost: its error, raised as itself, carries what the job spent."""
        with pytest.raises(ValueError, match="burnt out") as raised:
            await one.run(_burns_then_raises, _TURNS)

        cost = job_cost(raised.value)
        assert cost is not None
        assert cost.cpu_seconds > 0
        assert cost.memory is _EXPECTED
        assert "_burns_then_raises" in str(raised.value.__cause__), "the worker's traceback is the error's cause"

    async def test_an_inline_job_that_raises_carries_its_cost_on_its_error(self, one: ProcessWorkers) -> None:
        with pytest.raises(ValueError, match="burnt out") as raised:
            await one.run(_burns_then_raises, 1, inline=True)

        cost = job_cost(raised.value)
        assert cost is not None and cost.memory is MemoryMeasure.NOT_MEASURED

    async def test_a_batch_runs_every_run_and_raises_the_first_error_with_its_cost(self, one: ProcessWorkers) -> None:
        with pytest.raises(ValueError, match="burnt out") as raised:
            await one.run_each(_burns_then_raises, [(1,), (2,)])

        assert job_cost(raised.value) is not None

    async def test_a_batch_that_raises_carries_every_run_s_cost_in_the_sets_order(self, one: ProcessWorkers) -> None:
        """Flips if a batch with one failed run loses the runs that finished: its error carries every run's cost, in
        the sets' order (``job_costs``), the failed run's being the one ``job_cost`` answers, and a single job's
        error answers its own cost alone."""
        with pytest.raises(ValueError, match="burnt out") as raised:
            await one.run_each(_burns_or_raises, [(_TURNS, False), (_TURNS, True), (_TURNS, False)])

        costs = job_costs(raised.value)
        assert len(costs) == 3 and all(cost.cpu_seconds > 0 for cost in costs), costs
        assert costs[1] is job_cost(raised.value)
        with pytest.raises(ValueError, match="burnt out") as single:
            await one.run(_burns_then_raises, 1)
        assert job_costs(single.value) == (job_cost(single.value),)

    def test_an_error_no_job_raised_has_no_cost(self) -> None:
        assert job_cost(ValueError("not a job's")) is None
        assert job_costs(ValueError("not a job's")) == ()


class TestMetrics:
    async def test_each_job_s_cost_is_counted_by_pool_and_job(self, one: ProcessWorkers) -> None:
        """Flips if a job's CPU seconds and peak memory are not exposed as metrics by pool and job name (the 3tears
        way: counters and a gauge; alerting is the dashboards')."""
        name = f"{__name__}._touches"
        labels = {"pool": "costs", "job": name}

        def sample(metric: str, **more: str) -> float:
            return REGISTRY.get_sample_value(metric, {**labels, **more}) or 0.0

        jobs_before = sample("threetears_worker_jobs_total", memory=_EXPECTED.value)
        cpu_before = sample("threetears_worker_job_cpu_seconds_total")
        added_before = sample("threetears_worker_job_peak_added_bytes_total")

        _, cost = await one.run_costed(_touches, _BIG + _SLACK)

        assert sample("threetears_worker_jobs_total", memory=_EXPECTED.value) == jobs_before + 1
        assert sample("threetears_worker_job_cpu_seconds_total") == pytest.approx(cpu_before + cost.cpu_seconds)
        assert sample("threetears_worker_job_wall_seconds_total") > 0
        if cost.added_bytes is None:
            assert sample("threetears_worker_job_peak_added_bytes_total") == added_before
        else:
            assert sample("threetears_worker_job_peak_added_bytes_total") == added_before + cost.added_bytes
            assert sample("threetears_worker_job_peak_bytes") == cost.peak_bytes
