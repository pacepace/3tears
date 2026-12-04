"""What a change-cost test of a file-set update holds its costs to: the night's load, the yardstick job run in the
same worker as the change, and the bounds a change's stages must stay within (``cut_update_costs``). Moved here from
the reports product's tests with the update pass (``cut_updates``), so both repos hold a change to the same bounds.

The night: a million rows over 51 scopes (the scope of row ``n`` is the ``n % 51``-th of :data:`_NIGHT_SCOPES`), as
``test_moved_keys`` and ``test_moved_rows`` hold it. The yardstick (:func:`night_pass_job`) is the night's keys made
and sorted, about the least work a job that read the whole table would do: a stage's CPU is held to a share of it, in
the same worker and the same test, so a slow or busy machine moves both sides.
"""

from __future__ import annotations

from typing import Final

import numpy as np
import pyarrow as pa

from threetears.core.collections.cut_update_costs import CutUpdateCosts, StageCosts
from threetears.core.collections.delta_files import TableDelta
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.process_workers import JobCost, MemoryMeasure, ProcessWorkers
from threetears.core.shared_arrow import JobContext, SharedArrowPool

__all__ = [
    "allocated_bound",
    "assert_costs_the_change",
    "calibrated",
    "calibrated_in",
    "night_load",
    "night_pass_job",
]

#: night size: a table of about a million rows
_NIGHT_ROWS: Final = 1_000_000
#: the night's scopes: row ``n`` is the ``n % 51``-th's
_NIGHT_SCOPES: Final = tuple(f"S{n:02d}" for n in range(50)) + ("VA",)
#: the column naming a night row's scope
_NIGHT_SCOPE_COLUMN: Final = "scope_code"

#: a reading stage of a change spends under this share of the yardstick's CPU (:func:`night_pass_job`, run in the same
#: worker in the same test). Measured 2026-12-03, three runs each: macOS, the moved keys' job 0.001 to 0.002 s, the
#: keyed read 0.002 to 0.003 s, the yardstick 0.15 to 0.26 s; Linux (a container), the jobs 0.001 and 0.002 s, the
#: yardstick 0.13 to 0.32 s: 40 to 200 times under it. A ratio, never a number of seconds
_CPU_SHARE: Final = 10
#: a reading stage of a change allocates at most this floor plus :data:`_CHANGE_MULTIPLE` times the change's own
#: bytes at its peak (``JobCost.allocated_bytes``: Arrow's pool for the job and ``tracemalloc``'s peak, by the byte),
#: on every platform. It counts what the job allocates, not the pages the process holds, so it has no page granularity
#: and no CPU-cluster noise (macOS's footprint moved 0 to 377 KB for one keyed read); but it counts every transient
#: Python object, which reuses memory the worker held and so was not in the footprint: the floor is higher than the
#: footprint's was (128 KiB). It is the keyed read's own working set: the version's file listing parsed (140,925 bytes
#: at its peak for the night's 52 parts a table) and its parts index (132,674), each let go before the next. Measured
#: 2026-12-03 on macOS, after a warm-up: 5 rows (268 bytes), the moved keys' job 10,750 to 10,862 (its result's file
#: names are ``uuid7``'s, whose integers vary in size) and the keyed read 147,606 (119 runs of 120; a longer test
#: directory adds 5 bytes); 200 rows and a clear (10,675 bytes), 17,775 and 159,506. The 5-row bound is 200,896, 36%
#: above the keyed read; a stage that reads the cut's whole part (1,046,524 bytes) into memory allocated 1,208,695, 6
#: times the bound (``test_cut_updates``, ``whole_part_read_job``). What it cannot see: a read of a whole part or table
#: through the mapped file with no copy (Linux's resident bound below catches that one); memory a native library takes
#: from the system allocator itself (DuckDB: no stage of a files update runs it)
_ALLOCATED_FLOOR: Final = 192 << 10
_CHANGE_MULTIPLE: Final = 16
#: the writer's job (``write_file_set_version_job``: the lent rows encoded, written, and gzipped) allocates at most
#: this floor plus :data:`_CHANGE_MULTIPLE` times the change's bytes at its peak, on every platform. The floor is the
#: job's own working memory, zlib's deflate state (about 256 KiB, from Python's allocator) the most of it. Measured
#: 2026-12-03 on macOS after a warm-up, the writer's worker holding no whole part before: 5 rows (268 bytes) 314,097
#: to 314,192 over 40 runs (its files' temporary names are ``uuid7``'s); 200 rows and a clear (10,675 bytes) 350,499.
#: The 5-row bound is 397,504, 26% above it. A writer that builds the cut's whole part (1,046,524 bytes) allocates at least the part beside the same
#: zlib state (reasoned, not run: the part's bytes alone are 2.6 times the 5-row bound and above the 200-row bound,
#: 564,016). What it cannot see: a writer that maps the cut's full and reads it without copying; a build of less than
#: about half the part
_WRITE_ALLOCATED_FLOOR: Final = 384 << 10
#: where memory is resident memory (Linux ``VmHWM``), every page of the copy's mapped part a job touches counts, and
#: the kernel maps a part's pages in runs around each one read (fault-around), so a keyed read of 5 keys in a 1 MB part
#: touches nearly all of it (measured 2026-12-03, a Linux container: 1,097,728 bytes for a 1,046,524-byte part). There
#: the reading stages are held to this many of the cut's parts too: a read of other parts or of the table, mapped
#: without a copy and so not in the allocated figure, fails it
_RESIDENT_PARTS: Final = 2
#: Linux: the writer's job adds at most this floor plus :data:`_CHANGE_MULTIPLE` times the change's bytes of resident
#: memory (``VmHWM``). Measured 2026-12-03 after a warm-up, the writer's worker holding no whole part before, in a
#: ``python:3.14-slim`` container: 5 rows (268 bytes) 61,440 to 65,536, 200 rows and a clear (10,675 bytes) 176,128 to
#: 180,224; a job made to concatenate the cut's full with a row added 2,830,336 to 3,026,944, and the test failed
_RESIDENT_WRITE_FLOOR: Final = 512 << 10


def night_load(table: str) -> TableDelta:
    """the night's load of a results table as one commit: :data:`_NIGHT_ROWS` rows over :data:`_NIGHT_SCOPES`, keyed
    ``(scope_code, geo_id)`` with an ``amount``, made in Arrow.

    :param table: the table's name
    :ptype table: str
    :return: the commit's delta
    :rtype: TableDelta
    """
    geo = np.arange(_NIGHT_ROWS)
    scopes = pa.array(np.array(_NIGHT_SCOPES)[geo % len(_NIGHT_SCOPES)], pa.string())
    columns = (
        Column(name=_NIGHT_SCOPE_COLUMN, column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="amount", column_type=BIGINT_TYPE),
    )
    delta = TableDelta(name=table, types=rail_arrow_types(columns), key=(_NIGHT_SCOPE_COLUMN, "geo_id"))
    delta.arrow(
        pa.table(
            {
                _NIGHT_SCOPE_COLUMN: scopes,
                "geo_id": pa.array(geo, pa.int64()),
                "amount": pa.array(geo * 3, pa.int64()),
            }
        ),
        [_NIGHT_SCOPE_COLUMN, "geo_id", "amount"],
    )
    return delta


def night_pass_job(_context: JobContext | None = None) -> int:
    """the CPU and memory yardstick, run in the same worker as the change it measures: the night's keys made and
    sorted by key. A ``SharedArrowPool`` job (given a context) and a ``ProcessWorkers`` one (given none) alike.

    :param _context: the job's context, when run on a ``SharedArrowPool``
    :ptype _context: JobContext | None
    :return: the rows sorted
    :rtype: int
    """
    geo = np.arange(_NIGHT_ROWS)
    keys = pa.table(
        {_NIGHT_SCOPE_COLUMN: pa.array(np.array(_NIGHT_SCOPES)[geo % len(_NIGHT_SCOPES)], pa.string()), "geo_id": geo}
    )
    return int(keys.sort_by([(_NIGHT_SCOPE_COLUMN, "ascending"), ("geo_id", "ascending")]).num_rows)


async def calibrated(pool: SharedArrowPool) -> JobCost:
    """the yardstick's cost in the pool's (one) worker, as 3tears measured it there.

    :param pool: the reading stages' pool
    :ptype pool: SharedArrowPool
    :return: its cost
    :rtype: JobCost
    """
    done = await pool.run(night_pass_job, read=False)
    assert done.value == _NIGHT_ROWS
    return done.cost


async def calibrated_in(workers: ProcessWorkers) -> JobCost:
    """the yardstick's cost in a ``ProcessWorkers`` pool's (one) worker (the writer's), as 3tears measured it there.

    :param workers: the writer's workers
    :ptype workers: ProcessWorkers
    :return: its cost
    :rtype: JobCost
    """
    answer, cost = await workers.run_costed(night_pass_job)
    assert answer == _NIGHT_ROWS
    return cost


def allocated_bound(change: int) -> int:
    """the most a reading stage of a change may allocate at its peak, on every platform.

    :param change: the change's own bytes
    :ptype change: int
    :return: the bytes
    :rtype: int
    """
    return _ALLOCATED_FLOOR + _CHANGE_MULTIPLE * change


def _write_allocated_bound(change: int) -> int:
    """the most the writer's job may allocate at its peak writing a change, on every platform.

    :param change: the change's own bytes
    :ptype change: int
    :return: the bytes
    :rtype: int
    """
    return _WRITE_ALLOCATED_FLOOR + _CHANGE_MULTIPLE * change


def assert_costs_the_change(
    costs: CutUpdateCosts, yardstick: JobCost, change: int, part: int, *, writer: JobCost | None = None
) -> None:
    """a change's stages cost the change in their worker, not the night: each reading stage's and the writer's CPU
    under a tenth of the yardstick's in the same worker (same test); each stage's allocated memory at its peak within
    its bound (:func:`allocated_bound`, :func:`_write_allocated_bound`), on every platform; and, where memory is
    resident memory (Linux), each stage's added memory within its bound too. macOS's footprint is reported, never
    asserted: it moves by whole pages with the CPU cluster the job's thread ran on (``process_workers``' docstring).
    Where the platform measures no peak, the costs say so job by job and carry no figure (never a 0).

    The pools must trace allocations (made with ``trace_allocations=True``): the reading stages' and, for a pass that
    writes, the writer's.

    :param costs: the update's costs
    :ptype costs: CutUpdateCosts
    :param yardstick: :func:`night_pass_job`'s cost in the reading stages' worker
    :ptype yardstick: JobCost
    :param change: the change's own bytes
    :ptype change: int
    :param part: the bytes of the cut's whole part of the table that moved (the night's)
    :ptype part: int
    :param writer: :func:`night_pass_job`'s cost in the writer's worker; None for a pass that writes no file
    :ptype writer: JobCost | None
    :return: nothing
    :rtype: None
    """
    for stage in (costs.moved_keys_cost, costs.moved_rows_cost):
        assert stage.jobs == 1
        assert stage.cpu_seconds * _CPU_SHARE < yardstick.cpu_seconds, (stage, yardstick)
    write = costs.write_cost
    if writer is None:
        assert write == StageCosts() and costs.files_written == 0, "no file written: no writer's job"
    else:
        assert write.jobs == 1, "one writer's job for the version, whatever files it writes"
        assert write.cpu_seconds * _CPU_SHARE < writer.cpu_seconds, (write, writer)
    _assert_allocations(costs, yardstick, change, part, writer)
    if yardstick.memory is MemoryMeasure.NOT_MEASURED:
        # no per-job peak here: every job says so, and no figure stands in for one
        assert costs.memory_not_measured == costs.jobs and costs.largest_added_bytes is None, costs
        return
    assert costs.memory_not_measured == 0
    if yardstick.memory is MemoryMeasure.RESIDENT_HIGH_WATER:
        _assert_resident(costs, yardstick, change, part, writer)


def _assert_allocations(
    costs: CutUpdateCosts, yardstick: JobCost, change: int, part: int, writer: JobCost | None
) -> None:
    """each stage's allocated bytes at its peak within its bound (:func:`assert_costs_the_change`).

    :param costs: the update's costs
    :ptype costs: CutUpdateCosts
    :param yardstick: :func:`night_pass_job`'s cost in the reading stages' worker
    :ptype yardstick: JobCost
    :param change: the change's own bytes
    :ptype change: int
    :param part: the bytes of the cut's whole part
    :ptype part: int
    :param writer: :func:`night_pass_job`'s cost in the writer's worker; None for a pass that writes no file
    :ptype writer: JobCost | None
    :return: nothing
    :rtype: None
    """
    untraced = "its pool traces no allocations: make it with trace_allocations=True"
    assert yardstick.allocated_bytes is not None, f"the reading stages' worker: {untraced}"
    bound = allocated_bound(change)
    assert bound * 10 < yardstick.allocated_bytes, "the bound misses a table's load"
    assert bound * 2 < part, "the bound cannot tell the change from a copy of its cut's whole part"
    for stage in (costs.moved_keys_cost, costs.moved_rows_cost):
        assert stage.largest_allocated_bytes is not None, f"a reading stage: {untraced}"
        assert stage.largest_allocated_bytes <= bound, (stage, bound, part)
    if writer is None:
        return
    assert writer.allocated_bytes is not None, f"the writer's worker: {untraced}"
    written = _write_allocated_bound(change)
    assert written * 10 < writer.allocated_bytes, "the bound misses a table's load"
    assert written < part, "the bound cannot tell the change from a build of its cut's whole part"
    write = costs.write_cost
    assert write.largest_allocated_bytes is not None, f"the writer: {untraced}"
    assert write.largest_allocated_bytes <= written, (write, written, part)


def _assert_resident(costs: CutUpdateCosts, yardstick: JobCost, change: int, part: int, writer: JobCost | None) -> None:
    """Linux: each stage's added resident memory within its bound (:func:`assert_costs_the_change`).

    :param costs: the update's costs
    :ptype costs: CutUpdateCosts
    :param yardstick: :func:`night_pass_job`'s cost in the reading stages' worker
    :ptype yardstick: JobCost
    :param change: the change's own bytes
    :ptype change: int
    :param part: the bytes of the cut's whole part
    :ptype part: int
    :param writer: :func:`night_pass_job`'s cost in the writer's worker; None for a pass that writes no file
    :ptype writer: JobCost | None
    :return: nothing
    :rtype: None
    """
    bound = _RESIDENT_PARTS * part
    assert yardstick.added_bytes is not None and bound * 10 < yardstick.added_bytes, "the bound misses a table's load"
    for stage in (costs.moved_keys_cost, costs.moved_rows_cost):
        assert stage.largest_added_bytes is not None and stage.largest_added_bytes <= bound, (stage, bound, part)
    if writer is None:
        return
    written = _RESIDENT_WRITE_FLOOR + _CHANGE_MULTIPLE * change
    assert writer.added_bytes is not None and written * 10 < writer.added_bytes, "the bound misses a table's load"
    assert written < part, "the bound cannot tell the change from a build of its cut's whole part"
    write = costs.write_cost
    assert write.largest_added_bytes is not None and write.largest_added_bytes <= written, (write, written, part)
