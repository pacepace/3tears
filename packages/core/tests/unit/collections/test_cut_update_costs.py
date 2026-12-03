"""What one cut's update cost (``cut_update_costs``), and the rig that shows it sent no L3 statement
(``threetears.core.testing.l3_tripwire``). Ported from the reports product's ``tests/pod/test_no_l3_while_making.py``
with the update pass (``cut_updates``); its night-size run of the reading stages is held by ``test_cut_updates``'
night-size passes, which run the same stages and the write.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Final

import pytest
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.request_timing import note_round_trip
from threetears.core.collections.cut_update_costs import (
    CutUpdateCosts,
    L3ReadWhileMakingError,
    MeasuringPool,
    Stage,
    StageCosts,
    making,
)
from threetears.core.collections.moved_keys import MovedKeys, moved_keys_job
from threetears.core.process_workers import JobCost, MemoryMeasure, with_job_cost
from threetears.core.shared_arrow import JobResult, SharedArrowPool, SharedArrowStore
from threetears.core.testing.change_costs import night_pass_job
from threetears.core.testing.l3_tripwire import L3TouchedError, install, touch_l3_job, tripwires, uses

#: an update that read no key
_EMPTY_KEYS: Final = MovedKeys(tables={}, segment=None)


@pytest.fixture
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """the file every L3 use is written to; L3 rigged to fail in this process for the test."""
    written = str(tmp_path / "l3-used.log")
    for owner, name, replacement in tripwires(written):
        monkeypatch.setattr(owner, name, replacement)
    return written


@pytest.fixture
async def pool(tmp_path: Path, record: str) -> AsyncIterator[SharedArrowPool]:
    """one worker process, L3 rigged to fail in it from its start."""
    made = SharedArrowPool(
        SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28),
        workers=1,
        private_bytes=1 << 28,
        name="no-l3-test",
        initializer=install,
        initargs=(record,),
    )
    yield made
    await made.close()


@pytest.fixture
def handle(record: str) -> NatsProxyL3Backend:
    """a process's L3 handle, every function of it failing. A request is refused on the wire: noted as sent first,
    as 3tears' handle notes every request it sends (``request_timing.note_round_trip``, where the update's tally,
    ``cut_update_costs.making``, counts L3 requests), then refused by the tripwire."""
    held = object.__new__(NatsProxyL3Backend)
    refused = held.nats_request_bytes

    async def sent(subject: str, payload: dict[str, Any], **kwargs: Any) -> bytes:
        note_round_trip(0.0)
        reply: bytes = await refused(subject, payload, **kwargs)
        return reply

    held.nats_request_bytes = sent  # type: ignore[method-assign]
    return held


async def test_the_tripwire_fires_in_a_worker_and_in_this_process(
    pool: SharedArrowPool, record: str, handle: NatsProxyL3Backend
) -> None:
    """Flips if the rig is vacuous: a statement and a TCP connect in a worker, and a statement on the process's handle
    here, are each refused and written down (so an empty record means none was sent)."""
    assert "NatsProxyL3Backend.fetch" in (await pool.run(touch_l3_job, "statement", read=False)).value
    assert "TCP connect" in (await pool.run(touch_l3_job, "connect", read=False)).value
    async with making(pool) as made:
        with pytest.raises(L3TouchedError):
            await handle.nats_request_bytes("ns.l3.tx.fetch", {"query": "SELECT 1 FROM t"})
    costs = made.costs(_EMPTY_KEYS, [])
    assert costs.l3_requests == 1
    with pytest.raises(L3ReadWhileMakingError):
        costs.assert_no_l3()
    used = uses(record)
    assert len(used) == 3 and sum("NatsProxyL3Backend.nats_request_bytes" in line for line in used) == 1


def test_the_costs_add_the_stages_own_counts() -> None:
    """Flips if a counter drops a stage's count: an update with no keys and no jobs costs nothing."""
    costs = CutUpdateCosts.of(_EMPTY_KEYS, [], [], 0)
    assert costs == CutUpdateCosts(
        rows_read=0,
        parts_read=0,
        values_compared=0,
        delta_files_read=0,
        files_written=0,
        bytes_written=0,
        l3_requests=0,
        moved_keys_cost=StageCosts(jobs=0, cpu_seconds=0.0, largest_added_bytes=None, memory_not_measured=0),
        moved_rows_cost=StageCosts(jobs=0, cpu_seconds=0.0, largest_added_bytes=None, memory_not_measured=0),
        delta_list_cost=StageCosts(jobs=0, cpu_seconds=0.0, largest_added_bytes=None, memory_not_measured=0),
        write_cost=StageCosts(jobs=0, cpu_seconds=0.0, largest_added_bytes=None, memory_not_measured=0),
    )
    assert costs.jobs == 0 and costs.cpu_seconds == 0.0
    assert costs.largest_added_bytes is None, "no job measured: no figure, never 0"


def test_a_job_whose_memory_is_not_measured_is_counted_and_never_a_zero() -> None:
    """Flips if a job whose memory 3tears did not measure is added as 0 or dropped: it is counted by its stage, left
    out of the largest figure, and a stage with no measured job has no figure."""
    measured = JobCost(0.5, 0.6, MemoryMeasure.FOOTPRINT_HIGH_WATER, 100, 150)
    unmeasured = JobCost(0.25, 0.3, MemoryMeasure.NOT_MEASURED, None, None)
    costs = CutUpdateCosts.of(
        _EMPTY_KEYS, [], [(Stage.MOVED_KEYS, measured), (Stage.MOVED_ROWS, unmeasured), (Stage.MOVED_KEYS, measured)], 0
    )
    assert costs.moved_keys_cost == StageCosts(jobs=2, cpu_seconds=1.0, largest_added_bytes=50, memory_not_measured=0)
    assert costs.moved_rows_cost == StageCosts(
        jobs=1, cpu_seconds=0.25, largest_added_bytes=None, memory_not_measured=1
    )
    assert costs.jobs == 3 and costs.cpu_seconds == 1.25
    assert costs.largest_added_bytes == 50 and costs.memory_not_measured == 1
    assert costs.stages[Stage.WRITE] == StageCosts(), "no writer's job given: none counted"


def test_the_lists_and_the_writers_jobs_are_stages_of_their_own() -> None:
    """Flips if the lists' jobs (``MovedKeys.list_costs``) or the writer's (``FileSetVersion.costs``) are dropped, or
    mixed into the moved keys' stage: each is its own stage, and the pass's figures are over all four."""
    listed = JobCost(0.125, 0.2, MemoryMeasure.FOOTPRINT_HIGH_WATER, 100, 116)
    walked = JobCost(0.25, 0.3, MemoryMeasure.FOOTPRINT_HIGH_WATER, 100, 100)
    wrote = JobCost(0.5, 0.6, MemoryMeasure.FOOTPRINT_HIGH_WATER, 100, 400)
    moved = MovedKeys(tables={}, segment=None, list_costs=(listed, listed))
    costs = CutUpdateCosts.of(moved, [], [(Stage.MOVED_KEYS, walked)], 0, write_costs=[wrote])
    assert costs.delta_list_cost == StageCosts(jobs=2, cpu_seconds=0.25, largest_added_bytes=16, memory_not_measured=0)
    assert costs.moved_keys_cost == StageCosts(jobs=1, cpu_seconds=0.25, largest_added_bytes=0, memory_not_measured=0)
    assert costs.write_cost == StageCosts(jobs=1, cpu_seconds=0.5, largest_added_bytes=300, memory_not_measured=0)
    assert costs.jobs == 4 and costs.cpu_seconds == 1.0 and costs.largest_added_bytes == 300
    assert list(costs.stages) == [Stage.DELTA_LIST, Stage.MOVED_KEYS, Stage.MOVED_ROWS, Stage.WRITE]


class _Raising:
    """a pool whose job raised in its worker, its cost on the error as 3tears sends it."""

    def __init__(self, cost: JobCost) -> None:
        self.cost = cost

    async def run(self, job: Any, *args: Any, **kwargs: Any) -> JobResult:
        raise with_job_cost(ValueError("the job failed"), self.cost)


async def test_a_job_that_raised_keeps_its_cost_and_a_job_of_no_stage_is_refused() -> None:
    """Flips if a job that raised loses the cost 3tears put on its error, or a job no stage names runs uncounted."""
    cost = JobCost(0.125, 0.2, MemoryMeasure.RESIDENT_HIGH_WATER, 1_000, 5_000)
    measured = MeasuringPool(_Raising(cost))
    with pytest.raises(ValueError, match="the job failed"):
        await measured.run(moved_keys_job, "root", ())
    assert measured.jobs == ((Stage.MOVED_KEYS, cost),)
    with pytest.raises(LookupError, match="not a stage's job"):
        await measured.run(night_pass_job)
    assert len(measured.jobs) == 1, "a refused job ran"
