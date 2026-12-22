"""A shared Arrow worker's release in place after a job that grew it (``shared_arrow._release_private``) runs after the
job's answer is sent, never before it: the caller never waits for it, and the worker's next job waits for what of it is
left before starting.

Why (hub broker, 2026-12-16): the release ran before the value went back, so a 12 MB copy past ``_HAND_BACK_PAST``
answered after a full collection, Arrow's pool release and glibc's trim, 2.5-6.1x its bare copy, and the broker's loop
timing test failed on every run since the release was added.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from packages.core.tests.unit.shared_arrow import jobs
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore

#: what each release in place is made to take (``jobs.slows_release``): far over a small job's own work and its trip
SLOW_RELEASE_SECONDS = 1.0

#: the rows the job writes as JSON: a few milliseconds of work
ROWS = 2_000

#: the pool's bound: no job here reaches it (the release under test is the growth's)
_BOUND = 2 << 30


@pytest.fixture
async def pool(tmp_path: Path) -> AsyncIterator[SharedArrowPool]:
    """one worker; shut down after the test."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20)
    made = SharedArrowPool(store, workers=1, private_bytes=_BOUND, name="release after answer")
    yield made
    await made.close()


@pytest.mark.loop_timing
async def test_a_job_that_grew_its_worker_answers_before_the_release_in_place(pool: SharedArrowPool) -> None:
    """Flips if the release in place after a grown job runs before its answer goes back: on the old code the grown
    job's answer waited for the whole release (here made to take a second); now it answers in a fraction of it, the
    release still runs (seen by the next job, which waits for it), and exactly once."""
    # the worker's first job sets what its releases are counted from (``_RELEASED.held``)
    await pool.run(jobs.copies_rows, ROWS, False, read=False)
    await pool.run(jobs.slows_release, SLOW_RELEASE_SECONDS, read=False)
    before = (await pool.run(jobs.releases_seen, read=False)).value

    started = time.perf_counter()
    await pool.run(jobs.copies_rows, ROWS, True, read=False)
    answered = time.perf_counter() - started

    # the next job starts once the release has ended: it sees it
    after = (await pool.run(jobs.releases_seen, read=False)).value
    print(
        f"\nthe grown job answered in {answered * 1000:.1f} ms; its release takes {SLOW_RELEASE_SECONDS * 1000:.0f} ms"
    )
    assert after - before == 1, "the grown job, and none other, released in place"
    assert answered < SLOW_RELEASE_SECONDS / 2, (
        f"the grown job answered in {answered:.3f} s: its answer waited for the release in place "
        f"({SLOW_RELEASE_SECONDS} s)"
    )
