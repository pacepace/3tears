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
#: where memory is the process's own footprint (macOS: a copy counts, a mapped file's clean pages do not), a reading
#: stage adds at most this floor plus :data:`_CHANGE_MULTIPLE` times the change's own bytes. Memory rises by whole
#: pages (16 KiB on macOS): the floor is 8 of them. Measured 2026-12-03 (after a warm-up, three runs): 5 rows (341
#: bytes), the moved keys' job 0 and the keyed read 16 to 48 KiB; 200 rows and a clear (10,675 bytes), 112 KiB and 48
#: KiB. A whole scope's part read into memory (1,046,524 bytes) added 1,114,112: the 5-row bound is 136,528
_PAGE_FLOOR: Final = 128 << 10
_CHANGE_MULTIPLE: Final = 16
#: where memory is resident memory (Linux ``VmHWM``), every page of the copy's mapped part a job touches counts, and
#: the kernel maps a part's pages in runs around each one read (fault-around), so a keyed read of 5 keys in a 1 MB part
#: touches nearly all of it (measured 2026-12-03, a Linux container: 1,097,728 bytes for a 1,046,524-byte part). There
#: the bound is this many of the cut's parts: a read of other parts or of the table fails it
_RESIDENT_PARTS: Final = 2
#: the writer's job (``write_file_set_version_job``: the lent rows encoded, written, and gzipped) adds at most this
#: floor plus :data:`_CHANGE_MULTIPLE` times the change's bytes, on either platform. The floor is the job's own working
#: memory (the gzip stream's state and the encoders' buffers: about 256 KiB of zlib's alone). Measured 2026-12-03
#: after a warm-up, the writer's worker holding no whole part before: macOS footprint, 5 rows (268 bytes) 0 to 229,376
#: over a dozen runs, 200 rows and a clear (10,675 bytes) 114,688 to 344,064; Linux (a ``python:3.14-slim`` container,
#: resident), 61,440 to 65,536 and 176,128 to 180,224. A writer that builds the cut's whole part (1,046,524 bytes)
#: adds at least the part: shown so, a job made to concatenate the cut's full with a row added 999,424 to 1,015,832
#: (macOS) and 2,830,336 to 3,026,944 (Linux), and the test failed. What it cannot catch: on macOS, a writer that maps
#: the cut's full and reads it without copying; and on either, a build of less than about half the part
_WRITE_FLOOR: Final = 512 << 10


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


def _memory_bound(measure: MemoryMeasure, change: int, part: int) -> int:
    """the most memory a reading stage of a change may add at its peak, by how the platform measures it.

    :param measure: how the platform measures a job's memory (``JobCost.memory``)
    :ptype measure: MemoryMeasure
    :param change: the change's own bytes
    :ptype change: int
    :param part: the bytes of the cut's part of the table that moved
    :ptype part: int
    :return: the bytes
    :rtype: int
    """
    if measure is MemoryMeasure.RESIDENT_HIGH_WATER:
        return _RESIDENT_PARTS * part
    return _PAGE_FLOOR + _CHANGE_MULTIPLE * change


def _write_memory_bound(change: int) -> int:
    """the most memory the writer's job may add at its peak writing a change, on either platform.

    :param change: the change's own bytes
    :ptype change: int
    :return: the bytes
    :rtype: int
    """
    return _WRITE_FLOOR + _CHANGE_MULTIPLE * change


def assert_costs_the_change(
    costs: CutUpdateCosts, yardstick: JobCost, change: int, part: int, *, writer: JobCost | None = None
) -> None:
    """a change's stages cost the change in their worker, not the night: each reading stage's and the writer's CPU
    under a tenth of the yardstick's in the same worker (same test), and, where the platform measures memory, each
    stage's added memory within its bound (:func:`_memory_bound`, :func:`_write_memory_bound`). Where the platform
    measures none, the costs say so job by job and carry no figure (never a 0).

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
    if yardstick.memory is MemoryMeasure.NOT_MEASURED:
        # no per-job peak here: every job says so, and no figure stands in for one
        assert costs.memory_not_measured == costs.jobs and costs.largest_added_bytes is None, costs
        return
    assert costs.memory_not_measured == 0
    bound = _memory_bound(yardstick.memory, change, part)
    assert yardstick.added_bytes is not None and bound * 10 < yardstick.added_bytes, "the bound misses a table's load"
    if yardstick.memory is MemoryMeasure.FOOTPRINT_HIGH_WATER:
        assert bound * 2 < part, "the bound cannot tell the change from a copy of its cut's whole part"
    for stage in (costs.moved_keys_cost, costs.moved_rows_cost):
        assert stage.largest_added_bytes is not None and stage.largest_added_bytes <= bound, (stage, bound, part)
    if writer is not None:
        written = _write_memory_bound(change)
        assert writer.added_bytes is not None and written * 10 < writer.added_bytes, "the bound misses a table's load"
        assert written < part, "the bound cannot tell the change from a build of its cut's whole part"
        assert write.largest_added_bytes is not None and write.largest_added_bytes <= written, (write, written, part)
