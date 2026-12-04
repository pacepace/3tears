"""A shared Arrow pool's job reports what it cost its worker on its result (``JobResult.cost``), and on its error when
it raises (:func:`~threetears.core.process_workers.job_cost`): measured in the worker around the job's run."""

from __future__ import annotations

import mmap
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from packages.core.tests.unit.shared_arrow.jobs import allocates_in_arrow
from threetears.core.process_workers import JobCost, MemoryMeasure, job_cost
from threetears.core.shared_arrow import JobContext, SharedArrowPool, SharedArrowStore

_MIB = 1 << 20
_BIG = 64 * _MIB

#: what a big job touches past :data:`_BIG`: the worker's other memory moves a little while a job runs (an arena
#: let go: 1 MiB measured on Linux), so the job touches more than it is held to have added
_SLACK = 4 * _MIB
_TURNS = 2_000_000

#: how this platform measures a job's peak (as ``test_process_worker_costs``)
_EXPECTED = (
    MemoryMeasure.RESIDENT_HIGH_WATER
    if sys.platform.startswith("linux")
    else MemoryMeasure.FOOTPRINT_HIGH_WATER
    if sys.platform == "darwin"
    else MemoryMeasure.NOT_MEASURED
)


def burns(context: JobContext, turns: int) -> int:
    """spend CPU: ``turns`` additions; the worker's process id."""
    total = 0
    for turn in range(turns):
        total += turn
    return os.getpid()


def touches(context: JobContext, nbytes: int) -> int:
    """map ``nbytes`` of anonymous memory, touch every page and let it go; the worker's process id."""
    if nbytes:
        held = mmap.mmap(-1, nbytes)
        for index in range(0, nbytes, mmap.PAGESIZE):
            held[index] = 1
        held.close()
    return os.getpid()


def burns_then_raises(context: JobContext, turns: int) -> None:
    """spend CPU, then fail."""
    burns(context, turns)
    raise ValueError("burnt out")


@pytest.fixture
async def single(tmp_path: Path) -> AsyncIterator[SharedArrowPool]:
    """one worker over a store, so every job of a test runs in the same reused process."""
    made = SharedArrowPool(
        SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20), workers=1, private_bytes=1 << 40, name="costs"
    )
    yield made
    await made.close()


async def test_a_job_s_cpu_seconds_scale_with_the_work_it_does(single: SharedArrowPool) -> None:
    """Flips if ``JobResult.cost`` is not the worker's own CPU around the job: four times the work, against a
    calibration run on the same worker, reports about four times the CPU (2.5 to 6, for the machine)."""
    await single.run(burns, _TURNS, read=False)
    calibration = (await single.run(burns, _TURNS, read=False)).cost
    four = (await single.run(burns, 4 * _TURNS, read=False)).cost

    assert isinstance(calibration, JobCost) and calibration.cpu_seconds > 0
    assert 2.5 * calibration.cpu_seconds <= four.cpu_seconds <= 6 * calibration.cpu_seconds, (calibration, four)
    assert four.wall_seconds > 0


async def test_a_job_s_peak_is_its_own_and_a_reused_worker_s_next_job_does_not_inherit_it(
    single: SharedArrowPool,
) -> None:
    """Flips if a job's peak is not measured around it where the platform can, or a reused worker's next small job
    reports the big one's peak (a lifetime high-water mark never reset).

    Held to sizes on Linux only, and only by the reset: the next job's peak at least 32 MiB under the big one's.
    macOS's footprint is reported, never compared to a size (it moves by whole 16 KiB pages when the job's thread
    changes CPU cluster: ``process_workers``' docstring); nor is the big job held to adding all it touched on Linux,
    where the worker's resident start fell 1.0 and 4.6 MiB while such a job ran (``test_process_worker_costs``). The
    bytes a job allocated prove both on every platform, the same every run (the traced pool's test below)."""
    await single.run(touches, 0, read=False)
    nothing = await single.run(touches, 0, read=False)
    big = await single.run(touches, _BIG + _SLACK, read=False)
    after = await single.run(touches, 0, read=False)

    assert nothing.value == big.value == after.value, "one worker ran every job"
    costs = (nothing.cost, big.cost, after.cost)
    assert all(cost.memory is _EXPECTED for cost in costs), costs
    if _EXPECTED is MemoryMeasure.NOT_MEASURED:
        assert all(cost.peak_bytes is None and cost.added_bytes is None for cost in costs)
        return
    for cost in costs:
        assert isinstance(cost.start_bytes, int) and cost.start_bytes >= 0, cost
        assert isinstance(cost.peak_bytes, int) and cost.peak_bytes >= 0, cost
        assert cost.added_bytes is not None and cost.added_bytes >= 0, cost
    if _EXPECTED is not MemoryMeasure.RESIDENT_HIGH_WATER:
        return
    assert big.cost.peak_bytes is not None and after.cost.peak_bytes is not None and after.cost.added_bytes is not None
    assert after.cost.peak_bytes <= big.cost.peak_bytes - _BIG // 2, costs
    assert after.cost.added_bytes < 8 * _MIB, after.cost


async def test_a_job_that_raises_carries_its_cost_on_its_error(single: SharedArrowPool) -> None:
    with pytest.raises(ValueError, match="burnt out") as raised:
        await single.run(burns_then_raises, _TURNS, read=False)

    cost = job_cost(raised.value)
    assert cost is not None
    assert cost.cpu_seconds > 0
    assert cost.memory is _EXPECTED


async def test_a_pool_made_to_trace_allocations_reports_what_each_job_allocated(tmp_path: Path) -> None:
    """Flips if a shared Arrow pool's job does not carry the bytes it allocated where the pool traces them (Arrow's
    pool for the job counted, a reused worker's next job its own), or carries a figure where the pool does not."""
    traced = SharedArrowPool(
        SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20),
        workers=1,
        private_bytes=1 << 40,
        name="costs-traced",
        trace_allocations=True,
    )
    plain = SharedArrowPool(
        SharedArrowStore(tmp_path / "shm-plain", max_bytes=16 << 20), workers=1, private_bytes=1 << 40, name="costs"
    )
    try:
        await traced.run(allocates_in_arrow, 0, read=False)
        big = await traced.run(allocates_in_arrow, _BIG, read=False)
        small = await traced.run(allocates_in_arrow, 0, read=False)
        untraced = await plain.run(allocates_in_arrow, _BIG, read=False)
    finally:
        await traced.close()
        await plain.close()

    assert big.cost.allocated_bytes is not None and big.cost.allocated_bytes >= _BIG, big.cost
    assert small.cost.allocated_bytes is not None and small.cost.allocated_bytes < _MIB, small.cost
    assert untraced.cost.allocated_bytes is None, untraced.cost
