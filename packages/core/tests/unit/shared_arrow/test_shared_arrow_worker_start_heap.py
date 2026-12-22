"""A shared Arrow worker freezes the heap it starts with, after its pool's initializer, so a full collection walks only
what its jobs made: the release in place after a job that grew it (``shared_arrow._release_private``, a full
collection before the job's value goes back) no longer holds the answer for a walk of the start heap.

Why (2026-12-13, a hub broker worker): its start heap from the preloaded fork server was ~755,000 tracked objects, none
frozen, and one full collection of it took 115-146 ms on an M4 laptop; a 12 MB copy whose own work took 35-45 ms came
back in 165-225 ms, 3.3-6.1x its bare copy against a 2x bar.

The start heap here is the initializer's (``jobs.holds_start_heap``): ~755,000 tracked objects, instances with their
attributes' dicts and lists. They walk faster than a hub's modules (about 35 ms a collection where those took 115-146
ms), so the timed job is smaller than the hub's copy in the same proportion, its walk about its own work.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from packages.core.tests.unit.shared_arrow import jobs
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore
from threetears.core.testing.calibrate import best_seconds_interleaved, budget_problem

#: the tracked objects a hub broker worker held from its start (2026-12-13)
START_OBJECTS = 755_000

#: the rows the timed job writes as JSON: about 1.7 MB, 15-25 ms of work, near what walking the start heap took on
#: the old code
ROWS = 30_000

#: runs of each side a measurement takes (:func:`best_seconds_interleaved`)
RUNS = 3

#: the pool's bound, the report computes' own: no job here reaches it (the release under test is the growth's)
_BOUND = 2 << 30


def _pool(tmp_path: Path, objects: int) -> SharedArrowPool:
    """one worker that holds ``objects`` tracked objects from its start (``jobs.holds_start_heap``)."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20)
    return SharedArrowPool(
        store,
        workers=1,
        private_bytes=_BOUND,
        name="start heap",
        initializer=jobs.holds_start_heap,
        initargs=(objects,),
    )


@pytest.fixture
async def small_start(tmp_path: Path) -> AsyncIterator[SharedArrowPool]:
    """a worker holding 30,000 objects from its initializer; shut down after the test."""
    made = _pool(tmp_path, 30_000)
    yield made
    await made.close()


@pytest.fixture
async def real_start(tmp_path: Path) -> AsyncIterator[SharedArrowPool]:
    """a worker holding a hub broker worker's start heap (:data:`START_OBJECTS`); shut down after the test."""
    made = _pool(tmp_path, START_OBJECTS)
    yield made
    await made.close()


async def test_a_worker_starts_with_its_start_heap_frozen_after_its_initializer(
    small_start: SharedArrowPool,
) -> None:
    """Flips if a worker's start leaves its heap to the collector, or freezes it before the pool's initializer ran:
    the old code froze nothing (0), and every full collection walked the start heap."""
    seen = (await small_start.run(jobs.frozen_objects, read=False)).value
    print(f"\nfrozen {seen['frozen']:,}, tracked {seen['tracked']:,}")
    assert seen["frozen"] >= 30_000, f"the start heap, the initializer's 30,000 objects among it, is frozen: {seen}"


# times against the host's quiet (best_seconds_interleaved): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_a_job_that_releases_in_place_answers_within_twice_one_that_does_not(
    real_start: SharedArrowPool,
) -> None:
    """Flips if the release in place after a job walks the worker's start heap before the job's value goes back: on
    the old code the same job with a release took its own work plus a walk of ~755,000 objects (a hub broker's 12 MB
    copy, 3.3-6.1x its bare copy). Both sides run the same job on the same worker; only the grown side's worker reads
    as grown past ``_HAND_BACK_PAST`` after it, so it releases in place before answering, every run."""
    pool = real_start
    # the worker's first job sets what its releases are counted from (``_RELEASED.held``)
    await pool.run(jobs.copies_rows, ROWS, False, read=False)
    before = (await pool.run(jobs.releases_seen, read=False)).value
    grown = 0

    async def bare() -> None:
        await pool.run(jobs.copies_rows, ROWS, False, read=False)

    async def released() -> None:
        nonlocal grown
        grown += 1
        await pool.run(jobs.copies_rows, ROWS, True, read=False)

    baseline, took = await best_seconds_interleaved(bare, released, runs=RUNS)
    after = (await pool.run(jobs.releases_seen, read=False)).value
    print(f"\na job released in place: {took * 1000:.1f} ms, the same job unreleased {baseline * 1000:.1f} ms")
    assert after - before == grown, "every grown job, and none other, released in place"
    problem = budget_problem("a job released in place", took, baseline)
    assert problem is None, problem
