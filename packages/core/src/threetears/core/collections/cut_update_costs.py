"""What the making of one files update cost, counted: the counters a change-cost test asserts and a replayed
night logs.

Why: an update is cheap only if it is shown to be, against the size of
the change and the fastest measured. Per update this says rows read, parts read, values compared, delta files read,
delta list blocks read, files, bytes and rows written, L3 requests (which must be 0: a file set that follows a copy is made from the delta files' keys and the copy by key),
what each stage's worker jobs cost, and the tables that waited and that cannot advance by their keys, each by reason
(for a metric to expose; no metric is exported here).

**What each job cost, and where it is measured.** Nothing here measures anything: every figure is 3tears', measured
in the worker process around the job (``process_workers.JobCost``, on ``JobResult.cost``, or on the error a job
raised, ``job_cost(error)``), and only read here. Per job:

- CPU seconds: the user and system CPU the worker process spent while the job ran, every thread of it
  (``time.process_time`` in the worker). Not the wall: a busy host, the queue and the pipe do not move it.
- Added memory: the job's peak memory less its memory at its start (``JobCost.added_bytes``), the high-water mark
  reset as the job starts, so a reused worker never reports an earlier job's peak. On Linux it is resident memory
  (``VmHWM``): every page the job touched for the first time in the worker counts, the copy's mapped part files among
  them, so a whole part or a whole table read shows as its bytes; the kernel maps a mapped file's pages in runs around
  each one read, so even a keyed read of a few keys touches most of a part of about 1 MB (measured: 1.1 MB for a
  1,046,524-byte part). On macOS it is the process's physical footprint
  (its own dirty and compressed memory): a mapped file's clean pages are not in it, a copy made of them is.
- Not measured: where the platform gives no per-job peak (a sandbox that refuses the reset, an inline job), 3tears
  says ``MemoryMeasure.NOT_MEASURED`` and the bytes are None. Here such a job is counted
  (:attr:`StageCosts.memory_not_measured`) and left out of the largest figure, never added as 0: a stage none of
  whose jobs was measured has :attr:`StageCosts.largest_added_bytes` None.
- Allocated memory: the bytes the job allocated at its peak, counted by the allocators (``JobCost.allocated_bytes``:
  Arrow's pool for the job and ``tracemalloc``'s peak), the same for the same job every run: what a change-cost test
  bounds a stage's memory by (``threetears.core.testing.change_costs``). Only from a pool made with
  ``trace_allocations=True`` (a test's); None for a stage none of whose jobs traced it.

**Per stage** (:class:`StageCosts`; the names are the modules that run their jobs). Every worker job a pass runs is
in exactly one stage (``test_cut_updates``, the pool's own job count against the stages' sum):

- ``delta_list``: reading the durable delta lists for the range each table moved over: 3tears ``delta_list_position``
  (where a full's token stands in its table's list: one to three jobs a table) and ``delta_file_ranges_at`` (the
  range's records, by the cut's list position: one job a table read). They run on the pod's list workers (3tears
  ``ProcessWorkers``) and 3tears hands their costs back on the answers (``DeltaListAt.costs``,
  ``DeltaListRange.costs``), kept on :attr:`~threetears.core.collections.moved_keys.MovedKeys.list_costs`. Its own stage, not
  the moved keys': its jobs run on another pool, there are several a pass where the walk is one, and each reads a few
  list blocks by name; in one figure a slow list read and a slow walk could not be told apart. Its numbers cover
  opening and parsing those blocks; the log's tail past the list is read by the serving process and is in no stage.
- ``moved_keys``: walking each range's delta files for their keys (``moved_keys_job``): one job a pass. Its numbers
  cover reading the files' key columns, sorting the distinct keys by cut, and writing them to the job's result. With
  the pass's shared walks (``moved_keys.RangeWalks``) it is still one job a set's read (``walked_keys_job``): the walk
  of the ranges no set of the pass walked yet, none when every range was, and the set's keys sorted by cut.
- ``moved_rows``: fetching the copy's rows of those keys (``moved_rows.cut_rows_job``, over 3tears ``keyed_reads_job``):
  one job a cut read. Its numbers cover reading each table's rule from the version (its columns file's footer), the
  keyed read in the copy's mapped parts and writing the rows taken to the job's result.
- ``write``: writing the update file (3tears ``FileSetWriter.write_version``, its one job on the writer's own workers),
  its cost from the record it answers (``FileSetVersion.costs``). Its numbers cover encoding the rows it is lent (the
  keyed read's result, mapped), writing the file and its gzip, and any bundle or full the set's tiering fills in the
  same job. No job when nothing is written.

Each stage says its jobs, the CPU seconds summed over them, the largest added memory of any one of them, and how many
reported their memory as not measured. **Per pass** (:class:`CutUpdateCosts`): the same four, summed (CPU, jobs, not
measured) or the largest (added memory), over every stage.

**Use**::

    async with making(pool) as made:
        moved = await moved_keys(made.pool, reader, sources, start, upto, root, list_workers=..., asks=...)
        rows = await moved_rows(made.pool, moved, spec, copy)
        record = await writer.write_version(spec, version, upserts, deletes, ...)
    costs = made.costs(moved, [rows], write_costs=record.costs)
    costs.assert_no_l3()

Nothing is held between updates: each ``making`` block is its own tally.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from threetears.core.request_timing import RequestTimings, timing_requests
from threetears.core.collections.moved_keys import (
    JobPool,
    KeysVerdict,
    MovedKeys,
    WaitReason,
    moved_keys_job,
    walked_keys_job,
)
from threetears.core.collections.moved_rows import MovedRows, cut_rows_job
from threetears.core.frozen_state import EMPTY, frozen
from threetears.core.process_workers import JobCost, job_cost
from threetears.core.shared_arrow import JobResult
from threetears.observe import get_logger

__all__ = [
    "L3ReadWhileMakingError",
    "Making",
    "MeasuringPool",
    "Stage",
    "StageCosts",
    "CutUpdateCosts",
    "making",
]

log = get_logger(__name__)


class L3ReadWhileMakingError(AssertionError):
    """L3 was read while a file set's update was made: it is made from the delta files' keys and the copy by key alone."""


class Stage(StrEnum):
    """a stage of making an update, by the name of the module that runs its jobs."""

    #: read the durable delta lists for each table's range (3tears ``delta_list``: ``delta_list_position``,
    #: ``delta_file_ranges_at``), on the list workers; its costs from their answers
    DELTA_LIST = "delta_list"
    #: find the keys that moved: the delta files read for their keys (``moved_keys``)
    MOVED_KEYS = "moved_keys"
    #: fetch the copy's rows of them, by key (``moved_rows``)
    MOVED_ROWS = "moved_rows"
    #: write the update file (3tears ``FileSetWriter.write_version``), on the writer's workers; its cost from the
    #: record it answers (``FileSetVersion.costs``)
    WRITE = "write"


#: each worker job on the update's pool, by the stage that runs it: a job not named here is refused
#: (:meth:`MeasuringPool.run`), so a new job on the update path says which stage it is
_JOB_STAGES: Final[Mapping[Callable[..., Any], Stage]] = frozen(
    (
        (moved_keys_job, Stage.MOVED_KEYS),
        (walked_keys_job, Stage.MOVED_KEYS),
        (cut_rows_job, Stage.MOVED_ROWS),
    )
)


@dataclass(frozen=True, slots=True)
class StageCosts:
    """what one stage's worker jobs cost, as 3tears measured each in its worker (the module docstring says how).

    :ivar jobs: worker jobs run, returned or raised
    :ivar cpu_seconds: the CPU seconds the workers spent in them, summed
    :ivar largest_added_bytes: the most memory any one of them added at its peak (``JobCost.added_bytes``), over the
        jobs whose memory was measured; None when none was (never 0 for "not measured")
    :ivar memory_not_measured: jobs whose memory 3tears reported as not measured (``MemoryMeasure.NOT_MEASURED``):
        counted here, left out of :attr:`largest_added_bytes`
    :ivar largest_allocated_bytes: the most bytes any one of them allocated at its peak (``JobCost.allocated_bytes``),
        over the jobs whose worker traced allocations; None when none did
    """

    jobs: int = 0
    cpu_seconds: float = 0.0
    largest_added_bytes: int | None = None
    memory_not_measured: int = 0
    largest_allocated_bytes: int | None = None

    @classmethod
    def of(cls, costs: Sequence[JobCost]) -> StageCosts:
        """a stage's costs from its jobs'.

        :param costs: each job's cost
        :ptype costs: Sequence[JobCost]
        :return: the stage's
        :rtype: StageCosts
        """
        added = [cost.added_bytes for cost in costs if cost.added_bytes is not None]
        allocated = [cost.allocated_bytes for cost in costs if cost.allocated_bytes is not None]
        return cls(
            jobs=len(costs),
            cpu_seconds=sum(cost.cpu_seconds for cost in costs),
            largest_added_bytes=max(added) if added else None,
            memory_not_measured=len(costs) - len(added),
            largest_allocated_bytes=max(allocated) if allocated else None,
        )


class MeasuringPool:
    """a worker pool (``moved_keys.JobPool``) that keeps each job's cost as 3tears measured it in the worker
    (``JobResult.cost``; ``job_cost(error)`` for a job that raised), by its stage; kept on this one update's pool,
    which is made per update (:func:`making`) and dropped after.

    :param pool: the pod's worker pool
    :ptype pool: JobPool
    """

    def __init__(self, pool: JobPool) -> None:
        self._pool = pool
        #: replaced whole as a job ends (a tuple, never changed in place)
        self._jobs: tuple[tuple[Stage, JobCost], ...] = ()
        #: the bytes of the tables this update's jobs were handed (``tables=``): each one written by the serving
        #: process into a hand-off. Rows already in shared memory are lent instead (0 here)
        self._handed = 0

    @property
    def bytes_handed(self) -> int:
        """the bytes of the tables handed to this update's jobs (each copied by the serving process into a hand-off).

        :return: the bytes
        :rtype: int
        """
        return self._handed

    @property
    def jobs(self) -> tuple[tuple[Stage, JobCost], ...]:
        """each job's stage and cost, in the order they ended.

        :return: the costs
        :rtype: tuple[tuple[Stage, JobCost], ...]
        """
        return self._jobs

    async def run(
        self,
        job: Callable[..., Any],
        *args: Any,
        read: bool | str = True,
        result_pieces: int | None = None,
        tables: Mapping[str, Any] | None = None,
        result_grow_to: int | None = None,
    ) -> JobResult:
        """``job(context, *args)`` in a worker, as the pool runs it; its cost kept by its stage.

        :param job: the job, a module function
        :ptype job: Callable[..., Any]
        :param args: its arguments after the context
        :ptype args: Any
        :param read: the copy version it maps; False for none
        :ptype read: bool | str
        :param result_pieces: its result written in pieces of at most this many bytes
        :ptype result_pieces: int | None
        :param tables: tables handed to it, as the pool hands them; None for none
        :ptype tables: Mapping[str, Any] | None
        :param result_grow_to: the most one piece may grow to, as the pool takes it; None for no growth
        :ptype result_grow_to: int | None
        :return: its value and result, as the pool answered them
        :rtype: JobResult
        :raises LookupError: when the job is not a stage's of the update (``_JOB_STAGES``), before it runs
        """
        stage = _JOB_STAGES.get(job)
        if stage is None:
            raise LookupError(f"{job.__module__}.{job.__qualname__} is not a stage's job of a files update")
        if tables:
            self._handed += sum(int(getattr(table, "nbytes", 0)) for table in tables.values())
        try:
            answered = await self._pool.run(
                job, *args, read=read, result_pieces=result_pieces, tables=tables, result_grow_to=result_grow_to
            )
        except Exception as error:  # prawduct:allow prawduct/broad-except -- re-raised as itself; its cost kept first
            cost = job_cost(error)
            if cost is not None:
                self._jobs = (*self._jobs, (stage, cost))
            raise
        self._jobs = (*self._jobs, (stage, answered.cost))
        return answered


def _stage(jobs: Sequence[tuple[Stage, JobCost]], stage: Stage) -> StageCosts:
    """one stage's costs from the update's jobs."""
    return StageCosts.of([cost for of, cost in jobs if of is stage])


@dataclass(frozen=True, slots=True)
class CutUpdateCosts:
    """what one files update cost.

    :ivar rows_read: rows read: the delta files' key rows and the copy's rows taken
    :ivar parts_read: the copy's part files mapped
    :ivar values_compared: key values compared finding the rows (the binary searches and a locator's)
    :ivar delta_files_read: the writer's delta files read
    :ivar files_written: files written
    :ivar bytes_written: their bytes
    :ivar l3_requests: L3 requests sent while it was made (must be 0; ``request_timing.RequestTimings.round_trips``)
    :ivar moved_keys_cost: what walking the ranges' delta files for the moved keys cost in the workers
        (:class:`StageCosts`; the lists' reads are :attr:`delta_list_cost`)
    :ivar moved_rows_cost: what fetching the copy's rows of them cost in the workers
    :ivar list_blocks_read: the durable delta lists' blocks opened reading the ranges (3tears
        ``DeltaListRange.blocks_read``; the one-time search of a full's token for its list place is not counted:
        3tears' ``delta_list_position`` does not say its reads)
    :ivar rows_written: rows the files written carry: upserts and delete markers (``moved_rows.MovedRows.emitted``)
    :ivar waiting: the tables whose range stopped short of the copy this pass, by why (``MovedTable.stopped_why``:
        ``unconfirmed``, ``file_unread``, or a passing reason of the list's such as ``record_missing``): each advanced
        to its stop, the rest read next pass. Counted for a metric to expose; empty when none waited
    :ivar cannot_advance: the tables this pass cannot advance by their keys, by typed reason
        (``moved_rows.CannotAdvanceReason``: ``MovedTable.reason`` for keys unknown, such as ``list_gap`` or
        ``file_unread``; the refusal's ``KeyedRefusal``, such as ``part_not_in_key_order``, for a keyed read the copy
        refused; ``prefix_unsayable`` for a cleared prefix the file-set key cannot say), never by a reason's text:
        nothing written for them and nothing in their place. Counted for a metric to expose; empty when none
    :ivar prefixes_written: key prefixes the version written clears (``moved_rows.MovedRows.prefixes_cleared``: each
        prefix once, the empty prefix of a reset one); their bytes are in :attr:`bytes_written` (3tears writes them as
        one small stream per table and shape: 525 bytes for one scope's prefix, plain and gzip, at night size)
    :ivar bytes_handed: the bytes the serving process copied into hand-offs for the jobs (``tables=``). The keys are
        lent from the moved keys' result, so 0 (measured: a pass reading three tables handed their keys' bytes, one
        hand-off a table, before ``keyed_reads_job``)
    :ivar clears_every_cut: cleared prefixes naming a locator value whose scope neither the file nor the range's keys
        say (``MovedTable.clears_unplaced``: a clear with no row of the locator value in the range, whose writer named no
        scope, ``delete_prefixes(delta_scope=)``), filed to every cut as a prefix
        naming no scope is, for a metric to expose: each writes a small clear into every scope cut and the unscoped
        cut. A clear whose writer named its scope is filed into that scope's cut alone and never counted here
        (2026-12-03)
    :ivar delta_list_cost: what reading the durable delta lists for the ranges cost in the list workers (3tears
        ``DeltaListAt.costs`` and ``DeltaListRange.costs``: :attr:`MovedKeys.list_costs`)
    :ivar write_cost: what writing the update file cost in the writer's worker (3tears ``FileSetVersion.costs``); no
        job when nothing was written
    """

    rows_read: int
    parts_read: int
    values_compared: int
    delta_files_read: int
    files_written: int
    bytes_written: int
    l3_requests: int
    moved_keys_cost: StageCosts = StageCosts()
    moved_rows_cost: StageCosts = StageCosts()
    list_blocks_read: int = 0
    rows_written: int = 0
    waiting: Mapping[str, int] = EMPTY
    cannot_advance: Mapping[str, int] = EMPTY
    prefixes_written: int = 0
    bytes_handed: int = 0
    clears_every_cut: int = 0
    delta_list_cost: StageCosts = StageCosts()
    write_cost: StageCosts = StageCosts()

    @property
    def stages(self) -> Mapping[Stage, StageCosts]:
        """each stage's costs, in the order a pass runs them.

        :return: stage -> its costs
        :rtype: Mapping[Stage, StageCosts]
        """
        return frozen(
            (
                (Stage.DELTA_LIST, self.delta_list_cost),
                (Stage.MOVED_KEYS, self.moved_keys_cost),
                (Stage.MOVED_ROWS, self.moved_rows_cost),
                (Stage.WRITE, self.write_cost),
            )
        )

    @property
    def jobs(self) -> int:
        """worker jobs the pass ran, every stage's.

        :return: the jobs
        :rtype: int
        """
        return sum(stage.jobs for stage in self.stages.values())

    @property
    def cpu_seconds(self) -> float:
        """the CPU seconds the workers spent in the pass's jobs, every stage's, summed.

        :return: the seconds
        :rtype: float
        """
        return sum(stage.cpu_seconds for stage in self.stages.values())

    @property
    def largest_added_bytes(self) -> int | None:
        """the most memory any one of the pass's jobs added at its peak, over the jobs whose memory was measured; None
        when none was.

        :return: the bytes
        :rtype: int | None
        """
        added = [stage.largest_added_bytes for stage in self.stages.values() if stage.largest_added_bytes is not None]
        return max(added) if added else None

    @property
    def memory_not_measured(self) -> int:
        """the pass's jobs whose memory 3tears reported as not measured.

        :return: the jobs
        :rtype: int
        """
        return sum(stage.memory_not_measured for stage in self.stages.values())

    @classmethod
    def of(
        cls,
        moved: MovedKeys,
        rows: Sequence[MovedRows],
        jobs: Sequence[tuple[Stage, JobCost]],
        l3_requests: int,
        *,
        files_written: int = 0,
        bytes_written: int = 0,
        rows_written: int = 0,
        prefixes_written: int = 0,
        bytes_handed: int = 0,
        write_costs: Sequence[JobCost] = (),
    ) -> CutUpdateCosts:
        """the costs from the stages' own counts.

        :param moved: the moved keys read
        :ptype moved: MovedKeys
        :param rows: each cut's rows looked up
        :ptype rows: Sequence[MovedRows]
        :param jobs: the worker jobs' stages and costs (:attr:`MeasuringPool.jobs`)
        :ptype jobs: Sequence[tuple[Stage, JobCost]]
        :param l3_requests: L3 requests sent while it was made
        :ptype l3_requests: int
        :param files_written: files written
        :ptype files_written: int
        :param bytes_written: their bytes
        :ptype bytes_written: int
        :param rows_written: the rows they carry, upserts and delete markers
        :ptype rows_written: int
        :param prefixes_written: the key prefixes they clear
        :ptype prefixes_written: int
        :param bytes_handed: the bytes of the tables handed to the jobs
        :ptype bytes_handed: int
        :param write_costs: the writer's jobs' costs (``FileSetVersion.costs``); none when nothing was written
        :ptype write_costs: Sequence[JobCost]
        :return: the costs
        :rtype: CutUpdateCosts
        """
        located = sum(table.counts.located for cut in rows for table in cut.tables.values())
        return cls(
            rows_read=moved.key_rows_read + sum(cut.taken for cut in rows),
            parts_read=sum(cut.parts_mapped for cut in rows),
            values_compared=sum(cut.compared for cut in rows) + located,
            delta_files_read=moved.files_read,
            files_written=files_written,
            bytes_written=bytes_written,
            l3_requests=l3_requests,
            moved_keys_cost=_stage(jobs, Stage.MOVED_KEYS),
            moved_rows_cost=_stage(jobs, Stage.MOVED_ROWS),
            list_blocks_read=moved.list_blocks_read,
            rows_written=rows_written,
            waiting=_waiting(moved),
            cannot_advance=_cannot_advance(moved, rows),
            prefixes_written=prefixes_written,
            bytes_handed=bytes_handed,
            clears_every_cut=sum(table.clears_unplaced for table in moved.tables.values()),
            delta_list_cost=StageCosts.of(moved.list_costs),
            write_cost=StageCosts.of(write_costs),
        )

    def assert_no_l3(self) -> None:
        """refuse an update made with any L3 request.

        :return: nothing
        :rtype: None
        :raises L3ReadWhileMakingError: when one was sent
        """
        if self.l3_requests:
            raise L3ReadWhileMakingError(
                f"{self.l3_requests} L3 request(s) while a files update was made: it is made from the "
                "delta files' keys and the copy by key alone"
            )


def _waiting(moved: MovedKeys) -> Mapping[str, int]:
    """the tables whose range stopped short, by why: a row a table, at most the set's tables."""
    counted: Counter[WaitReason] = Counter(
        table.stopped_why for table in moved.tables.values() if table.stopped_why is not None
    )
    return frozen(sorted((reason.value, count) for reason, count in counted.items()))


def _cannot_advance(moved: MovedKeys, rows: Sequence[MovedRows]) -> Mapping[str, int]:
    """the tables that cannot advance by their keys, by typed reason: keys unknown by the moved keys' own
    (``MovedTable.reason``), a known table's by the rows' (``CutTableRows.reason``: the refusal's type, or a prefix the
    key cannot say). Never by a reason's text (a refusal's message names a part, a writer's answer its detail)."""
    counted: Counter[str] = Counter(table.reason.value for table in moved.tables.values() if table.reason is not None)
    for cut in rows:
        for table in cut.tables.values():
            if table.reason is not None and table.moved.verdict is KeysVerdict.KNOWN:
                counted[table.reason.value] += 1
    return frozen(sorted(counted.items()))


@dataclass(frozen=True, slots=True)
class Making:
    """one update being made: the pool its stages run on, and the L3 requests sent meanwhile.

    :ivar pool: the measured pool, for the stages
    :ivar requests: the L3 requests this task sends while the block runs (``request_timing.timing_requests``: every
        request ``NatsProxyL3Backend`` sends, each attempt)
    """

    pool: MeasuringPool
    requests: RequestTimings

    def costs(
        self,
        moved: MovedKeys,
        rows: Sequence[MovedRows],
        *,
        files_written: int = 0,
        bytes_written: int = 0,
        rows_written: int = 0,
        prefixes_written: int = 0,
        write_costs: Sequence[JobCost] = (),
    ) -> CutUpdateCosts:
        """what the update cost so far.

        :param moved: the moved keys read
        :ptype moved: MovedKeys
        :param rows: each cut's rows looked up
        :ptype rows: Sequence[MovedRows]
        :param files_written: files written
        :ptype files_written: int
        :param bytes_written: their bytes
        :ptype bytes_written: int
        :param rows_written: the rows they carry, upserts and delete markers
        :ptype rows_written: int
        :param prefixes_written: the key prefixes they clear
        :ptype prefixes_written: int
        :param write_costs: the writer's jobs' costs (``FileSetVersion.costs`` of the version written); none when
            nothing was written
        :ptype write_costs: Sequence[JobCost]
        :return: the costs
        :rtype: CutUpdateCosts
        """
        return CutUpdateCosts.of(
            moved,
            rows,
            self.pool.jobs,
            self.requests.round_trips,
            files_written=files_written,
            bytes_written=bytes_written,
            rows_written=rows_written,
            prefixes_written=prefixes_written,
            bytes_handed=self.pool.bytes_handed,
            write_costs=write_costs,
        )


@asynccontextmanager
async def making(pool: JobPool) -> AsyncIterator[Making]:
    """one update's tally: a measured pool for its stages, and the L3 requests this task sends meanwhile.

    :param pool: the pod's worker pool
    :ptype pool: JobPool
    :return: the update being made
    :rtype: AsyncIterator[Making]
    """
    with timing_requests() as requests:
        yield Making(pool=MeasuringPool(pool), requests=requests)
