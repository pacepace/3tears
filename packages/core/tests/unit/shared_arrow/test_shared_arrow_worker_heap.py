"""A shared Arrow worker's C heap across many jobs shaped like a report's computes: what each job freed is handed back
to the system after it, so the worker holds about its base and one job's live size, never the high-water of every job
it ran."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest

from packages.core.tests.unit.shared_arrow import jobs
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore

TABLE = "t"

#: the mapped table's rows: each job turns an eighth to a half of them into Python rows, tens of MiB of transients
ROWS = 400_000

#: the jobs run: on the code before the fix they left 33-58 MiB of freed heap held, two to three times the mark
JOBS = 60

#: how much a worker may grow past what it held after its last release before it releases again
#: (``shared_arrow._HAND_BACK_PAST``), here apart from the code under test so the test runs the same on the code before
#: its fix
_MARK = 16 << 20

#: the pool's bound, the report computes' own (2 GiB): no job here reaches it, so on the old code no release runs
_BOUND = 2 << 30


def _table() -> pa.Table:
    """a table like a report's rows: an integer, a float and two text columns of varied lengths, built from buffers.

    :return: the table
    :rtype: pa.Table
    """
    index = np.arange(ROWS, dtype=np.int64)
    words = pa.array([f"state-{i % 57:02d}-county-{i % 3_141:04d}" for i in range(0, ROWS, 97)])
    names = pa.array([f"candidate {i:05d} " + "x" * (i % 40) for i in range(0, ROWS, 89)])
    return pa.table(
        {
            "a": pa.array(index * 7 % 100_003),
            "b": pa.array(index.astype(np.float64) / 3.0),
            "s": words.take(pa.array(index % len(words))),
            "n": names.take(pa.array((index * 31) % len(names))),
        }
    )


def _published(store: SharedArrowStore) -> None:
    """:func:`_table` published to ``store`` as version ``v1``.

    :param store: the store
    :ptype store: SharedArrowStore
    """
    store.publish("v1", {TABLE: _table()})


@pytest.fixture
async def pool(tmp_path: Path) -> AsyncIterator[SharedArrowPool]:
    """one worker over a store holding :func:`_table`, at the report computes' bound; shut down after the test."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    # built and published on a thread: on the loop the table's build held one turn 0.877 s of loop-thread CPU on a
    # loaded CI runner (2026-12-15, limit 0.533 s there), the test's own setup, no pool code
    await asyncio.to_thread(_published, store)
    made = SharedArrowPool(store, workers=1, private_bytes=_BOUND, name="heap")
    yield made
    await made.close()


async def test_a_worker_hands_back_what_its_jobs_freed(pool: SharedArrowPool) -> None:
    """Flips if a worker hands its freed C heap back only after a job past its pool's bound (2 GiB): 60 jobs of tens of
    MiB each left its main heap 32-58 MiB over its base, resident and freed, its live bytes 1 MiB more (2026-12-06,
    Linux). Judged by the heap's resident bytes: glibc's free count keeps what a trim already gave back."""
    base = (await pool.run(jobs.heap_held)).value
    if not base:
        pytest.skip("no glibc: its heap cannot be read")
    largest = 0
    peaks = []
    for seed in range(JOBS):
        largest = max(largest, (await pool.run(jobs.churns_heap, TABLE, seed)).value)
        peaks.append(pool.last_private)
    after = (await pool.run(jobs.heap_held)).value
    released = (await pool.run(jobs.released_heap)).value
    mib = 1 << 20
    print(
        f"\nbase: private {base['private'] / mib:.0f} MiB, heap {base['arena'] / mib:.0f} MiB"
        f" (in use {base['in_use'] / mib:.0f}, free held {base['free_held'] / mib:.0f},"
        f" resident {base['heap_resident'] / mib:.0f}); pymalloc-sized maps {base['middle_maps'] / mib:.0f} MiB"
        f"\nlargest job's text and pickle {largest / mib:.0f} MiB;"
        f" job peaks {min(peaks) / mib:.0f}-{max(peaks) / mib:.0f} MiB"
        f"\nafter {JOBS} jobs: private {after['private'] / mib:.0f} MiB"
        f" (+{(after['private'] - base['private']) / mib:.0f}),"
        f" heap {after['arena'] / mib:.0f} MiB (in use {after['in_use'] / mib:.0f},"
        f" free held {after['free_held'] / mib:.0f}, resident {after['heap_resident'] / mib:.0f});"
        f" pymalloc-sized maps {after['middle_maps'] / mib:.0f} MiB"
        f"\na release on top: private {released['private'] / mib:.0f} MiB, heap resident"
        f" {released['heap_resident'] / mib:.0f} MiB; release {released['release_us'] / 1000:.1f} ms"
        f" (gc {released['gc_us'] / 1000:.1f}, Arrow {released['arrow_us'] / 1000:.1f},"
        f" trim {released['trim_us'] / 1000:.1f})"
    )
    live = after["in_use"] - base["in_use"]
    assert after["heap_resident"] - base["heap_resident"] <= live + _MARK, (
        "the worker's heap held more than its live bytes and the hand-back mark"
    )
