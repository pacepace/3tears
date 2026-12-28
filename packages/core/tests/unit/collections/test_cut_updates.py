"""One cut's next file from what moved (``cut_updates``), through the real stages: the pipeline's delta files and
durable lists on a volume (``test_moved_keys``' log, folded by 3tears' own list writer), the copy at night size
(``test_moved_rows``' 1,000,000 rows over 51 scope parts, each in key order and saying so), a real worker pool,
3tears' real file-set writer in its own worker, and the claim a lease over an in-memory bucket (``FakeKvBucket``)
shared by two "pods". Ported from the reports product's ``tests/pod/test_update_files.py`` with the same assertions
at the same night size.

The contract, counted, never timed: a 5-key change writes one file whose rows are the change's and whose bytes are a
few hundred times below the cut's whole file; reads stay what the reading stages assert; no L3 statement in any
process (``threetears.core.testing.l3_tripwire``: every L3 door fails loudly in this process, the pool's worker and
the writer's); applying the file to the cut's previous rows (3tears' own merge) gives exactly the copy's new rows,
deletes included; two passes in a row start where the listing says, write nothing twice, and a pass covering two
commits writes one file; two callers of one cut: one writes, the other reads nothing; nothing moved, a table that
cannot be advanced by its keys: nothing written, and the answer says why; a table whose record the log does not hold
yet waits; the waits and the tables that cannot advance are counted by reason. A prefix clear is written, and applies
exactly, in every shape the reports product meets.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, cast

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as pa_ipc
import pytest
from prometheus_client import REGISTRY
from threetears.core.collections.cut_claims import (
    AdvanceNotListedError,
    CutClaims,
    CutKey,
    CutOutcome,
    CutStanding,
    NoFile,
    Outcome,
    Recorded,
    cut_lease_key,
    reaches,
    standing_of,
)
from threetears.core.collections.landed_cuts import LandedCuts
from threetears.core.collections.epoch_change import RESET_REASON, ChangedRow, EpochChange, EpochWalk
from threetears.core.collections.file_set_files import (
    VersionOvertakenError,
    file_set_dir,
    read_live_merged,
    read_live_positions,
)
from threetears.core.collections.file_sets import (
    FileSetPositions,
    FileSetSpec,
    FileSetTable,
    FileSetVersion,
    FileSetWriter,
)
from threetears.core.collections.moved_keys import STOPPED_FILE_UNREAD, FileAsk, RangeWalks, UnknownReason
from threetears.core.collections.moved_rows import RowsReason
from threetears.core.coordination import KVLease
from threetears.core.collections.cut_update_costs import CutUpdateCosts, StageCosts
from threetears.core.process_workers import ProcessWorkers
from threetears.core import shared_arrow
from threetears.core.shared_arrow import JobContext, Parts, SharedArrowPool, SharedArrowStore
from threetears.core.testing.change_costs import (
    allocated_bound,
    assert_costs_the_change,
    calibrated,
    calibrated_in,
    night_load,
)
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.core.testing.l3_tripwire import install, tripwires, uses
from threetears.nats.kv import KvBucketLike

from threetears.core.collections.shared_copy import KeyedRefusal, ruled_schema
from threetears.core.collections import cut_updates as _cut_updates
from threetears.core.collections import delta_list as _delta_list
from threetears.core.collections.delta_list import (
    RecordedPosition,
    append_delta_list_job,
    begin_delta_list_job,
    delta_list_entries,
    delta_list_head_job,
    delta_list_position,
)
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationReader, EpochGenerationSource
from threetears.epoch import generation as epoch_generation
from packages.core.tests.copy_workers_support import as_the_pool
from threetears.core.collections.cut_updates import (
    SET_POSITION_PREFIX,
    CannotAdvanceKind,
    ComputedTables,
    FullBelowSetError,
    CutUpdate,
    CutWrite,
    SetUpdate,
    UpdatePass,
    VersionChoice,
    VersionChoices,
    Wrote,
    set_position_key,
    update_cut,
    update_cuts,
    update_set,
    write_cut_update,
)
from threetears.core.collections.failed_cuts import FAILED_CUT_PREFIX
from threetears.core.collections.volume_fulls import FullTable, publish_full_manifest

from threetears.nats.change_log import ChangeLogState

from packages.core.tests.unit.collections.moved_keys_world import (
    INCARNATION,
    RESULTS_TABLE,
    SCOPE_COLUMN,
    SCOPES,
    SHARED,
    UNSCOPED,
    MovedLog,
    NamedAsks,
    results_commit,
    written_file,
)
from packages.core.tests.unit.collections.moved_rows_world import (
    LSF_TABLE,
    NightCopy,
    PART_RULES,
    RACES_TABLE,
    RESULTS_SCHEMA,
    SCHEMAS,
    SET_TABLES,
    SOURCES,
    key_ordered,
    lsf_delta,
    copy_columns,
    races_delta,
    races_part,
    results_delta,
    results_part,
    search_bound,
)

from .test_moved_rows import night_parts

__all__ = ["night_parts"]

_T0: Final = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)
#: the set every cut here is of
_SET: Final = "items"
#: the 5 VA rows that move: row ``n`` of the night is the ``n % 51``-th scope's
_VA: Final = SCOPES.index("VA")
_MOVED_GEO: Final = tuple(_VA + len(SCOPES) * n for n in (3, 70, 500, 9_000, 19_000))
_S07_GEO: Final = 7 * len(SCOPES) + SCOPES.index("S07")
#: the pools a pass runs jobs on: the reading stages', the lists' and the writer's
_POOL: Final = "cut-updates-test"
_LISTS: Final = "cut-updates-lists"
_WRITER: Final = "cut-updates-writer"


@pytest.fixture
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """the file every L3 use is written to; L3 rigged to fail in this process for the test."""
    written = str(tmp_path / "l3-used.log")
    for owner, name, replacement in tripwires(written):
        monkeypatch.setattr(owner, name, replacement)
    return written


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=4 << 30)


@pytest.fixture
async def pool(store: SharedArrowStore, record: str) -> AsyncIterator[SharedArrowPool]:
    """one worker process over the copy's store, L3 rigged to fail in it from its start, tracing what each job
    allocates (``JobCost.allocated_bytes``: the change costs' memory figure)."""
    made = SharedArrowPool(
        store,
        workers=1,
        private_bytes=1 << 30,
        name=_POOL,
        initializer=install,
        initargs=(record,),
        trace_allocations=True,
        preload=(
            "threetears.core.collections.moved_keys",
            "threetears.core.collections.moved_rows",
            "threetears.core.collections.cut_update_costs",
        ),
    )
    yield made
    await made.close()


@pytest.fixture
async def lists() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name=_LISTS)
    yield made
    await made.close()


@pytest.fixture
async def writing(record: str) -> AsyncIterator[ProcessWorkers]:
    """the file-set writer's one worker process, L3 rigged to fail in it too (the rig is the worker's first job: it
    holds for the process's life), tracing what each job allocates (the change costs' memory figure)."""
    made = ProcessWorkers(workers=1, name=_WRITER, trace_allocations=True)
    await made.run(install, record)
    yield made
    await made.close()


@pytest.fixture
async def setting_up() -> AsyncIterator[ProcessWorkers]:
    """a writer's worker for a test's set-up writes alone (the cut's whole first file at night size), so the measured
    writer's worker never held a whole part before the change it writes."""
    made = ProcessWorkers(workers=1, name="cut-updates-setup")
    yield made
    await made.close()


@pytest.fixture
def copy(store: SharedArrowStore, night_parts: dict[str, pa.Table]) -> NightCopy:
    return NightCopy(store, night_parts)


class _CountingWriter(FileSetWriter):
    """3tears' writer, every read and write of the listing counted: what a caller that did nothing must show as 0."""

    def __init__(self, root: Path, *, workers: ProcessWorkers, handoff: SharedArrowStore) -> None:
        super().__init__(root, workers=workers, handoff=handoff)
        self.calls = 0
        #: the cut's live records read (``live``) alone: what a set's pass asking choices must read once a cut
        self.lives = 0

    async def live_positions(self, set_name: str, cut: str) -> FileSetPositions | None:
        self.calls += 1
        return await super().live_positions(set_name, cut)

    async def live(self, set_name: str, cut: str, *, with_times: bool = False) -> Mapping[str, Any] | None:
        self.calls += 1
        self.lives += 1
        return await super().live(set_name, cut, with_times=with_times)

    async def write_version(self, *args: Any, **kwargs: Any) -> FileSetVersion:
        self.calls += 1
        return await super().write_version(*args, **kwargs)


class _Volume:
    """the shared volume: the pipeline's delta files and lists, and the cuts' files under ``.file-sets``; the epoch
    log; the leases bucket every pod shares."""

    def __init__(
        self,
        root: Path,
        log: MovedLog,
        bucket: FakeKvBucket,
        store: SharedArrowStore,
        writing: ProcessWorkers,
        start: Mapping[str, str],
    ) -> None:
        self.root = root
        self.log = log
        #: each source table's position the cut's first file reaches
        self.start = start
        self.bucket = bucket
        self.store = store
        self.writing = writing
        self.written = 0

    def writer(self) -> _CountingWriter:
        return _CountingWriter(self.root, workers=self.writing, handoff=self.store)

    def lease(self, pod: str) -> KVLease:
        return KVLease(None, bucket=cast(KvBucketLike, self.bucket), pod_id=pod, expire_entries=True)

    def commit(self, table: str, delta: Any, *, gap: bool = False) -> str:
        """a pipeline commit: its delta file, its epoch record, and the writer's fold into the durable lists (the
        commit listed as a gap with ``gap``: the writer was down past the log's retention)."""
        self.written += 1
        token = self.log.commit(table, written_file(self.root, delta, f"u{self.written}"))
        self.log.fold(self.root, list(SOURCES), gap=int(token.rpartition(":")[2]) if gap else None)
        return token


async def _bucket() -> FakeKvBucket:
    return await FakeNatsClient().kv_bucket(name="leases")


def _spec(cut: str, **tiering: Any) -> FileSetSpec:
    """a cut of the set as its files are written: each table's columns typed as the copy types them (the caller's
    definition, here ``test_moved_rows``' tables)."""
    tables = {
        table: FileSetTable(
            schema=pa.schema([SCHEMAS[table].field(column) for column in columns]), key=key, kind="newest"
        )
        for table, (columns, key) in SET_TABLES.items()
    }
    return FileSetSpec(set_name=_SET, cut=cut, tables=tables, **tiering)


def _cut_rows(spec: FileSetSpec, part: pa.Table) -> pa.Table:
    """a cut's results rows as the file-set table declares them."""
    schema = spec.tables[RESULTS_TABLE].schema
    return part.select(schema.names).cast(schema)


async def _full(writer: FileSetWriter, spec: FileSetSpec, part: pa.Table, reached: Mapping[str, str]) -> FileSetVersion:
    """the cut's first file, as the cold start leaves it: its results rows, the other tables empty, reaching the
    cut's position."""
    return await writer.write_full(spec, 0, {RESULTS_TABLE: _cut_rows(spec, part)}, data_time=_T0, reached=reached)


def _at(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    version: str | None = None,
    asks: NamedAsks | None = None,
) -> UpdatePass:
    """a pass to the log's head, over the copy at ``version`` (its first by default); ``asks`` the writer's side of a
    named ask (none was to be asked, by default)."""
    return UpdatePass(
        pool=pool,
        reader=volume.log,
        delta_root=volume.root,
        list_workers=lists,
        asks=cast(FileAsk, NamedAsks() if asks is None else asks),
        sources=tuple(SOURCES.values()),
        copy=copy.at(version),
        wanted=dict.fromkeys(SOURCES, volume.log.head()),
        data_time=_T0 + timedelta(minutes=volume.log.seq),
    )


def _moved_bytes(part: pa.Table, geo: Sequence[int]) -> int:
    """the change's own bytes: its rows as the copy's part holds them (every column), the rows the keyed read takes."""
    return int(part.filter(pc.is_in(part["geo_id"], pa.array(geo, pa.int64()))).nbytes)


def whole_part_read_job(context: JobContext) -> int:
    """the failure the change costs' memory bound exists for: the cut's whole part, handed to the job mapped, read
    into memory (every row of every column taken, as a keyed read that took the whole part would).

    :param context: the job's context, the part handed as ``part``
    :ptype context: JobContext
    :return: the bytes taken
    :rtype: int
    """
    assert context.tables is not None
    part = context.tables.tables["part"]
    return int(part.take(pa.array(np.arange(part.num_rows))).nbytes)


def _bytes_of(record: FileSetVersion) -> int:
    return sum(int(entry["bytes"]) + int(entry.get("gzip_bytes", 0)) for entry in record.written)


def _tables_in(path: Path) -> dict[str, pa.Table]:
    """a file's tables as a reader reads it (SDK ``catchUp.ts``): plain IPC streams laid end to end, each naming its
    table in its schema's metadata."""
    with pa.memory_map(str(path)) as source:
        whole = source.read_buffer()
    reader = pa.BufferReader(whole)
    tables: dict[str, pa.Table] = {}
    while reader.tell() < whole.size:
        rows = pa_ipc.open_stream(reader).read_all()
        tables[(rows.schema.metadata or {})[b"table"].decode()] = rows
    return tables


def _keys(rows: pa.Table) -> list[tuple[str, int]]:
    return sorted(zip(rows[SCOPE_COLUMN].to_pylist(), rows["geo_id"].to_pylist(), strict=True))


def _files(volume: _Volume, cut: str, kind: str) -> list[Path]:
    directory = file_set_dir(volume.root, _SET, cut) / kind
    return sorted(directory.glob("*.arrow")) if directory.is_dir() else []


@pytest.fixture
async def volume(tmp_path: Path, store: SharedArrowStore, writing: ProcessWorkers) -> AsyncIterator[_Volume]:
    """a light log: one record a source table before the cut's position (no night load: the night-size cost tests
    have their own)."""
    log = MovedLog()
    # each table's record before the cut's position: a full records its token alone (no list place)
    start = {table: log.add(table, rows=[ChangedRow(ids=["x"])]) for table in SOURCES}
    yield _Volume(tmp_path / "delta", log, await _bucket(), store, writing, start)


# -- the change's cost at night size ---------------------------------------------------------------------------------


async def _warmed(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    writing: ProcessWorkers,
    store: SharedArrowStore,
    copy: NightCopy,
    version: str,
    unscoped: pa.Table,
    root: Path,
) -> None:
    """every stage run once in its (one) worker by a pass over the unscoped cut, whose part holds 10 rows: a one-key
    change and a cleared prefix, on a log and a volume of its own under ``root``, its first file of the 10 rows; not
    counted.

    Why: a worker's first run of a stage's code adds memory that is the code's and not the data's; the writer's too.
    Warmed on 10 rows, a stage that loaded or built a whole part or table would leave at most 10 rows' memory to
    reuse, so the change's figure still shows such a load in full."""
    log = MovedLog()
    log.commit(RESULTS_TABLE, written_file(root, results_delta([(UNSCOPED, 0)]), "w0"))
    log.fold(root, list(SOURCES))
    start = {table: log.at(log.head()) if table == RESULTS_TABLE else log.head() for table in SOURCES}
    volume = _Volume(root, log, await _bucket(), store, writing, start)
    spec = _spec(UNSCOPED)
    writer = volume.writer()
    await _full(writer, spec, unscoped, start)
    volume.commit(RESULTS_TABLE, results_delta([(UNSCOPED, 1)], clears=[{SCOPE_COLUMN: UNSCOPED}]))
    done = await update_cut(volume.lease("warm"), writer, _at(pool, lists, volume, copy, version), spec)
    assert done.write is not None and done.write.wrote is Wrote.WRITTEN, "the warm-up wrote its version"


@pytest.fixture
def night(tmp_path: Path) -> tuple[MovedLog, Path]:
    """the epoch log with the night's million-row load committed, on the volume and in the durable lists: set up off
    the event loop (a sync fixture)."""
    root = tmp_path / "night"
    log = MovedLog()
    log.commit(RESULTS_TABLE, written_file(root, night_load(RESULTS_TABLE), "v0-night"))
    log.fold(root, list(SOURCES))
    return log, root


async def test_a_five_key_change_at_night_size_writes_one_file_the_changes_size_and_reads_no_l3(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    writing: ProcessWorkers,
    setting_up: ProcessWorkers,
    store: SharedArrowStore,
    copy: NightCopy,
    record: str,
    night_parts: dict[str, pa.Table],
    night: tuple[MovedLog, Path],
    tmp_path: Path,
) -> None:
    """Flips if writing the cut's update grows with the night or the cut and not the change: a 5-row move in VA
    against 1,000,000 rows (52 parts in the copy, the night's load in the log) must write one file of 5 rows, its bytes
    far below the cut's whole file, read what the earlier stages assert, and send no L3 statement anywhere."""
    log, root = night
    spec = _spec("VA")
    start = {table: log.at(log.head()) if table == RESULTS_TABLE else log.head() for table in SOURCES}
    volume = _Volume(root, log, await _bucket(), store, writing, start)
    writer = volume.writer()
    whole = await _full(FileSetWriter(root, workers=setting_up, handoff=store), spec, night_parts["VA"], start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", geo) for geo in _MOVED_GEO]))
    at = _at(pool, lists, volume, copy)
    with copy.store.lease(at.copy.version):
        await _warmed(pool, lists, writing, store, copy, at.copy.version, night_parts[UNSCOPED], tmp_path / "warm")
        done = await update_cut(volume.lease("pod-a"), writer, at, spec)
    yardstick = await calibrated(pool)
    written_yardstick = await calibrated_in(writing)
    assert done.outcome.outcome is Outcome.ADVANCED and done.write is not None
    write = done.write
    costs = write.costs
    change = _moved_bytes(night_parts["VA"], _MOVED_GEO)
    print(  # noqa: T201
        f"5 keys at night size: {costs}; written {write.version and write.version.written}; "
        f"the cut's whole file: {whole.written}; the yardstick: {yardstick}; the writer's yardstick: "
        f"{written_yardstick}; the change's bytes: {change}"
    )
    assert write.wrote is Wrote.WRITTEN and write.version is not None
    assert uses(record) == [], "an L3 door was touched in this process, the pool's worker or the writer's"
    assert costs.l3_requests == 0
    costs.assert_no_l3()
    # measured 2026-12-02 in the reports product (macOS, one worker each, 1,000,000 rows in the copy, VA's cut 19,608
    # rows): files_written=1 (the delta: no bundle, no full), rows_written=5, bytes_written=1,490, against 1,082,044
    # for the cut's whole file: 726 times smaller. rows_read=10 (5 key rows, 5 taken), parts_read=1,
    # values_compared=152, delta_files_read=1, list_blocks_read=4, bytes_handed=0
    assert costs.files_written == 1, "the delta alone: no bundle, no full"
    assert costs.rows_written == 5
    assert costs.bytes_written <= 4 << 10, "a 5-row delta (the plain file and its gzip) is a few KiB"
    assert costs.bytes_written * 500 < _bytes_of(whole), "a whole-cut write is hundreds of times this (726 measured)"
    assert costs.delta_files_read == 1, "the commit in range, not the night's load"
    assert costs.list_blocks_read == len(SOURCES)
    assert costs.rows_read == 5 + 5 and costs.parts_read == 1
    assert costs.values_compared <= search_bound(5, night_parts["VA"].num_rows, 2)
    assert costs.moved_keys_cost.jobs == 1 and costs.moved_rows_cost.jobs == 1 and costs.write_cost.jobs == 1
    assert costs.delta_list_cost.jobs == 3 + len(SOURCES), "a search for each token-only cut place, a range a table"
    assert costs.bytes_handed == 0, "the keys are lent where the moved keys' job wrote them, never copied"
    assert_costs_the_change(costs, yardstick, change, night_parts["VA"].nbytes, writer=written_yardstick)
    # the file says what it covers: from the listing's positions to the ones the keys reached
    assert read_live_positions(root, spec.set_name, "VA") == FileSetPositions(start=start, reached=write.reached)
    assert write.reached is not None and write.reached[RESULTS_TABLE] == log.at(log.head())


async def test_one_scopes_part_cleared_and_200_rows_written_back_at_night_size_costs_the_rows_and_the_prefix(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    writing: ProcessWorkers,
    setting_up: ProcessWorkers,
    store: SharedArrowStore,
    copy: NightCopy,
    record: str,
    night_parts: dict[str, pa.Table],
    night: tuple[MovedLog, Path],
    tmp_path: Path,
) -> None:
    """Flips if a prefix clear costs more than its change: VA's part of the results table cleared and 200 rows
    written back, against 1,000,000 rows, must write one marked delta of the 200 rows and the one prefix, its bytes
    far below the cut's whole file, read the commit's 200 key rows and the copy's 200 rows from VA's part alone, and
    send no L3 statement anywhere."""
    log, root = night
    spec = _spec("VA")
    start = {table: log.at(log.head()) if table == RESULTS_TABLE else log.head() for table in SOURCES}
    volume = _Volume(root, log, await _bucket(), store, writing, start)
    writer = volume.writer()
    va = night_parts["VA"]
    whole = await _full(FileSetWriter(root, workers=setting_up, handoff=store), spec, va, start)
    back = va["geo_id"].to_numpy()[:200].tolist()
    rewritten = _rewritten(va, back, [], amount=-1)
    newer = copy.publish(
        {RESULTS_TABLE: Parts(copy_columns(RESULTS_TABLE), {**night_parts, "VA": rewritten})},
        base=copy.version,
    )
    volume.commit(RESULTS_TABLE, results_delta([("VA", geo) for geo in back], clears=[{SCOPE_COLUMN: "VA"}]))
    at = _at(pool, lists, volume, copy, newer)
    with copy.store.lease(newer):
        await _warmed(pool, lists, writing, store, copy, newer, night_parts[UNSCOPED], tmp_path / "warm")
        done = await update_cut(volume.lease("pod-a"), writer, at, spec)
    yardstick = await calibrated(pool)
    written_yardstick = await calibrated_in(writing)
    assert done.outcome.outcome is Outcome.ADVANCED and done.write is not None
    write = done.write
    costs = write.costs
    change = _moved_bytes(rewritten, back)
    print(  # noqa: T201
        f"a scope's part cleared, 200 rows back, at night size: {costs}; written "
        f"{write.version and write.version.written}; the cut's whole file: {whole.written}; the yardstick: "
        f"{yardstick}; the writer's yardstick: {written_yardstick}; the change's bytes: {change}"
    )
    assert write.wrote is Wrote.WRITTEN and write.version is not None
    assert [entry["kind"] for entry in write.version.written] == ["md"], "the marked delta alone: no bundle, no full"
    assert uses(record) == [], "an L3 door was touched in this process, the pool's worker or the writer's"
    assert costs.l3_requests == 0
    costs.assert_no_l3()
    # measured 2026-12-02 in the reports product: files_written=1 (``md``), rows_written=200, prefixes_written=1,
    # bytes_written=12,592, the cut's whole file 1,083,140 (86 times this); rows_read=400, parts_read=1
    assert costs.files_written == 1 and costs.rows_written == 200 and costs.prefixes_written == 1
    assert costs.bytes_written <= 13 << 10, "the 200 rows' 12,067 bytes and the prefix's 525 (measured), and no more"
    assert costs.bytes_written * 50 < _bytes_of(whole), "a whole-cut write is tens of times this (86 measured)"
    assert costs.delta_files_read == 1, "the commit in range, not the night's load"
    assert costs.list_blocks_read == len(SOURCES)
    assert costs.rows_read == 200 + 200 and costs.parts_read == 1, "the commit's key rows and VA's rows alone"
    assert costs.values_compared <= search_bound(200, va.num_rows, 2)
    assert costs.moved_keys_cost.jobs == 1 and costs.moved_rows_cost.jobs == 1 and costs.write_cost.jobs == 1
    assert costs.delta_list_cost.jobs == 3 + len(SOURCES), "a search for each token-only cut place, a range a table"
    assert costs.bytes_handed == 0, "the keys are lent where the moved keys' job wrote them, never copied"
    assert_costs_the_change(costs, yardstick, change, va.nbytes, writer=written_yardstick)
    assert write.reached is not None and write.reached[RESULTS_TABLE] == log.at(log.head())


async def test_a_whole_part_read_into_memory_is_far_past_a_five_row_change_s_memory_bound(
    pool: SharedArrowPool, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if the change costs' memory bound could pass the failure it exists for: a reading stage that reads the
    cut's whole part (VA's, 1,046,524 bytes) into memory, where the change is 5 rows, allocates several times the
    5-row bound, and the change costs refuse it as a stage's cost."""
    part = night_parts["VA"]
    change = _moved_bytes(part, _MOVED_GEO)
    await pool.run(whole_part_read_job, read=False, tables={"part": part})
    read = await pool.run(whole_part_read_job, read=False, tables={"part": part})
    yardstick = await calibrated(pool)
    allocated = read.cost.allocated_bytes
    bound = allocated_bound(change)
    print(f"a whole part read into memory: {read.cost}; the part: {part.nbytes}; the 5-row bound: {bound}")  # noqa: T201
    assert read.value == part.nbytes
    assert allocated is not None and allocated >= part.nbytes, "the copy itself is in the figure"
    # measured 2026-12-03 (macOS): 1,208,695 bytes allocated (the part's columns taken, and the rows' numbers, 156,864
    # bytes), against the 5-row bound of 200,896: 6.0 times it. The macOS footprint added 0 for
    # it in this warm worker (memory it already held, reused): the reason the bound is on what a job allocates
    assert allocated > 5 * bound, (allocated, bound)
    whole = StageCosts.of([read.cost])
    costs = CutUpdateCosts(
        rows_read=0,
        parts_read=1,
        values_compared=0,
        delta_files_read=0,
        files_written=0,
        bytes_written=0,
        l3_requests=0,
        moved_keys_cost=whole,
        moved_rows_cost=whole,
    )
    with pytest.raises(AssertionError, match="largest_allocated_bytes"):
        assert_costs_the_change(costs, yardstick, change, part.nbytes)


async def test_a_pass_moving_three_tables_is_two_jobs_and_hands_no_byte(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a pass's jobs grow with the tables that moved (one keyed read a table, a second job for a trim), or the
    serving process copies the keys it hands a read: VA's results, newest-rows and locator-keyed (trimmed) tables
    moved in one pass are the moved keys' job and one keyed read, 0 bytes handed, one file."""
    spec = _spec("VA")
    writer = volume.writer()
    await _full(writer, spec, night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", geo) for geo in _MOVED_GEO]))
    volume.commit(LSF_TABLE, lsf_delta([("VA", 2, "VA-S")]))
    volume.commit(RACES_TABLE, races_delta([("VA-G", "VA")]))
    at = _at(pool, lists, volume, copy)
    with copy.store.lease(at.copy.version):
        done = await update_cut(volume.lease("pod-a"), writer, at, spec)
    write = _written(done)
    assert done.write is not None
    costs = done.write.costs
    print(f"three tables in one pass: {costs}")  # noqa: T201
    assert costs.moved_keys_cost.jobs + costs.moved_rows_cost.jobs == 2, "the moved keys' job and one keyed read"
    assert costs.bytes_handed == 0, "the keys are lent, never copied by the serving process"
    assert costs.files_written == 1 and [entry["kind"] for entry in write.written] == ["d"]
    assert costs.rows_written == 5 + 1 + 1
    assert costs.l3_requests == 0


def _jobs_run(pools: Sequence[str]) -> int:
    """the worker jobs the named pools have ended, by the pools' own count: 3tears' ``threetears_worker_jobs``
    metric, which each pool counts once a job, returned or raised."""
    ended = 0.0
    for metric in REGISTRY.collect():
        if metric.name == "threetears_worker_jobs":
            ended += sum(
                sample.value
                for sample in metric.samples
                if sample.name == "threetears_worker_jobs_total" and sample.labels.get("pool") in pools
            )
    return int(ended)


async def test_every_worker_job_a_pass_runs_is_counted_in_exactly_one_stage(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a job of the pass is left out of its costs or counted twice: the jobs the pass's three pools ran, by
    their own count, equal the stages' jobs summed, and each stage ran some."""
    spec = _spec("VA")
    writer = volume.writer()
    await _full(writer, spec, night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", geo) for geo in _MOVED_GEO]))
    volume.commit(LSF_TABLE, lsf_delta([("VA", 2, "VA-S")]))
    volume.commit(RACES_TABLE, races_delta([("VA-G", "VA")]))
    at = _at(pool, lists, volume, copy)
    pools = (_POOL, _LISTS, _WRITER)
    before = _jobs_run(pools)
    with copy.store.lease(at.copy.version):
        done = await update_cut(volume.lease("pod-a"), writer, at, spec)
    ran = _jobs_run(pools) - before
    assert done.write is not None and done.write.wrote is Wrote.WRITTEN
    costs = done.write.costs
    print(f"jobs run {ran}; by stage {dict(costs.stages)}")  # noqa: T201
    assert ran == costs.jobs, "a job the pools ran is not in any stage, or is in two"
    assert all(stage.jobs for stage in costs.stages.values()), costs.stages
    assert costs.write_cost.jobs == 1 and costs.moved_keys_cost.jobs == 1 and costs.moved_rows_cost.jobs == 1


# -- what the reader gets --------------------------------------------------------------------------------------------


async def test_applying_the_file_to_the_cuts_rows_gives_the_copys_new_rows_deletes_included(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if the file a reader applies does not take the cut's rows to the copy's: a row changed, one gone and one
    new, applied by 3tears' own merge, must give exactly VA's rows in the newer copy."""
    va = night_parts["VA"]
    changed, gone, new = _MOVED_GEO[:3], _MOVED_GEO[3:], 1_000_000_000 + _VA
    kept = va.filter(pc.invert(pc.is_in(va["geo_id"], pa.array(gone, pa.int64()))))
    amount = pc.if_else(pc.is_in(kept["geo_id"], pa.array(changed, pa.int64())), -1, kept["amount"])
    kept = kept.set_column(kept.schema.get_field_index("amount"), "amount", amount)
    added = va.slice(0, 1).set_column(1, "geo_id", pa.array([new], pa.int64()))
    newer_va = key_ordered(pa.concat_tables([kept, added]), PART_RULES[RESULTS_TABLE].key)
    newer = copy.publish(
        {RESULTS_TABLE: Parts(copy_columns(RESULTS_TABLE), {"VA": newer_va})},
        base=copy.version,
    )
    # a full rebuilt by merge at this version, so the reader's apply is 3tears' own and its answer a file to read
    spec = _spec("VA", full_share=1e-9)
    writer = volume.writer()
    await _full(writer, spec, va, volume.start)
    # the gone rows deleted by the change: a key it wrote that the copy past it does not hold is refused, never a delete
    volume.commit(
        RESULTS_TABLE, results_commit([("VA", geo) for geo in (*changed, new)], deletes=[("VA", geo) for geo in gone])
    )
    at = _at(pool, lists, volume, copy, newer)
    with copy.store.lease(newer):
        done = await update_cut(volume.lease("pod-a"), writer, at, spec)
    assert done.write is not None and done.write.wrote is Wrote.WRITTEN and done.write.version is not None
    entries = {entry["kind"]: entry for entry in done.write.version.written}
    assert set(entries) == {"d", "full"}
    directory = file_set_dir(volume.root, spec.set_name, "VA")
    delta = await asyncio.to_thread(_tables_in, directory / entries["d"]["name"])
    assert set(delta) == {RESULTS_TABLE}, "only the table that changed, as the format says"
    marked = delta[RESULTS_TABLE].filter(delta[RESULTS_TABLE]["_deleted"])
    assert _keys(marked) == sorted(("VA", geo) for geo in gone)
    upserted = delta[RESULTS_TABLE].filter(pc.invert(delta[RESULTS_TABLE]["_deleted"]))
    assert _keys(upserted) == sorted(("VA", geo) for geo in (*changed, new))
    applied = (await asyncio.to_thread(_tables_in, directory / entries["full"]["name"]))[RESULTS_TABLE]
    expected = _cut_rows(spec, newer_va)
    assert applied.sort_by([(SCOPE_COLUMN, "ascending"), ("geo_id", "ascending")]).equals(
        expected.sort_by([(SCOPE_COLUMN, "ascending"), ("geo_id", "ascending")]).combine_chunks()
    )


# -- passes in a row -------------------------------------------------------------------------------------------------


async def test_two_passes_start_where_the_listing_says_write_nothing_twice_and_one_file_covers_two_commits(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a pass starts from anywhere but the listing, reads a commit an earlier pass wrote, writes a file per
    commit, or writes when its listing already reaches the copy."""
    spec = _spec("VA")
    writer = volume.writer()
    await _full(writer, spec, night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("VA", _MOVED_GEO[1])]))
    with copy.store.lease(copy.version):
        first = await update_cut(volume.lease("pod-a"), writer, _at(pool, lists, volume, copy), spec)
        # two commits after it: one key moved, one key deleted that the copy does not hold (a delete)
        volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[2])]))
        volume.commit(RESULTS_TABLE, results_commit([], deletes=[("VA", 1_000_000_007)]))
        # a fresh writer and lease, as another pod: nothing carried over in memory
        second = await update_cut(volume.lease("pod-b"), volume.writer(), _at(pool, lists, volume, copy), spec)
        third = await update_cut(volume.lease("pod-a"), writer, _at(pool, lists, volume, copy), spec)
    assert first.write is not None and second.write is not None
    assert first.write.wrote is second.write.wrote is Wrote.WRITTEN
    assert first.write.version is not None and second.write.version is not None
    assert (first.write.version.version, second.write.version.version) == (1, 2)
    assert second.write.start == first.write.reached, "the second pass did not start where the first's listing says"
    assert second.write.costs.delta_files_read == 2, "the two new commits alone: the first pass's was read again"
    assert second.write.costs.files_written == 1, "two commits, one file"
    assert second.write.costs.rows_written == 2
    assert third.outcome.outcome is Outcome.CURRENT and third.write is None, "a pass over a current cut did work"
    assert len(_files(volume, "VA", "d")) == 2


# -- the claim -------------------------------------------------------------------------------------------------------


async def test_of_two_callers_for_one_cut_one_writes_and_the_other_reads_nothing(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if both callers of one cut write, or the one without the claim reads its listing, the delta files or the
    copy: it answers "held elsewhere" with nothing read and nothing written."""
    spec = _spec("VA")
    await _full(volume.writer(), spec, night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", geo) for geo in _MOVED_GEO]))
    a, b = volume.writer(), volume.writer()
    at = _at(pool, lists, volume, copy)
    with copy.store.lease(copy.version):
        one, two = await _together(
            update_cut(volume.lease("pod-a"), a, at, spec), update_cut(volume.lease("pod-b"), b, at, spec)
        )
    (made, made_by), (skipped, skipped_by) = sorted(
        ((one, a), (two, b)), key=lambda pair: pair[0].outcome.outcome is Outcome.HELD_ELSEWHERE
    )
    assert made.outcome.outcome is Outcome.ADVANCED and made.write is not None and made.write.wrote is Wrote.WRITTEN
    assert skipped.outcome.outcome is Outcome.HELD_ELSEWHERE and skipped.write is None
    assert skipped_by.calls == 0, "the caller without the claim read the listing or wrote"
    assert made_by.calls > 0
    assert len(_files(volume, "VA", "d")) == 1


class _OvertakenWriter(_CountingWriter):
    """the writer of a replica whose claim was taken over mid-version: just before its own write, the first writer
    (its lease lost, its work not cancelled yet) lists the very version this one is about to write, at its own copy's
    positions. Run once."""

    def __init__(self, volume: _Volume, first: Callable[[], Awaitable[CutWrite]]) -> None:
        super().__init__(volume.root, workers=volume.writing, handoff=volume.store)
        self.first = first
        self.firsts: list[CutWrite] = []

    async def write_version(self, *args: Any, **kwargs: Any) -> FileSetVersion:
        if not self.firsts:
            self.firsts.append(await self.first())
        return await super().write_version(*args, **kwargs)


@pytest.mark.parametrize("first_ahead", [True, False], ids=["first-past-this-copy", "first-behind-this-copy"])
async def test_a_delta_another_replica_listed_at_the_same_version_is_taken_over_only_at_or_past_this_copy(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    night_parts: dict[str, pa.Table],
    first_ahead: bool,
) -> None:
    """Flips if a delta's claim cannot tell another replica's listing of the very version it wrote from a failed
    advance (``cut_claims.ListedAt``, as a full's takeover does): two replicas write one cut's next delta at one
    version, the first (its claim taken over mid-version) listing it first at its own copy's positions, so the
    second's write is answered the first's record. Listed at or past the second's copy, the cut is current, taken over,
    no error; listed behind it, the second's delta is never taken for the first's: the claim fails, and the listing
    stays the first's positions and the first's file, never the second's rows under the first's listing."""
    spec = _spec("VA")
    await _full(volume.writer(), spec, night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    behind = _at(pool, lists, volume, copy)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    second_at = _at(pool, lists, volume, copy)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[2])]))
    first_at = _at(pool, lists, volume, copy) if first_ahead else behind
    standing = standing_of(await volume.writer().live_positions(spec.set_name, spec.cut))

    async def first() -> CutWrite:
        return await write_cut_update(first_at, volume.writer(), spec, standing)

    second = _OvertakenWriter(volume, first)
    with copy.store.lease(copy.version):
        done = await update_cut(volume.lease("pod-b"), second, second_at, spec)
    (listed_first,) = second.firsts
    assert listed_first.wrote is Wrote.WRITTEN and listed_first.version is not None
    assert listed_first.reached is not None and done.write is not None and done.write.version is not None
    assert done.write.version.version == listed_first.version.version == 1, "the two writes were not of one version"
    assert done.write.version.already_existed, "the second write was not answered the first's record"
    listing = await volume.writer().live_positions(spec.set_name, spec.cut)
    assert listing is not None and listing.reached is not None
    assert dict(listing.reached) == dict(listed_first.reached), "the listing is not the first's"
    assert len(_files(volume, "VA", "d")) == 1, "the second replica's rows were written beside the first's listing"
    if first_ahead:
        assert done.outcome.outcome is Outcome.CURRENT, f"taken over answered {done.outcome.outcome}: {done.error!r}"
        assert done.error is None
        assert isinstance(done.outcome.standing, Recorded)
        assert dict(done.outcome.standing.reached) == dict(listed_first.reached)
    else:
        assert done.outcome.outcome is Outcome.FAILED, "a listing behind this copy was taken for this replica's delta"


async def _together(*calls: Any) -> list[CutUpdate]:
    """two callers at once, as two pods that saw the same change."""
    return list(await asyncio.gather(*calls))


async def test_several_cuts_are_written_in_one_pass(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a pass over several cuts writes one and not the others, or one cut's rows into another's file."""
    writer = volume.writer()
    for cut in ("VA", "S07"):
        await _full(writer, _spec(cut), night_parts[cut], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    with copy.store.lease(copy.version):
        done = await update_cuts(
            volume.lease("pod-a"), writer, _at(pool, lists, volume, copy), [_spec("VA"), _spec("S07")], concurrency=2
        )
    assert [update.outcome.outcome for update in done] == [Outcome.ADVANCED, Outcome.ADVANCED]
    for update, cut, geo in zip(done, ("VA", "S07"), (_MOVED_GEO[0], _S07_GEO), strict=True):
        assert update.write is not None and update.write.costs.rows_written == 1
        (path,) = _files(volume, cut, "d")
        assert _keys((await asyncio.to_thread(_tables_in, path))[RESULTS_TABLE]) == [(cut, geo)]


async def test_the_claims_lease_prefix_is_the_callers(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if the claim's lease key ignores the caller's prefix (a product's claims would collide with another
    lease's key in a shared bucket, or move off the key they always were): a cut held under the caller's prefix is
    held elsewhere for a caller with that prefix, and free for one with the default."""
    spec = _spec("VA")
    await _full(volume.writer(), spec, night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    holder = volume.lease("pod-x")
    held = await holder.hold(f"product-cut.{_SET}.VA", ttl=timedelta(seconds=30), renew_every=timedelta(seconds=10))
    at = _at(pool, lists, volume, copy)
    async with held:
        with copy.store.lease(copy.version):
            skipped = await update_cut(volume.lease("pod-a"), volume.writer(), at, spec, key_prefix="product-cut")
            made = await update_cut(volume.lease("pod-b"), volume.writer(), at, spec)
    assert skipped.outcome.outcome is Outcome.HELD_ELSEWHERE and skipped.write is None
    assert made.outcome.outcome is Outcome.ADVANCED


# -- what writes nothing, and says why -------------------------------------------------------------------------------


async def _unchanged(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    version: str | None = None,
    asks: NamedAsks | None = None,
) -> CutUpdate:
    """a pass over VA's cut that must write nothing: its outcome, the listing checked unmoved."""
    spec = _spec("VA")
    writer = volume.writer()
    before = await writer.live_positions(spec.set_name, "VA")
    at = _at(pool, lists, volume, copy, version, asks)
    with copy.store.lease(at.copy.version):
        done = await update_cut(volume.lease("pod-a"), writer, at, spec)
    assert done.outcome.outcome is Outcome.UNCHANGED and done.write is not None
    assert done.write.version is None and done.write.costs.files_written == 0
    assert await writer.live_positions(spec.set_name, "VA") == before, "the listing moved"
    assert _files(volume, "VA", "d") == [], "a file was written"
    return done


async def test_nothing_moved_for_the_cut_writes_nothing_and_says_so(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a pass whose commits moved only another cut writes an empty file or bumps the version."""
    await _full(volume.writer(), _spec("VA"), night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    done = await _unchanged(pool, lists, volume, copy)
    assert done.write is not None and done.write.wrote is Wrote.NOTHING_MOVED
    # the commit's keys were read (it names another cut's): the cost a set's one read removes (``update_set``)
    assert done.write.costs.delta_files_read == 1 and done.write.costs.parts_read == 0


def _cannot_advance_count(metric: str, reason: str) -> float:
    """``metric`` (``moved_keys_unknown_total``, ``moved_rows_cannot_advance_total``) for the results table and
    ``reason`` in this process so far."""
    return REGISTRY.get_sample_value(metric, {"table": RESULTS_TABLE, "reason": reason}) or 0.0


def _passes_count(wrote: str) -> float:
    """``file_set_cut_passes_total`` for ``wrote`` in this process so far."""
    return REGISTRY.get_sample_value("file_set_cut_passes_total", {"wrote": wrote}) or 0.0


async def test_a_table_whose_keys_are_unknown_writes_nothing_of_any_table_and_names_why(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a reset table's cut is rebuilt here, read from the copy, or left out of a version that writes the
    other tables: nothing is written, and the table that cannot advance is named and counted (in the pass's costs,
    and once in ``moved_keys_unknown_total`` and ``file_set_cut_passes_total``)."""
    await _full(volume.writer(), _spec("VA"), night_parts["VA"], volume.start)
    volume.log.add(RESULTS_TABLE, whole_table=True, reason=RESET_REASON)
    volume.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G")]))
    unknown = "moved_keys_unknown_total"
    stuck_before, passes_before = _cannot_advance_count(unknown, "reset"), _passes_count("cannot_advance")
    done = await _unchanged(pool, lists, volume, copy)
    assert _cannot_advance_count(unknown, "reset") - stuck_before == 1
    assert _passes_count("cannot_advance") - passes_before == 1
    assert done.write is not None and done.write.wrote is Wrote.CANNOT_ADVANCE
    (need,) = done.write.cannot_advance
    assert (need.table, need.kind, need.why) == (RESULTS_TABLE, CannotAdvanceKind.KEYS_UNKNOWN, "reset")
    assert need.cut == CutKey(_SET, "VA") and need.upto == volume.log.head()
    assert done.write.costs.parts_read == 0, "the copy was read for a pass that could write nothing"
    assert done.write.costs.cannot_advance == {"reset": 1} and done.write.costs.waiting == {}


async def test_a_table_that_cannot_advance_names_the_record_that_decided_it_in_the_pass_line(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    night_parts: dict[str, pa.Table],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flips if a pass whose table's keys are unknown does not say which record made them so: the deciding record's
    epoch is on the table's result (``CannotAdvance.token``) and in the "nothing written this pass" line. Why (reports
    dev round 1, 2026-12-09): 565 cuts said "keys unknown" and the record behind it (a load's) was found by hand."""
    await _full(volume.writer(), _spec("VA"), night_parts["VA"], volume.start)
    reset = volume.log.add(RESULTS_TABLE, whole_table=True, reason=RESET_REASON)
    volume.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G")]))
    with caplog.at_level(logging.INFO, logger=_cut_updates.__name__):
        done = await _unchanged(pool, lists, volume, copy)
    assert done.write is not None and done.write.wrote is Wrote.CANNOT_ADVANCE
    (need,) = done.write.cannot_advance
    assert need.token == reset
    (line,) = [record for record in caplog.records if record.getMessage() == "file-set cut: nothing written this pass"]
    said = line.__dict__["extra_data"]["cannot_advance"]
    assert said == [f"{RESULTS_TABLE} (keys unknown): reset at record {reset}; held back from {volume.log.head()}"]


async def test_a_table_the_copy_refuses_to_read_by_key_writes_nothing_and_names_it(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a part not marked in key order lets the other tables' rows be written without it."""
    unmarked = copy.publish(
        {
            RESULTS_TABLE: Parts(
                ruled_schema(RESULTS_SCHEMA, PART_RULES[RESULTS_TABLE]),
                {"VA": night_parts["VA"].replace_schema_metadata(None)},
            )
        },
        base=copy.version,
    )
    await _full(volume.writer(), _spec("VA"), night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    volume.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G")]))
    refused = ("moved_rows_cannot_advance_total", "part_not_in_key_order")
    before = _cannot_advance_count(*refused)
    done = await _unchanged(pool, lists, volume, copy, unmarked)
    assert _cannot_advance_count(*refused) - before == 1, "the copy's refusal was not counted once"
    assert done.write is not None and done.write.wrote is Wrote.CANNOT_ADVANCE
    (need,) = done.write.cannot_advance
    assert (
        need.table == RESULTS_TABLE
        and need.kind is CannotAdvanceKind.COPY_REFUSED
        and need.reason is KeyedRefusal.PART_NOT_IN_KEY_ORDER
        and "PartNotInKeyOrderError" in need.why
    )
    assert done.write.costs.cannot_advance == {"part_not_in_key_order": 1}


async def test_a_final_list_reason_writes_nothing_reads_nothing_from_the_copy_and_is_counted(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a range the durable list can never give (a gap) is waited on, read from the copy, written around or
    written whole in its place: the typed answer names it, nothing is written, the copy is not read, and the pass
    counts it by reason."""
    await _full(volume.writer(), _spec("VA"), night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]), gap=True)
    volume.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G")]))
    before = _cannot_advance_count("moved_keys_unknown_total", "list_gap")
    done = await _unchanged(pool, lists, volume, copy)
    assert _cannot_advance_count("moved_keys_unknown_total", "list_gap") - before == 1, "the gap was not counted once"
    assert done.write is not None and done.write.wrote is Wrote.CANNOT_ADVANCE
    (stuck,) = done.write.cannot_advance
    assert (stuck.table, stuck.kind, stuck.why) == (RESULTS_TABLE, CannotAdvanceKind.KEYS_UNKNOWN, "list_gap")
    costs = done.write.costs
    assert costs.parts_read == 0 and costs.values_compared == 0, "the copy was read for a pass that could write nothing"
    assert costs.files_written == 0 and costs.rows_written == 0
    assert costs.cannot_advance == {"list_gap": 1} and costs.waiting == {}


async def test_a_record_the_log_does_not_hold_yet_advances_the_cut_to_the_list_and_the_next_pass_writes_the_rest(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a record the log does not hold yet stops the cut where it stood, makes the table one that cannot
    advance, or is skipped: the first pass writes the keys the list holds before it and reaches the list's last
    position, counted as a wait; once the record is there, the next pass starts from that position and writes the
    rest."""
    spec = _spec("VA")
    writer = volume.writer()
    await _full(writer, spec, night_parts["VA"], volume.start)
    listed = volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    # a commit whose record the log does not hold yet, and one after it
    volume.written += 1
    held = volume.log.commit(RESULTS_TABLE, written_file(volume.root, results_delta([("VA", _MOVED_GEO[1])]), "u-held"))
    volume.log.missing.add(int(held.rpartition(":")[2]))
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[2])]))
    with copy.store.lease(copy.version):
        first = await update_cut(volume.lease("pod-a"), writer, _at(pool, lists, volume, copy), spec)
        volume.log.missing.clear()
        volume.log.fold(volume.root, list(SOURCES))
        second = await update_cut(volume.lease("pod-b"), volume.writer(), _at(pool, lists, volume, copy), spec)
    assert first.write is not None and first.write.wrote is Wrote.WRITTEN
    assert first.write.reached is not None and first.write.reached[RESULTS_TABLE] == volume.log.at(listed)
    assert first.write.costs.rows_written == 1 and first.write.costs.waiting == {"record_missing": 1}
    assert first.write.costs.cannot_advance == {}
    assert second.write is not None and second.write.wrote is Wrote.WRITTEN
    assert second.write.start == first.write.reached, "the second pass did not start where the first reached"
    assert second.write.costs.rows_written == 2 and second.write.costs.waiting == {}
    assert second.write.reached is not None and second.write.reached[RESULTS_TABLE] == volume.log.at(volume.log.head())
    (one, two) = _files(volume, "VA", "d")
    assert {tuple(_keys((await asyncio.to_thread(_tables_in, path))[RESULTS_TABLE])) for path in (one, two)} == {
        (("VA", _MOVED_GEO[0]),),
        (("VA", _MOVED_GEO[1]), ("VA", _MOVED_GEO[2])),
    }


# -- a prefix clear is written ---------------------------------------------------------------------------------------


def _as_files(spec: FileSetSpec, table: str, rows: pa.Table) -> pa.Table:
    """rows as the cut's file-set table declares them."""
    schema = spec.tables[table].schema
    return rows.select(schema.names).cast(schema)


async def _full_of(
    writer: FileSetWriter, spec: FileSetSpec, tables: Mapping[str, pa.Table], reached: Mapping[str, str]
) -> FileSetVersion:
    """the cut's first file holding the given tables' rows (the others empty), as the cold start leaves it."""
    held = {name: _as_files(spec, name, rows) for name, rows in tables.items()}
    return await writer.write_full(spec, 0, held, data_time=_T0, reached=reached)


def _applied(volume: _Volume, spec: FileSetSpec, record: FileSetVersion) -> dict[str, pa.Table]:
    """the cut's rows after the version: the full 3tears rebuilt by its own merge from the previous full and the
    version's delta, clears first, then deletes, then upserts."""
    (full,) = [entry for entry in record.written if entry["kind"] == "full"]
    return _tables_in(file_set_dir(volume.root, spec.set_name, spec.cut) / full["name"])


def _same_rows(applied: pa.Table, expected: pa.Table, key: Sequence[str]) -> bool:
    order = [(column, "ascending") for column in key]
    return bool(applied.sort_by(order).combine_chunks().equals(expected.sort_by(order).combine_chunks()))


def _rewritten(base: pa.Table, kept: Sequence[int], new: Sequence[int], amount: int) -> pa.Table:
    """a scope's results part after a clear of the scope and rows written back: ``kept`` of its geo ids again and
    ``new`` ones, every one with ``amount``, in key order and saying so."""
    scope = base[SCOPE_COLUMN][0].as_py()
    geo = np.asarray([*kept, *new], dtype=np.int64)
    rows = results_part(scope, geo)
    rows = rows.set_column(rows.schema.get_field_index("amount"), "amount", pa.array(np.full(len(geo), amount)))
    return key_ordered(rows, PART_RULES[RESULTS_TABLE].key)


async def _pass(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, version: str, spec: FileSetSpec
) -> CutUpdate:
    with copy.store.lease(version):
        return await update_cut(volume.lease("pod-a"), volume.writer(), _at(pool, lists, volume, copy, version), spec)


def _written(done: CutUpdate) -> FileSetVersion:
    assert done.write is not None and done.write.wrote is Wrote.WRITTEN, done.write
    assert done.write.version is not None
    return done.write.version


async def test_a_prefix_naming_the_cuts_scope_is_written_with_the_rows_under_it_and_applies_to_the_copys_rows(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a commit that cleared VA's part and wrote 200 rows back is not written as that clear and those rows,
    if the clear reaches another scope's cut, or if the version applied by 3tears' own merge is not exactly VA's rows
    in the newer copy: 150 of its rows again with new values and 50 new, every other row of VA's gone."""
    va = night_parts["VA"]
    kept, new = va["geo_id"].to_numpy()[:150].tolist(), [2_000_000_000 + n * len(SCOPES) for n in range(50)]
    newer_va = _rewritten(va, kept, new, amount=-7)
    newer = copy.publish(
        {RESULTS_TABLE: Parts(copy_columns(RESULTS_TABLE), {**night_parts, "VA": newer_va})},
        base=copy.version,
    )
    specs = {cut: _spec(cut, full_share=1e-9) for cut in ("VA", "S07", UNSCOPED)}
    writer = volume.writer()
    for cut, spec in specs.items():
        await _full_of(writer, spec, {RESULTS_TABLE: night_parts[cut]}, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", geo) for geo in (*kept, *new)], clears=[{SCOPE_COLUMN: "VA"}]))
    done = await _pass(pool, lists, volume, copy, newer, specs["VA"])
    record = _written(done)
    assert done.write is not None
    assert done.write.costs.prefixes_written == 1 and done.write.costs.rows_written == 200
    assert [entry["kind"] for entry in record.written] == ["md", "full"], "a delta carrying a clear is listed marked"
    applied = (await asyncio.to_thread(_applied, volume, specs["VA"], record))[RESULTS_TABLE]
    assert _same_rows(applied, _as_files(specs["VA"], RESULTS_TABLE, newer_va), PART_RULES[RESULTS_TABLE].key)
    # another scope's cut and the unscoped cut: the prefix names VA, and no key of theirs moved
    for cut in ("S07", UNSCOPED):
        other = await _pass(pool, lists, volume, copy, newer, specs[cut])
        assert other.outcome.outcome is Outcome.UNCHANGED and other.write is not None
        assert other.write.wrote is Wrote.NOTHING_MOVED and other.write.costs.prefixes_written == 0
        assert _files(volume, cut, "md") == [] and _files(volume, cut, "d") == []


async def test_a_commit_of_two_runs_dropping_the_older_from_the_copy_only_writes_the_newer_and_the_drop(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a commit that wrote two runs of one group into VA and dropped the older from the copy only (the drop
    applies after the commit's rows: the owner's decision of 2026-12-03) gives VA's cut anything but the newer run's
    row and the older run's clear, or the version applied by 3tears' own merge is not exactly VA's rows in the copy
    that dropped it: the night's VA rows and the newer run's."""
    va = night_parts["VA"]
    older, newer_geo = 1_000_000_000 + _VA, 1_000_000_000 + _VA + len(SCOPES)
    added = va.slice(0, 1).set_column(1, "geo_id", pa.array([newer_geo], pa.int64()))
    newer_va = key_ordered(pa.concat_tables([va, added]), PART_RULES[RESULTS_TABLE].key)
    newer = copy.publish(
        {RESULTS_TABLE: Parts(copy_columns(RESULTS_TABLE), {**night_parts, "VA": newer_va})},
        base=copy.version,
    )
    spec = _spec("VA", full_share=1e-9)
    writer = volume.writer()
    await _full_of(writer, spec, {RESULTS_TABLE: va}, volume.start)
    two_runs = results_delta([("VA", older), ("VA", newer_geo)])
    two_runs.copy_clears([{SCOPE_COLUMN: "VA", "geo_id": older}])
    volume.commit(RESULTS_TABLE, two_runs)
    done = await _pass(pool, lists, volume, copy, newer, spec)
    record = _written(done)
    assert done.write is not None
    assert done.write.costs.prefixes_written == 1 and done.write.costs.rows_written == 1, "the drop and the newer row"
    applied = (await asyncio.to_thread(_applied, volume, spec, record))[RESULTS_TABLE]
    assert _same_rows(applied, _as_files(spec, RESULTS_TABLE, newer_va), PART_RULES[RESULTS_TABLE].key)
    assert older not in applied["geo_id"].to_pylist()


async def test_a_prefix_naming_no_scope_reaches_every_scope_cut_and_the_unscoped_and_applies_exactly(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a clear by locator value on a table keyed without its scope (the prefix names no scope) misses a cut
    that holds rows under it, or the version applied by 3tears' merge is not the cut's rows in the newer copy: VA's
    item ``VA-G`` cleared, nothing written back, so no key of the range says its scope; VA's cut loses it, IL's and the
    unscoped cut take the same clear and keep every row they hold, and each pass counts the clear filed every cut."""
    located = {"VA": races_part("VA", ["VA-G", "VA-H"]), "IL": races_part("IL", ["IL-G", "MOVED"])}
    newer_located = {**located, "VA": located["VA"].filter(pc.not_equal(located["VA"]["item_key"], "VA-G"))}
    newer = copy.publish(
        {
            RACES_TABLE: Parts(
                copy_columns(RACES_TABLE),
                {scope: key_ordered(rows, PART_RULES[RACES_TABLE].key) for scope, rows in newer_located.items()},
            )
        },
        base=copy.version,
    )
    specs = {cut: _spec(cut, full_share=1e-9) for cut in ("VA", "IL", UNSCOPED)}
    writer = volume.writer()
    for cut, spec in specs.items():
        await _full_of(writer, spec, {RACES_TABLE: located.get(cut, races_part(cut, []))}, volume.start)
    volume.commit(RACES_TABLE, races_delta([], clears=[{"item_key": "VA-G"}]))
    for cut, spec in specs.items():
        done = await _pass(pool, lists, volume, copy, newer, spec)
        record = _written(done)
        assert done.write is not None and done.write.costs.prefixes_written == 1, cut
        # no key of the item in the range says its scope (nothing written back): filed every cut, and counted
        assert done.write.costs.clears_every_cut == 1, cut
        assert done.write.costs.rows_written == 0 and done.write.costs.parts_read == 0, "a clear read the copy"
        applied = (await asyncio.to_thread(_applied, volume, spec, record))[RACES_TABLE]
        expected = _as_files(spec, RACES_TABLE, newer_located.get(cut, races_part(cut, [])))
        assert _same_rows(applied, expected, PART_RULES[RACES_TABLE].key), cut


def _located_rewritten(amount: int) -> tuple[dict[str, pa.Table], dict[str, pa.Table]]:
    """the copy's locator-keyed parts, and the same after VA's item ``VA-G`` is cleared and written back with
    ``amount`` (its scope's part alone changed)."""
    located = {"VA": races_part("VA", ["VA-G", "VA-H"]), "IL": races_part("IL", ["IL-G", "MOVED"])}
    va = located["VA"]
    again = pc.if_else(pc.equal(va["item_key"], "VA-G"), amount, va["amount"])
    newer = {**located, "VA": va.set_column(va.schema.get_field_index("amount"), "amount", again)}
    return located, newer


def _publish_located(copy: NightCopy, rows: Mapping[str, pa.Table]) -> str:
    return copy.publish(
        {
            RACES_TABLE: Parts(
                copy_columns(RACES_TABLE),
                {scope: key_ordered(part, PART_RULES[RACES_TABLE].key) for scope, part in rows.items()},
            )
        },
        base=copy.version,
    )


async def test_one_items_clear_writes_one_file_in_its_scopes_cut_and_the_other_cuts_read_nothing(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy
) -> None:
    """Flips if a clear by locator value on a locator-keyed table, its item written back in the same commit, writes a
    clear into every scope cut and the unscoped cut, or another cut reads the copy for it: VA's item ``VA-G`` cleared
    and written back is one file, VA's; IL's and the unscoped cut answer nothing moved, having read nothing from the
    copy and written nothing."""
    located, newer_located = _located_rewritten(amount=77)
    newer = _publish_located(copy, newer_located)
    specs = {cut: _spec(cut) for cut in ("VA", "IL", UNSCOPED)}
    writer = volume.writer()
    for cut, spec in specs.items():
        await _full_of(writer, spec, {RACES_TABLE: located.get(cut, races_part(cut, []))}, volume.start)
    volume.commit(RACES_TABLE, races_delta([("VA-G", "VA")], clears=[{"item_key": "VA-G"}]))
    done = {cut: await _pass(pool, lists, volume, copy, newer, spec) for cut, spec in specs.items()}
    va = done["VA"].write
    assert va is not None
    print(f"one item's clear: {va.costs}")  # noqa: T201
    assert va.wrote is Wrote.WRITTEN and va.version is not None
    assert [entry["kind"] for entry in va.version.written] == ["md"]
    assert va.costs.files_written == 1 and va.costs.prefixes_written == 1 and va.costs.rows_written == 1
    assert va.costs.clears_every_cut == 0, "the item's scope was said by its key in the range"
    for cut in ("IL", UNSCOPED):
        other = done[cut]
        assert other.outcome.outcome is Outcome.UNCHANGED and other.write is not None, cut
        assert other.write.wrote is Wrote.NOTHING_MOVED, cut
        costs = other.write.costs
        assert costs.parts_read == 0 and costs.values_compared == 0 and costs.rows_read == 1, cut
        assert costs.files_written == 0 and costs.prefixes_written == 0, cut
        assert _files(volume, cut, "md") == [] and _files(volume, cut, "d") == [], cut
    written = sum(len(_files(volume, cut, kind)) for cut in specs for kind in ("md", "d"))
    assert written == 1, "one item's clear wrote into more than its scope's cut"


async def test_one_items_clear_applies_exactly_in_its_scopes_cut_and_leaves_another_scopes_untouched(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy
) -> None:
    """Flips if the version an item's clear and its row written back make, applied by 3tears' own merge, is not
    exactly VA's locator-keyed rows in the newer copy, or IL's cut (which holds rows of other items) is touched."""
    located, newer_located = _located_rewritten(amount=-5)
    newer = _publish_located(copy, newer_located)
    specs = {cut: _spec(cut, full_share=1e-9) for cut in ("VA", "IL")}
    writer = volume.writer()
    for cut, spec in specs.items():
        await _full_of(writer, spec, {RACES_TABLE: located[cut]}, volume.start)
    before = await writer.live_positions(_SET, "IL")
    fulls = _files(volume, "IL", "full")
    volume.commit(RACES_TABLE, races_delta([("VA-G", "VA")], clears=[{"item_key": "VA-G"}]))
    record = _written(await _pass(pool, lists, volume, copy, newer, specs["VA"]))
    applied = (await asyncio.to_thread(_applied, volume, specs["VA"], record))[RACES_TABLE]
    assert _same_rows(applied, _as_files(specs["VA"], RACES_TABLE, newer_located["VA"]), PART_RULES[RACES_TABLE].key)
    assert applied.filter(pc.equal(applied["item_key"], "VA-G"))["amount"].to_pylist() == [-5]
    other = await _pass(pool, lists, volume, copy, newer, specs["IL"])
    assert other.write is not None and other.write.wrote is Wrote.NOTHING_MOVED
    assert await writer.live_positions(_SET, "IL") == before, "IL's listing moved"
    assert _files(volume, "IL", "full") == fulls and _files(volume, "IL", "md") == [], "IL's files changed"


@pytest.mark.parametrize("clear_first", [True, False], ids=["clear-then-rows", "rows-then-clear"])
async def test_several_commits_in_one_version_apply_in_their_order_whichever_comes_first(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    night_parts: dict[str, pa.Table],
    clear_first: bool,
) -> None:
    """Flips if a pass folding two commits into one version lets a clear erase a later commit's row under it, or keeps
    an earlier commit's row a later clear removed. The version clears before its rows whatever the commits' order; it
    is exact because its rows are the copy's at the position reached, by key."""
    va = night_parts["VA"]
    alone = 3_000_000_000 + _VA
    back = va["geo_id"].to_numpy()[:2].tolist()
    # clear first: [clear VA + 2 rows back, 1 row] -> 3 rows; rows first: [1 row, clear VA + 2 rows back] -> 2 rows
    newer_va = _rewritten(va, back, [alone] if clear_first else [], amount=-3)
    newer = copy.publish(
        {RESULTS_TABLE: Parts(copy_columns(RESULTS_TABLE), {**night_parts, "VA": newer_va})},
        base=copy.version,
    )
    spec = _spec("VA", full_share=1e-9)
    await _full_of(volume.writer(), spec, {RESULTS_TABLE: va}, volume.start)
    cleared = results_delta([("VA", geo) for geo in back], clears=[{SCOPE_COLUMN: "VA"}])
    one = results_delta([("VA", alone)])
    for delta in (cleared, one) if clear_first else (one, cleared):
        volume.commit(RESULTS_TABLE, delta)
    done = await _pass(pool, lists, volume, copy, newer, spec)
    record = _written(done)
    assert done.write is not None and done.write.costs.delta_files_read == 2
    assert done.write.costs.files_written == 2, "one version: its delta and the full rebuilt from it"
    applied = (await asyncio.to_thread(_applied, volume, spec, record))[RESULTS_TABLE]
    assert _same_rows(applied, _as_files(spec, RESULTS_TABLE, newer_va), PART_RULES[RESULTS_TABLE].key)
    assert alone in applied["geo_id"].to_pylist() if clear_first else alone not in applied["geo_id"].to_pylist()


async def test_a_reset_the_empty_prefix_and_its_rows_applies_to_exactly_those_rows_in_every_cut(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a reset written as the empty prefix (every row of the table) then the rows written after it is not
    passed through as the empty prefix to every cut (the file built by hand: ``TableDelta.clears`` does not take the
    empty prefix). VA's cut ends with exactly the 3 rows written back; S07's and the unscoped cut end with none of the
    table."""
    va = night_parts["VA"]
    back = va["geo_id"].to_numpy()[:3].tolist()
    newer_va = _rewritten(va, back, [], amount=-9)
    newer = copy.publish(
        {RESULTS_TABLE: Parts(copy_columns(RESULTS_TABLE), {"VA": newer_va})},
        base=copy.version,
    )
    specs = {cut: _spec(cut, full_share=1e-9) for cut in ("VA", "S07", UNSCOPED)}
    writer = volume.writer()
    for cut, spec in specs.items():
        await _full_of(writer, spec, {RESULTS_TABLE: night_parts[cut]}, volume.start)
    reset = results_delta([("VA", geo) for geo in back])
    # the record a reset writes: the empty prefix (every row of the table) before the rows
    reset.prefixes = ({},)
    volume.commit(RESULTS_TABLE, reset)
    for cut, spec in specs.items():
        done = await _pass(pool, lists, volume, copy, newer, spec)
        record = _written(done)
        assert done.write is not None and done.write.costs.prefixes_written == 1, cut
        applied = (await asyncio.to_thread(_applied, volume, spec, record))[RESULTS_TABLE]
        expected = _as_files(spec, RESULTS_TABLE, newer_va if cut == "VA" else newer_va.slice(0, 0))
        assert _same_rows(applied, expected, PART_RULES[RESULTS_TABLE].key), cut


async def test_a_caller_writing_resets_whole_is_answered_reset_with_the_copy_unread_and_nothing_written(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a caller that asked for resets whole (``VersionChoice(whole_on_reset=True)``: its readers cannot apply
    the empty prefix as a delta) is written the reset as a delta, or has the copy read for the reset's rows (the whole
    table of the cut, which the caller's own full reads once). Answered ``Wrote.RESET`` with the positions the keys
    reached, so the caller's full records them; nothing listed."""
    spec = _spec("VA")
    writer = volume.writer()
    await _full(writer, spec, night_parts["VA"], volume.start)
    reset = results_delta([("VA", geo) for geo in night_parts["VA"]["geo_id"].to_numpy()[:3].tolist()])
    reset.prefixes = ({},)
    volume.commit(RESULTS_TABLE, reset)
    at = _at(pool, lists, volume, copy)
    standing = standing_of(await writer.live_positions(spec.set_name, spec.cut))
    with copy.store.lease(at.copy.version):
        done = await write_cut_update(at, writer, spec, standing, choice=VersionChoice(whole_on_reset=True))
    assert done.wrote is Wrote.RESET
    assert done.version is None and done.costs.parts_read == 0, "the copy was read for a reset written whole"
    assert done.reached is not None and done.reached[RESULTS_TABLE] == volume.log.at(volume.log.head())
    assert _files(volume, "VA", "d") == [] and _files(volume, "VA", "md") == []


async def test_a_callers_version_number_and_time_are_the_ones_written(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a caller's own version number (its data's version, not the listing's next) or its time from the rows
    (asked with the upserts it is lent) is not the version written: a caller whose readers compare a cut's version
    with its data's would read the cut behind for ever."""
    spec = _spec("VA")
    writer = volume.writer()
    await _full(writer, spec, night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    asked: list[tuple[str, ...]] = []
    when = _T0 + timedelta(hours=5)

    async def data_time(upserts: Mapping[str, Any]) -> datetime:
        asked.append(tuple(sorted(upserts)))
        return when

    at = _at(pool, lists, volume, copy)
    standing = standing_of(await writer.live_positions(spec.set_name, spec.cut))
    with copy.store.lease(at.copy.version):
        done = await write_cut_update(at, writer, spec, standing, choice=VersionChoice(version=41, data_time=data_time))
    assert done.wrote is Wrote.WRITTEN and done.version is not None
    assert int(done.version.live["version"]) == 41
    assert asked == [(RESULTS_TABLE,)]
    assert str(done.version.live["data_time"]).startswith(when.strftime("%Y-%m-%dT%H:%M:%S"))


async def test_a_callers_data_version_is_listed_with_its_version_apart_from_its_number(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if the data version a caller read the version's rows at (``VersionChoice.data_version``) is not listed
    with the version, apart from its number, on its delta, its record and ``live.json``: a check holding the cut's
    files to a copy by the data they hold (cobalt dev 2026-12-16: 155 hand-rebuilt cuts numbered 30186-30188 from a
    copy at 30151, judged "files ahead" for good) would have nothing to judge by."""
    spec = _spec("VA")
    writer = volume.writer()
    await _full(writer, spec, night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    at = _at(pool, lists, volume, copy)
    standing = standing_of(await writer.live_positions(spec.set_name, spec.cut))
    with copy.store.lease(at.copy.version):
        done = await write_cut_update(
            at, writer, spec, standing, choice=VersionChoice(version=30186, data_version=30151)
        )
    assert done.wrote is Wrote.WRITTEN and done.version is not None
    assert int(done.version.live["version"]) == 30186
    assert done.version.positions.data_version == 30151
    assert [entry.get("data_version") for entry in done.version.written] == [30151]
    listed = await writer.live_positions(spec.set_name, spec.cut)
    assert listed is not None and (listed.version, listed.data_version) == (30186, 30151)


#: a table the caller computes from the sources (a panel's rows per race): never a source, never read from the copy
_PANEL: Final = "panel"
_PANEL_TABLE: Final = FileSetTable(
    schema=pa.schema([("race", pa.string()), ("n", pa.int64()), ("v", pa.int64())]), key=("race", "n"), kind="newest"
)


def _with_panel(spec: FileSetSpec) -> FileSetSpec:
    return replace(spec, tables={**spec.tables, _PANEL: _PANEL_TABLE})


def _panel(rows: Sequence[tuple[str, int, int]]) -> pa.Table:
    return pa.table(
        {
            "race": [r for r, _n, _v in rows],
            "n": pa.array([n for _r, n, _v in rows], pa.int64()),
            "v": pa.array([v for _r, _n, v in rows], pa.int64()),
        },
        schema=_PANEL_TABLE.schema,
    )


async def test_a_callers_computed_groups_ride_in_the_source_rows_version_each_replaced_whole(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a caller's computed table (``VersionChoice.computed``) is read from the copy, written in a version of
    its own, or merged other than group by group: each recomputed group's prefix is cleared and its new rows written,
    so a group left with no row is gone and a group not recomputed stays as it was. The caller is asked once, with the
    pass's moved keys."""
    spec = _with_panel(_spec("VA"))
    writer = volume.writer()
    held = _panel([("r1", 0, 1), ("r1", 1, 2), ("r2", 0, 3), ("r3", 0, 4)])
    await writer.write_full(
        spec, 0, {RESULTS_TABLE: _cut_rows(spec, night_parts["VA"]), _PANEL: held}, data_time=_T0, reached=volume.start
    )
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    asked: list[tuple[str, ...]] = []

    async def computed(moved: Any) -> ComputedTables:
        asked.append(tuple(sorted(moved.tables)))
        # r1 recomputed to one row, r2 recomputed to none; r3 not recomputed
        return ComputedTables(
            rows={_PANEL: _panel([("r1", 0, 9)])}, cleared={_PANEL: (pa.table({"race": ["r1", "r2"]}),)}
        )

    at = _at(pool, lists, volume, copy)
    standing = standing_of(await writer.live_positions(spec.set_name, spec.cut))
    with copy.store.lease(at.copy.version):
        done = await write_cut_update(at, writer, spec, standing, choice=VersionChoice(computed=computed))
    assert done.wrote is Wrote.WRITTEN and done.version is not None
    assert asked == [tuple(sorted(SOURCES))]
    assert _files(volume, "VA", "md"), "a version clearing a prefix is listed under the marked kind"
    _version, merged = read_live_merged(volume.root, spec.set_name, spec.cut, spec.plans())
    assert merged[_PANEL].select(["race", "n", "v"]).to_pylist() == [
        {"race": "r1", "n": 0, "v": 9},
        {"race": "r3", "n": 0, "v": 4},
    ]


async def test_a_callers_computed_groups_alone_write_a_version_and_a_callers_error_writes_nothing(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a caller whose computed table raises has anything written (it fails the cut, never a version without
    its computed rows), or if computed groups with no source row changed for the cut are not written."""
    spec = _with_panel(_spec("VA"))
    writer = volume.writer()
    await writer.write_full(
        spec, 0, {RESULTS_TABLE: _cut_rows(spec, night_parts["VA"])}, data_time=_T0, reached=volume.start
    )
    # another scope's change moves no source row of VA's cut; the caller's groups alone make the version
    volume.commit(RESULTS_TABLE, results_delta([("S07", 7)]))

    async def groups(moved: Any) -> ComputedTables:
        return ComputedTables(rows={_PANEL: _panel([("r9", 0, 1)])}, cleared={_PANEL: (pa.table({"race": ["r9"]}),)})

    at = _at(pool, lists, volume, copy)
    standing = standing_of(await writer.live_positions(spec.set_name, spec.cut))
    with copy.store.lease(at.copy.version):
        done = await write_cut_update(at, writer, spec, standing, choice=VersionChoice(computed=groups))
    assert done.wrote is Wrote.WRITTEN and done.costs.rows_written == 0, "no source row of the cut moved"
    assert len(_files(volume, "VA", "md")) == 1
    # the caller fails: nothing more is written, the cut stands where it stood
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))

    async def failing(moved: Any) -> ComputedTables:
        raise LookupError("a group's inputs cannot be read by key")

    at = _at(pool, lists, volume, copy)
    standing = standing_of(await writer.live_positions(spec.set_name, spec.cut))
    with copy.store.lease(at.copy.version), pytest.raises(LookupError):
        await write_cut_update(at, writer, spec, standing, choice=VersionChoice(computed=failing))
    assert _files(volume, "VA", "d") == [] and len(_files(volume, "VA", "md")) == 1


async def test_a_prefix_not_a_leading_slice_of_the_key_is_never_applied_and_its_file_is_asked_for(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a prefix that cannot be said exactly in the file-set table's key (``geo_id`` alone, the second column
    of ``(scope_code, geo_id)``, a file 3tears' writer would refuse, made by hand) is widened, narrowed, or skipped:
    the range stops at its record as at any file it cannot read, the file is asked for by name, nothing is written,
    the cut stands, and the copy is not read."""
    await _full(volume.writer(), _spec("VA"), night_parts["VA"], volume.start)
    odd = results_delta([("VA", _MOVED_GEO[0])])
    odd.prefixes = ({"geo_id": str(_MOVED_GEO[1])},)
    volume.commit(RESULTS_TABLE, odd)
    asks = NamedAsks("pending")
    done = await _unchanged(pool, lists, volume, copy, asks=asks)
    assert done.write is not None and done.write.wrote is Wrote.NOTHING_MOVED
    assert done.write.costs.waiting == {STOPPED_FILE_UNREAD: 1}, "the range did not stop at the file"
    assert [table for table, _file, _token in asks.asked] == [RESULTS_TABLE], "the file was not asked for by name"
    assert done.write.costs.prefixes_written == 0 and done.write.costs.rows_written == 0
    assert done.write.costs.parts_read == 0, "the copy was read for a file that was not taken"


async def test_a_prefix_over_a_column_held_as_text_compared_by_value_cannot_advance(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a prefix over a key column the copy holds as text and spells canonically (``CopyAt.casts``) is
    written as the change record spelled it: the reader's rows are the copy's spelling, so the clear could miss them.
    Named, counted, nothing written."""
    await _full(volume.writer(), _spec("VA"), night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])], clears=[{SCOPE_COLUMN: "VA"}]))
    spec = _spec("VA")
    writer = volume.writer()
    at = _at(pool, lists, volume, copy)
    at = replace(at, copy=replace(at.copy, casts={RESULTS_TABLE: {SCOPE_COLUMN: "uuid"}}))
    with copy.store.lease(at.copy.version):
        done = await update_cut(volume.lease("pod-a"), writer, at, spec)
    assert done.outcome.outcome is Outcome.UNCHANGED and done.write is not None
    assert done.write.wrote is Wrote.CANNOT_ADVANCE
    (stuck,) = done.write.cannot_advance
    assert stuck.kind is CannotAdvanceKind.PREFIX_UNSAYABLE and "held as text" in stuck.why
    assert stuck.reason is RowsReason.PREFIX_UNSAYABLE
    assert done.write.costs.cannot_advance == {"prefix_unsayable": 1}
    assert _files(volume, "VA", "md") == [] and _files(volume, "VA", "d") == []


async def test_a_file_the_writer_will_never_rebuild_is_counted_by_its_reason_not_the_writers_answer(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a table whose unread file the writer will never rebuild (answered ``covered``) is counted in
    ``CutUpdateCosts.cannot_advance`` by the free text its reason was carried in (``file_unread: covered``, the
    writer's answer and its detail) rather than by the typed reason, ``file_unread``: the count is by reason, so a
    second answer word, or detail after it, must never make a key of its own. The answer itself is kept typed beside it
    (``MovedTable.answered``) and the text for the log (``CannotAdvance.why``)."""
    await _full(volume.writer(), _spec("VA"), night_parts["VA"], volume.start)
    odd = results_delta([("VA", _MOVED_GEO[0])])
    odd.prefixes = ({"geo_id": str(_MOVED_GEO[1])},)
    volume.commit(RESULTS_TABLE, odd)
    asks = NamedAsks("covered")
    done = await _unchanged(pool, lists, volume, copy, asks=asks)
    assert done.write is not None and done.write.wrote is Wrote.CANNOT_ADVANCE
    (stuck,) = done.write.cannot_advance
    assert stuck.kind is CannotAdvanceKind.KEYS_UNKNOWN and stuck.reason is UnknownReason.FILE_UNREAD
    assert stuck.why == f"{STOPPED_FILE_UNREAD}: covered"
    assert done.write.costs.cannot_advance == {"file_unread": 1}, done.write.costs.cannot_advance


# -- one read per set ------------------------------------------------------------------------------------------------
#
# Real time throughout: the cuts' leases are real 3tears leases over the in-memory bucket, with their real TTL (30 s),
# and a held cut is held by a lease the test takes and lets go itself. No virtual clock runs beside the real worker
# processes, so a slow machine cannot jump a lease's expiry past work still being done.

#: the set's cuts: four scopes, the unscoped cut
_SET_CUTS: Final = ("VA", "S07", "S01", "S02", UNSCOPED)
#: no cut's own spec: every cut of a set's pass is ``_spec(cut)``
_NO_SPECS: Final[Mapping[str, FileSetSpec]] = {}


@pytest.fixture
async def positions() -> FakeKvBucket:
    """the sets' positions' bucket (memory, as the repo's buckets are), one a test."""
    return await FakeNatsClient().kv_bucket(name="file-set-positions")


async def _set_up(volume: _Volume, night_parts: dict[str, pa.Table], cuts: Sequence[str] = _SET_CUTS) -> None:
    """each cut's first file at the volume's start, as the cold start leaves them."""
    writer = volume.writer()
    for cut in cuts:
        await _full(writer, _spec(cut), night_parts[cut], volume.start)


async def _stored(positions: FakeKvBucket) -> dict[str, str] | None:
    """the set's position as its key holds it, its tables' positions only (the failed names and the mark its value may
    carry beside them are read by ``_failed_names``); None when absent."""
    entry = await positions.get_entry(key=set_position_key(_SET, prefix=SET_POSITION_PREFIX))
    if entry is None:
        return None
    fields = (_built("_FAILED_FIELD"), _built("_NAMED_FIELD"))
    return {table: at for table, at in json.loads(entry[0]).items() if table not in fields}


async def _hold_at(positions: FakeKvBucket, position: Mapping[str, str]) -> None:
    await positions.put(
        key=set_position_key(_SET, prefix=SET_POSITION_PREFIX), value=json.dumps(dict(position)).encode()
    )


async def _set_pass(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    pod: str,
    cuts: Sequence[str] = _SET_CUTS,
    *,
    choices: VersionChoices | None = None,
    specs: Mapping[str, FileSetSpec] = _NO_SPECS,
    claims: CutClaims | None = None,
    writer: FileSetWriter | None = None,
    walks: RangeWalks | None = None,
    wanted: Mapping[str, str] | None = None,
) -> SetUpdate:
    """a set's pass over ``cuts`` (each ``_spec(cut)`` unless ``specs`` gives its own), each cut's choice ``choices``';
    under the caller's ``claims`` when given (``pod`` then names nothing), else under claims the pass builds over
    ``pod``'s lease; through ``writer`` when given, else a new one; its reads sharing the caller's pass's ``walks``
    when given (``UpdatePass.walks``); ``wanted`` the copy's positions when given, else the log's head for each."""
    at = replace(_at(pool, lists, volume, copy), walks=walks)
    if wanted is not None:
        at = replace(at, wanted=dict(wanted))
    with copy.store.lease(at.copy.version):
        return await update_set(
            cast(KvBucketLike, positions),
            volume.lease(pod) if claims is None else None,
            volume.writer() if writer is None else writer,
            at,
            [specs.get(cut) or _spec(cut) for cut in cuts],
            concurrency=2,
            position_prefix=SET_POSITION_PREFIX,
            choices=choices,
            claims=claims,
            failed_prefix=FAILED_CUT_PREFIX,
        )


def _by_cut(done: SetUpdate) -> dict[str, CutUpdate]:
    return {update.outcome.cut.cut: update for update in done.updates}


def _deltas(volume: _Volume, cut: str) -> list[list[tuple[str, int]]]:
    """the keys each of a cut's delta files holds, in the order written."""
    return [_keys(_tables_in(path)[RESULTS_TABLE]) for path in _files(volume, cut, "d")]


def _rederived_count() -> float:
    return REGISTRY.get_sample_value("file_set_position_rederived_total") or 0.0


async def test_one_change_naming_one_cut_of_five_reads_the_changes_once_and_writes_that_cut_alone(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a set's pass reads the changes once a cut (every cut behind reading the commits that moved only
    another), claims or writes a cut the changes did not name, or leaves the set's position behind: one change in VA
    against five cuts is one read of one delta file, one cut claimed and written, its keys taken from the set's read;
    the set's position moves to the copy's; the next change, in S07, is read from there, never the first again."""
    await _set_up(volume, night_parts)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    first = await _set_pass(pool, lists, volume, copy, positions, "pod-a")
    first_stored, first_head = await _stored(positions), volume.log.head()
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    second = await _set_pass(pool, lists, volume, copy, positions, "pod-b")
    second_stored, second_head = await _stored(positions), volume.log.head()
    print(f"the set's read: {first.read_costs}; VA's pass: {_by_cut(first)['VA'].write}")  # noqa: T201
    for done, cut, geo, stored, head in (
        (first, "VA", _MOVED_GEO[0], first_stored, first_head),
        (second, "S07", _S07_GEO, second_stored, second_head),
    ):
        assert not done.rederived and done.listings_read == 0
        assert done.named == (cut,), "a cut the changes did not name was claimed"
        assert done.read_costs.delta_files_read == 1, "the set's read is the new commit's file, once"
        (update,) = done.updates
        assert update.outcome.outcome is Outcome.ADVANCED and update.write is not None
        assert update.write.wrote is Wrote.WRITTEN and not update.write.own_read
        costs = update.write.costs
        assert costs.delta_files_read == 0 and costs.list_blocks_read == 0, "the cut read the changes again"
        assert costs.delta_list_cost.jobs == 0 and costs.moved_keys_cost.jobs == 0
        assert costs.rows_written == 1 and costs.files_written == 1 and costs.l3_requests == 0
        assert done.advanced and done.reached is not None
        assert reaches(Recorded(reached=done.reached), dict.fromkeys(SOURCES, head))
        assert stored == dict(done.reached)
        assert await asyncio.to_thread(_deltas, volume, cut) == [[(cut, geo)]]
    assert second.start == first.reached, "the second pass did not read from where the first left the set"
    for cut in ("S01", "S02", UNSCOPED):
        assert _files(volume, cut, "d") == [], "a cut no change named was written"


async def test_two_pods_in_one_pass_never_advance_the_sets_position_past_a_held_cut(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a pass moves the set's position past a change a cut it could not claim has not taken (a third process
    holds VA's lease), whichever of two pods passing together writes last, or if the other named cut is written twice:
    S07 is written once, VA by neither, and the set stays where it was. Once VA is free, a pass writes VA alone (S07,
    already at the copy's position, skips the change it has) and the set moves to the copy's position."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    holder = await volume.lease("pod-x").hold(
        cut_lease_key(CutKey(_SET, "VA")), ttl=timedelta(seconds=30), renew_every=timedelta(seconds=10)
    )
    async with holder:
        a, b = await asyncio.gather(
            _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07")),
            _set_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07")),
        )
        held_at = await _stored(positions)
    for done in (a, b):
        assert done.named == ("VA", "S07")
        assert _by_cut(done)["VA"].outcome.outcome is Outcome.HELD_ELSEWHERE
        assert not done.advanced and done.reached == done.start, "a pod moved the set past the held cut"
    s07 = sorted(_by_cut(done)["S07"].outcome.outcome for done in (a, b))
    assert Outcome.ADVANCED in s07 and s07.count(Outcome.ADVANCED) == 1, s07
    assert held_at == dict(volume.start), "the set's position moved past VA's change while VA was held"
    assert (
        await asyncio.to_thread(_deltas, volume, "S07") == [[("S07", _S07_GEO)]]
        and await asyncio.to_thread(_deltas, volume, "VA") == []
    )
    after = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    by_cut = _by_cut(after)
    assert by_cut["VA"].outcome.outcome is Outcome.ADVANCED
    assert by_cut["S07"].outcome.outcome is Outcome.CURRENT and by_cut["S07"].write is None
    assert after.advanced and after.reached is not None
    assert reaches(Recorded(reached=after.reached), dict.fromkeys(SOURCES, volume.log.head()))
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]] and await asyncio.to_thread(
        _deltas, volume, "S07"
    ) == [[("S07", _S07_GEO)]]


async def test_a_lost_set_position_is_rederived_from_the_cuts_and_no_change_is_missed_or_applied_twice(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a set whose key is absent is read from anywhere but its cuts' own listings, goes uncounted, misses a
    change or applies one twice: the key absent from the first pass, it is re-derived (five listings read) and VA's
    first change written; the key lost again after it, the second pass re-derives the lowest cut's position (before
    VA's first change), VA reads its own range from its listing and writes its second change alone, S07 takes its
    change from the set's read, and every file holds exactly its change."""
    await _set_up(volume, night_parts)
    counted = _rederived_count()
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    first = await _set_pass(pool, lists, volume, copy, positions, "pod-a")
    assert first.rederived and first.listings_read == len(_SET_CUTS)
    assert first.start == dict(volume.start), "re-derived from anywhere but the cuts' listings"
    assert first.named == ("VA",) and first.advanced
    await positions.delete(key=set_position_key(_SET, prefix=SET_POSITION_PREFIX))
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1]), ("S07", _S07_GEO)]))
    second = await _set_pass(pool, lists, volume, copy, positions, "pod-b")
    assert second.rederived and second.listings_read == len(_SET_CUTS)
    assert second.start == dict(volume.start), "the lowest cut's position is the set's: S07 and the rest stood there"
    assert _rederived_count() == counted + 2, "a re-derived position was not counted"
    assert second.named == ("VA", "S07")
    by_cut = _by_cut(second)
    va, s07 = by_cut["VA"].write, by_cut["S07"].write
    assert va is not None and s07 is not None
    assert va.wrote is Wrote.WRITTEN and va.own_read, "VA, past the set's position, did not read from its own"
    assert va.costs.rows_written == 1 and va.costs.delta_files_read == 1, "VA read or wrote its first change again"
    assert s07.wrote is Wrote.WRITTEN and not s07.own_read and s07.costs.rows_written == 1
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])], [("VA", _MOVED_GEO[1])]]
    assert await asyncio.to_thread(_deltas, volume, "S07") == [[("S07", _S07_GEO)]]
    for cut in ("S01", "S02", UNSCOPED):
        assert _files(volume, cut, "d") == []
    stored = await _stored(positions)
    assert stored is not None and reaches(Recorded(reached=stored), dict.fromkeys(SOURCES, volume.log.head()))


async def test_a_cut_already_past_a_change_skips_it_and_the_set_still_moves(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a cut whose own listing already holds a change the set's read names writes it again, or holds the
    set's position back: VA, brought to the copy's position by its own pass, is current (no file, nothing read for it);
    S07 is written from the set's read; the set's position moves to the copy's."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    with copy.store.lease(copy.version):
        alone = await update_cut(volume.lease("pod-a"), volume.writer(), _at(pool, lists, volume, copy), _spec("VA"))
    assert alone.outcome.outcome is Outcome.ADVANCED
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"))
    by_cut = _by_cut(done)
    assert by_cut["VA"].outcome.outcome is Outcome.CURRENT and by_cut["VA"].write is None
    s07 = by_cut["S07"].write
    assert s07 is not None and s07.wrote is Wrote.WRITTEN and not s07.own_read
    assert done.advanced and done.reached is not None
    assert reaches(Recorded(reached=done.reached), dict.fromkeys(SOURCES, volume.log.head()))
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]], "VA took its change twice"
    assert await asyncio.to_thread(_deltas, volume, "S07") == [[("S07", _S07_GEO)]]


def _closes_seen(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, asyncio.AbstractEventLoop | None]]:
    """every claimed result's close from here on, as (the thread it ran on, the loop it was handed)."""
    seen: list[tuple[int, asyncio.AbstractEventLoop | None]] = []
    close = shared_arrow.MappedSegment.close

    def recorded(self: shared_arrow.MappedSegment, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        seen.append((threading.get_ident(), loop))
        close(self, loop=loop)

    monkeypatch.setattr(shared_arrow.MappedSegment, "close", recorded)
    return seen


def _assert_off_the_loop(seen: list[tuple[int, asyncio.AbstractEventLoop | None]]) -> None:
    loop, loop_thread = asyncio.get_running_loop(), threading.get_ident()
    assert seen, "the pass let no claimed result go"
    assert all(thread != loop_thread for thread, _ in seen), "a claimed result's let-go ran on the event loop's thread"
    assert all(handed is loop for _, handed in seen), "a let-go was not handed the loop it serves"


async def test_a_cuts_own_pass_lets_its_results_go_off_the_loop(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    night_parts: dict[str, pa.Table],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a cut's own pass (``_read_and_write``: its moved keys' result and its rows' results) closes a claimed
    result on the event loop's thread, or without handing it the loop (``MappedSegment.aclose``).

    Why (cobalt dev, 2026-12-11, two reports pods, 30 minutes of a replayed night): 228 of the 283 loop stalls, 23.7
    of 27.4 stalled seconds, were these closes run on the loop, their frees' turns slept on the loop itself."""
    await _full(volume.writer(), _spec("VA"), night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    seen = _closes_seen(monkeypatch)
    done = await _pass(pool, lists, volume, copy, copy.version, _spec("VA"))
    assert done.write is not None and done.write.wrote is Wrote.WRITTEN
    _assert_off_the_loop(seen)


async def test_a_set_pass_lets_its_results_go_off_the_loop(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a set's pass (``update_set``: the set's one read, each cut's rows) closes a claimed result on the
    event loop's thread, or without handing it the loop (the stalls measured above)."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    seen = _closes_seen(monkeypatch)
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    assert all(update.outcome.outcome is Outcome.ADVANCED for update in done.updates)
    _assert_off_the_loop(seen)


async def test_a_set_pass_names_each_table_whose_keys_it_could_not_give_and_why(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a set's pass whose read could not give a table's changed keys (a gap in its durable list) says only a
    count by reason, names a table whose keys it read, or names one on a clean pass: the caller must say which table
    failed, since no cut is named for it. The results table is named with its reason; the lsf table, read, is not."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    clean = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    assert clean.keys_unknown == {}, "a clean pass named a table whose keys it could not give"
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]), gap=True)
    volume.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G")]))
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"))
    assert done.keys_unknown == {RESULTS_TABLE: UnknownReason.LIST_GAP}
    assert done.read_costs.cannot_advance == {"list_gap": 1}, "the count by reason changed meaning"


def _when(done: CutUpdate) -> str:
    """the data time a cut's written version lists."""
    return str(_written(done).live["data_time"])


async def test_each_named_cuts_own_version_choice_reaches_its_own_file_and_an_unnamed_cut_is_never_asked(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a set's pass gives a cut another cut's version choice, or the defaults, or asks a cut the changes did
    not name, or asks without the cut's own live record, or reads that record twice: VA and S07, both named by one
    change, are written at their own numbers (41, 57) and their own times, each asked once under its claim with its own
    record as its listing stood (its full, version 0, its time index with it); S01, unnamed, is never asked. One
    ``live.json`` read a cut written serves the choice and the version's number. A caller moving from one read a cut
    (``write_cut_update(choice=)``) to one read a set loses nothing a cut chose, and reads nothing more."""
    await _set_up(volume, night_parts, ("VA", "S07", "S01"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    numbers = {"VA": 41, "S07": 57}
    times = {"VA": _T0 + timedelta(hours=5), "S07": _T0 + timedelta(hours=7)}
    asked: list[CutKey] = []
    records: dict[str, Mapping[str, Any]] = {}

    async def choices(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        asked.append(cut)
        records[cut.cut] = live

        async def data_time(upserts: Mapping[str, Any]) -> datetime:
            return times[cut.cut]

        return VersionChoice(version=numbers[cut.cut], data_time=data_time)

    writer = volume.writer()
    done = await _set_pass(
        pool, lists, volume, copy, positions, "pod-a", ("VA", "S07", "S01"), choices=choices, writer=writer
    )
    assert done.named == ("VA", "S07")
    assert sorted(asked, key=lambda cut: cut.cut) == [CutKey(_SET, "S07"), CutKey(_SET, "VA")], asked
    for cut in ("VA", "S07"):
        assert int(records[cut]["version"]) == 0, "the choice was asked without the cut's record as it stood"
        assert "times" in records[cut], "the record was read without its time index"
        assert str(records[cut]["data_time"]).startswith(_T0.strftime("%Y-%m-%dT%H:%M:%S")), cut
    assert writer.lives == 2, "a cut's live record was read again after the choice was asked with it"
    by_cut = _by_cut(done)
    for cut in ("VA", "S07"):
        assert by_cut[cut].outcome.outcome is Outcome.ADVANCED, cut
        assert int(_written(by_cut[cut]).live["version"]) == numbers[cut], cut
        assert _when(by_cut[cut]).startswith(times[cut].strftime("%Y-%m-%dT%H:%M:%S")), cut
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]] and await asyncio.to_thread(
        _deltas, volume, "S07"
    ) == [[("S07", _S07_GEO)]]
    assert _files(volume, "S01", "d") == []
    assert done.advanced and done.reached is not None
    assert reaches(Recorded(reached=done.reached), dict.fromkeys(SOURCES, volume.log.head()))


async def test_a_set_pass_given_no_choices_writes_each_cut_at_the_listings_next_number_and_the_pass_time(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a set's pass given no choices writes anything but what it wrote before ``choices`` existed: each cut's
    version is its listing's next (1, after the full's 0) and its time the pass's (``UpdatePass.data_time``)."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    # the pass's time as ``_at`` makes it for this log
    when = _T0 + timedelta(minutes=volume.log.seq)
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    by_cut = _by_cut(done)
    for cut in ("VA", "S07"):
        assert by_cut[cut].outcome.outcome is Outcome.ADVANCED, cut
        assert int(_written(by_cut[cut]).live["version"]) == 1, cut
        assert _when(by_cut[cut]).startswith(when.strftime("%Y-%m-%dT%H:%M:%S")), cut
    assert done.advanced


async def test_a_cut_choosing_resets_whole_is_answered_reset_unread_and_holds_the_set_until_its_full_lands(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a cut whose choice writes resets whole (``whole_on_reset``) is written the reset as a delta, has the
    copy read for it, or lets the set's position pass the reset before its full is listed (its next pass would then
    take its keys from past the reset and never see it), or if another cut's default choice is bent by it: VA is
    answered ``Wrote.RESET`` with nothing written and no part read, S07 writes the reset's clear as a delta, and the
    set stays where it was. Once the caller lists VA's full at the reset's reach, the next pass finds both cuts current
    and the set moves to the copy's position."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    reset = results_delta([("VA", geo) for geo in night_parts["VA"]["geo_id"].to_numpy()[:3].tolist()])
    # the record a reset writes: the empty prefix (every row of the table) before the rows
    reset.prefixes = ({},)
    volume.commit(RESULTS_TABLE, reset)

    async def choices(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        return VersionChoice(whole_on_reset=cut.cut == "VA")

    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=choices)
    assert done.named == ("VA", "S07")
    by_cut = _by_cut(done)
    va, s07 = by_cut["VA"].write, by_cut["S07"].write
    assert va is not None and s07 is not None
    assert by_cut["VA"].outcome.outcome is Outcome.UNCHANGED
    assert va.wrote is Wrote.RESET and va.version is None
    assert va.costs.parts_read == 0, "the copy was read for a reset written whole"
    assert va.reached is not None and va.reached[RESULTS_TABLE] == volume.log.at(volume.log.head())
    assert _files(volume, "VA", "d") == [] and _files(volume, "VA", "md") == []
    assert s07.wrote is Wrote.WRITTEN and s07.costs.prefixes_written == 1, "S07's default choice was bent"
    assert len(_files(volume, "S07", "md")) == 1
    assert not done.advanced and done.reached == done.start, "the set passed a reset whose full is not listed"
    assert await _stored(positions) == dict(volume.start)
    # the caller's full, at the reach the reset was answered with
    spec = _spec("VA")
    await volume.writer().write_full(
        spec, 1, {RESULTS_TABLE: _cut_rows(spec, night_parts["VA"])}, data_time=_T0, reached=va.reached
    )
    after = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=choices)
    assert {update.outcome.outcome for update in after.updates} == {Outcome.CURRENT}
    assert after.advanced and after.reached is not None
    assert reaches(Recorded(reached=after.reached), dict.fromkeys(SOURCES, volume.log.head()))


def _reset(volume: _Volume, rows: Sequence[tuple[str, int]]) -> str:
    """an operator's reset as a writer from 0.97 records it: a whole-table record of the reset's reason naming its
    file (the empty prefix, every row of the table, then the rows written after it), folded into the lists, whose
    entry then says reset."""
    reset = results_delta(rows)
    reset.prefixes = ({},)
    volume.written += 1
    token = volume.log.add(
        RESULTS_TABLE,
        whole_table=True,
        reason=RESET_REASON,
        delta_file=written_file(volume.root, reset, f"u{volume.written}"),
    )
    volume.log.fold(volume.root, list(SOURCES))
    return token


#: keyed commits of the reset table on each side of its reset, and of the other table, in a reset's range
_AROUND_RESET: Final = 5


def _reset_range(volume: _Volume, night_parts: dict[str, pa.Table]) -> None:
    """a range holding a reset of the results (three rows written back after its clear) between keyed commits of
    the results, and keyed commits of the LSF table: one key each."""
    va = night_parts["VA"]["geo_id"].to_numpy()
    for at in range(_AROUND_RESET):
        volume.commit(RESULTS_TABLE, results_delta([("VA", int(va[10 + at]))]))
    _reset(volume, [("VA", int(geo)) for geo in va[:3]])
    for _at in range(_AROUND_RESET):
        volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    for at in range(_AROUND_RESET):
        volume.commit(LSF_TABLE, lsf_delta([("VA", at, f"VA-G{at}")]))


async def test_a_set_whose_cuts_write_a_reset_whole_reads_no_key_of_the_reset_table(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a set's one read, for cuts that all write a reset whole, decodes a key of the table the range reset,
    or answers any cut otherwise than a read of every key did: both cuts named, each answered ``Wrote.RESET`` with the
    positions the range reached, nothing written, the set held where it was. The other table's keys are still read.
    WHY (dev replay, 2026-12-12): after a data reset each set's read decoded 15 to 17 million key rows (about 45 s a pod
    a reset, each of 21 sets), then answered every cut the reset and threw the keys away."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    _reset_range(volume, night_parts)

    async def choices(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        return VersionChoice(whole_on_reset=True)

    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=choices)
    assert done.named == ("VA", "S07")
    by_cut = _by_cut(done)
    for cut in ("VA", "S07"):
        write = by_cut[cut].write
        assert write is not None and write.wrote is Wrote.RESET and write.version is None, cut
        assert by_cut[cut].outcome.outcome is Outcome.UNCHANGED, cut
        assert write.costs.parts_read == 0 and write.costs.rows_read == 0, cut
        assert write.reached is not None, cut
        assert {table: at.partition("@")[0] for table, at in write.reached.items()} == dict.fromkeys(
            SOURCES, volume.log.head()
        ), cut
        assert _files(volume, cut, "d") == [] and _files(volume, cut, "md") == [], cut
    assert by_cut["VA"].write is not None and by_cut["S07"].write is not None
    assert by_cut["VA"].write.reached == by_cut["S07"].write.reached
    assert not done.advanced and done.reached == done.start
    assert done.keys_unknown == {}
    # the LSF table's keys alone: one a commit; none of the results' 2 x 5 keyed commits and the reset's 3 rows
    assert done.read_costs.rows_read == _AROUND_RESET, "a key of the reset table was decoded"
    assert done.read_costs.delta_files_read == 3 * _AROUND_RESET + 1, "every record's file judged, by its words"


@pytest.mark.parametrize("shared_walks", [False, True], ids=["own-walks", "pass-walks"])
async def test_a_cut_writing_a_reset_as_a_delta_beside_one_writing_it_whole_gets_every_key_of_the_range(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    shared_walks: bool,
) -> None:
    """Flips if a cut whose choice writes a reset as a delta (``whole_on_reset`` False) beside one writing it whole is
    written anything but the clear and the rows a read of every key gives it, because the set's one read left the
    reset table's keys unread: S07 writes the empty prefix and its one key written after the reset, VA is answered
    the reset. With the pass's shared walks (``UpdatePass.walks``) the read again for S07 is never lent the set's walk
    that left the keys unread, and takes the other table's walk lent: the reset table walked twice (its words, then
    its keys), the other once."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    _reset_range(volume, night_parts)

    async def choices(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        return VersionChoice(whole_on_reset=cut.cut == "VA")

    if shared_walks:
        async with RangeWalks() as walks:
            done = await _set_pass(
                pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=choices, walks=walks
            )
            assert (walks.walked, walks.shared) == (3, 1)
    else:
        done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=choices)
    by_cut = _by_cut(done)
    va, s07 = by_cut["VA"].write, by_cut["S07"].write
    assert va is not None and va.wrote is Wrote.RESET and va.costs.parts_read == 0
    assert s07 is not None and s07.wrote is Wrote.WRITTEN and s07.costs.prefixes_written == 1
    assert len(_files(volume, "S07", "md")) == 1 and s07.costs.rows_written == 1
    assert _files(volume, "VA", "d") == []
    assert not done.advanced and done.reached == done.start


async def test_a_cuts_computed_tables_reach_that_cut_alone_on_a_set_pass(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a cut's computed tables (``VersionChoice.computed``) given on a set's pass are not asked with the set's
    moved keys, not written in the cut's version group by group, or asked for a cut the changes did not name: VA's
    groups ride in its version (r1 replaced, r2 gone, r3 kept); S07, unnamed, is never asked."""
    spec = _with_panel(_spec("VA"))
    held = _panel([("r1", 0, 1), ("r1", 1, 2), ("r2", 0, 3), ("r3", 0, 4)])
    await volume.writer().write_full(
        spec, 0, {RESULTS_TABLE: _cut_rows(spec, night_parts["VA"]), _PANEL: held}, data_time=_T0, reached=volume.start
    )
    await _set_up(volume, night_parts, ("S07",))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    chosen: list[CutKey] = []
    asked: list[tuple[str, ...]] = []

    async def computed(moved: Any) -> ComputedTables:
        asked.append(tuple(sorted(moved.tables)))
        return ComputedTables(
            rows={_PANEL: _panel([("r1", 0, 9)])}, cleared={_PANEL: (pa.table({"race": ["r1", "r2"]}),)}
        )

    async def choices(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        chosen.append(cut)
        # the record the pass read under VA's claim: its full, the panel's groups and all
        assert int(live["version"]) == 0, live
        return VersionChoice(computed=computed)

    done = await _set_pass(
        pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=choices, specs={"VA": spec}
    )
    assert done.named == ("VA",)
    assert chosen == [CutKey(_SET, "VA")], "a cut the changes did not name was asked"
    assert asked == [tuple(sorted(SOURCES))]
    (update,) = done.updates
    assert update.outcome.outcome is Outcome.ADVANCED and update.write is not None
    assert update.write.wrote is Wrote.WRITTEN and not update.write.own_read
    _version, merged = read_live_merged(volume.root, spec.set_name, spec.cut, spec.plans())
    assert merged[_PANEL].select(["race", "n", "v"]).to_pylist() == [
        {"race": "r1", "n": 0, "v": 9},
        {"race": "r3", "n": 0, "v": 4},
    ]
    assert done.advanced


async def test_a_set_pass_under_the_callers_claims_announces_each_cut_written_and_records_a_held_cut_as_a_skip(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a set's pass given the caller's long-lived claims runs its cuts under claims of its own (no landed
    note raised, no skip reaching the follow over the caller's claims): one change names VA and S07, a third process
    holds VA. S07, written, has its landed note raised to the version listed (1) under the caller's claims; VA, held,
    has no note and its claim's end reaches the caller's claims' outcome hook (``CutClaims.on_outcome``, which a
    ``LandedFollow`` records skips through) as a skip carrying the position the pass wanted. The set stays where it
    was, as it does for any held cut."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    lease = volume.lease("pod-a")
    notes = LandedCuts(lease)
    claims = CutClaims(lease, listing=volume.writer(), landed=notes)
    ended: list[CutOutcome] = []
    claims.on_outcome(ended.append)
    holder = await volume.lease("pod-x").hold(
        cut_lease_key(CutKey(_SET, "VA")), ttl=timedelta(seconds=30), renew_every=timedelta(seconds=10)
    )
    async with holder:
        done = await _set_pass(pool, lists, volume, copy, positions, "unused", ("VA", "S07"), claims=claims)
    by_cut = _by_cut(done)
    assert by_cut["S07"].outcome.outcome is Outcome.ADVANCED
    assert by_cut["VA"].outcome.outcome is Outcome.HELD_ELSEWHERE
    assert await notes.read(CutKey(_SET, "S07")) == 1, "the written cut's landed note was not raised"
    assert await notes.read(CutKey(_SET, "VA")) is None, "a note was raised for a cut held elsewhere"
    by_end = {outcome.cut.cut: outcome for outcome in ended}
    assert sorted(by_end) == ["S07", "VA"], "a claim's end did not reach the caller's claims"
    skip = by_end["VA"]
    assert skip.outcome is Outcome.HELD_ELSEWHERE
    assert skip.wanted == dict.fromkeys(SOURCES, volume.log.head()), "the skip does not carry what the pass wanted"
    assert by_end["S07"].outcome is Outcome.ADVANCED and by_end["S07"].version == 1
    assert not done.advanced and await _stored(positions) == dict(volume.start)


async def test_a_set_pass_tells_each_cuts_choice_its_written_record_before_the_cuts_landed_note_is_raised(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a set's pass tells a cut's choice what it wrote (``VersionChoice.wrote``) after the cut's landed note
    is raised, or not at all, or with another record than the one it answers: a replica following its own notes then
    reads its own write back by name, the record not yet in its index (reports, plan 3 chunk 16). VA and S07, named by
    one change and written at 1 under the caller's claims, are each told their own record once, while their notes are
    still unraised; after the pass each note is 1."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    lease = volume.lease("pod-a")
    notes = LandedCuts(lease)
    claims = CutClaims(lease, listing=volume.writer(), landed=notes)
    told: list[tuple[str, FileSetVersion, int | None]] = []

    async def choices(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        async def wrote(record: FileSetVersion) -> None:
            told.append((cut.cut, record, await notes.read(cut)))

        return VersionChoice(wrote=wrote)

    done = await _set_pass(
        pool, lists, volume, copy, positions, "unused", ("VA", "S07"), choices=choices, claims=claims
    )
    by_cut = _by_cut(done)
    assert sorted((cut, note) for cut, _r, note in told) == [("S07", None), ("VA", None)], (
        "a cut was told its write after its note was raised, or not exactly once"
    )
    for cut, record, _note in told:
        assert record is _written(by_cut[cut]), f"{cut} was told another record than the one its write answers"
        assert int(record.live["version"]) == 1, cut
        assert await notes.read(CutKey(_SET, cut)) == 1, cut


async def test_a_pass_takes_a_lease_or_the_callers_claims_never_both_nor_neither() -> None:
    """Flips if a pass given both a lease and the caller's claims (or neither, or a key prefix beside the claims, which
    carry their own) runs under either rather than refusing before it reads anything: which claims a pass runs under
    decides whether its landed cuts are announced, so a mixed call is the caller's mistake, said at once."""
    bucket = await _bucket()
    lease = KVLease(None, bucket=cast(KvBucketLike, bucket), pod_id="pod-a", expire_entries=True)
    # nothing is read before the refusal: no writer, pass or positions bucket is ever touched
    writer = cast(FileSetWriter, object())
    claims = CutClaims(lease, listing=writer)
    at = cast(UpdatePass, object())
    nowhere = cast(KvBucketLike, object())
    pos, failed = SET_POSITION_PREFIX, FAILED_CUT_PREFIX
    with pytest.raises(ValueError, match="not both"):
        await update_set(
            nowhere,
            lease,
            writer,
            at,
            [_spec("VA")],
            concurrency=1,
            claims=claims,
            position_prefix=pos,
            failed_prefix=failed,
        )
    with pytest.raises(ValueError, match="give one"):
        await update_set(
            nowhere, None, writer, at, [_spec("VA")], concurrency=1, position_prefix=pos, failed_prefix=failed
        )
    with pytest.raises(ValueError, match="key prefix"):
        await update_set(
            nowhere,
            None,
            writer,
            at,
            [_spec("VA")],
            concurrency=1,
            key_prefix="p",
            claims=claims,
            position_prefix=pos,
            failed_prefix=failed,
        )
    with pytest.raises(ValueError, match="not both"):
        await update_cuts(lease, writer, at, [_spec("VA")], concurrency=1, claims=claims)
    with pytest.raises(ValueError, match="give one"):
        await update_cut(None, writer, at, _spec("VA"))


async def test_a_cut_whose_version_the_writer_refuses_says_why_on_its_result_and_the_other_cuts_writes_stand(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a cut failed inside the set's claims arrives as a bare ``FAILED`` (the caller loses the error it
    branched on: another replica wrote this version or a later one), if the failure stops another cut's write, or if it
    changes which outcomes hold the set: VA's listing stands at version 5 (another replica got there first) and its
    choice asks for 3, so the writer refuses it; VA's result carries that ``ValueError``, nothing of VA is written, S07
    is written at its listing's next number, and the set stays where it was, as for any failed cut."""
    spec = _spec("VA")
    await volume.writer().write_full(
        spec, 5, {RESULTS_TABLE: _cut_rows(spec, night_parts["VA"])}, data_time=_T0, reached=volume.start
    )
    await _set_up(volume, night_parts, ("S07",))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))

    async def choices(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        return VersionChoice(version=3) if cut.cut == "VA" else VersionChoice()

    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=choices)
    by_cut = _by_cut(done)
    va, s07 = by_cut["VA"], by_cut["S07"]
    assert va.outcome.outcome is Outcome.FAILED and va.write is None
    assert isinstance(va.error, ValueError), va.error
    assert va.error is va.outcome.error
    assert "version 3 is not after the live 5" in str(va.error), va.error
    assert _files(volume, "VA", "d") == [], "the refused version was written"
    assert s07.outcome.outcome is Outcome.ADVANCED and s07.error is None
    assert int(_written(s07).live["version"]) == 1
    assert await asyncio.to_thread(_deltas, volume, "S07") == [[("S07", _S07_GEO)]]
    assert not done.advanced and await _stored(positions) == dict(volume.start), "a failed cut no longer holds the set"


async def test_a_cut_offered_the_number_its_listing_names_after_a_restart_moved_the_log_writes_nothing_and_loses_no_move(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flips if a cut whose choice offers the very number its listing names, its caller vouching no commit past it
    (``VersionChoice.no_commit_past``: a restart's writer moved the log past the listing with no new data version), is
    written, failed, or logged as an error, or if the set moves past it, or if its next version skips a record: VA is listed at 41; records naming VA
    land in the log's tail (the restart's); the next pass offers 41 again and answers ``NOTHING_MOVED``, the claim
    ``UNCHANGED``, VA's listing and files as they were, no "the listing does not reach" error, the set held where the
    pass read it. The pass at the next commit's number (42) writes VA from its listing, the tail's keys and the commit's
    in one delta. The old code offered 41 to the writer, which answered the listed record (nothing saved); the claim
    failed ``AdvanceNotListedError``, logged twice as an error a cut, at every pass until a new commit (cobalt dev, a
    pod roll of 2026-12-12 13:29Z: 116 such errors over 4 sets)."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    numbers = {"VA": 41}

    async def choices(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        # the caller's copy holds no commit past its number (the restart moved the log, not the data)
        return VersionChoice(version=numbers[cut.cut], no_commit_past=True)

    first = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=choices)
    assert _by_cut(first)["VA"].outcome.outcome is Outcome.ADVANCED
    held = await _stored(positions)
    listed = await volume.writer().live_positions(_SET, "VA")
    # the restart's records: the log moves past VA's listing, the copy's data version (41) does not
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    with caplog.at_level(logging.INFO, logger="threetears.core.collections"):
        again = await _set_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"), choices=choices)
    va = _by_cut(again)["VA"]
    assert va.outcome.outcome is Outcome.UNCHANGED, f"{va.outcome.outcome}: {va.error!r}"
    assert va.error is None and va.write is not None and va.write.wrote is Wrote.NOTHING_MOVED
    assert va.write.version is None and va.write.reached is None and va.write.costs.files_written == 0
    assert await volume.writer().live_positions(_SET, "VA") == listed, "VA's listing moved"
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]], (
        "a file was written at the listed number"
    )
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], [r.getMessage() for r in caplog.records]
    assert await _stored(positions) == held, "the set moved past a cut whose listing is behind the read"
    # the next commit's number: VA written from its listing, the tail's record and the commit's in one delta
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[2])]))
    numbers["VA"] = 42
    last = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=choices)
    assert _by_cut(last)["VA"].outcome.outcome is Outcome.ADVANCED
    assert int(_written(_by_cut(last)["VA"]).live["version"]) == 42
    assert await asyncio.to_thread(_deltas, volume, "VA") == [
        [("VA", _MOVED_GEO[0])],
        sorted(("VA", geo) for geo in _MOVED_GEO[1:3]),
    ]
    assert last.advanced


# -- the set position's two rules (the owner, 2026-12-08) --------------------------------------------------------------
#
# The design: "The set position's two rules: design (not built)" in the reports repo's
# ``.prawduct/artifacts/design-frontend-full-and-delta-loads.md``. Rule 1: the set's position is created only once
# every cut of the set has a file (``settle_set``), no higher than the creating replica's own copy position (clause i).
# Rule 2: a cut's full older than the set's position, or than its own listing (clause ii), is refused under its claim
# (``check_full``, ``FullBelowSetError``) and the replica tries again with a newer pin. Clause iii: a lost key; a named
# cut's claim reads the key again, and a pass never creates it nor merges over one made again lower.
#
# NOT BUILT: these are the bar the build must meet and they fail until it lands; they are not marked xfail. The new
# names are looked up when a test runs (``_built``), so this module imports before they exist.


def _built(name: str) -> Any:
    """a name the two rules add to ``cut_updates``, looked up when the test runs: until it is built, the test fails
    here, saying which."""
    found = getattr(_cut_updates, name, None)
    if found is None:
        pytest.fail(f"not built yet: threetears.core.collections.cut_updates.{name} (the set position's two rules)")
    return found


def _pin(volume: _Volume) -> dict[str, str]:
    """the copy's position at the log's head, every source table: what a replica whose copy is there holds."""
    return dict.fromkeys(SOURCES, volume.log.head())


async def _full_at(
    volume: _Volume, night_parts: dict[str, pa.Table], cut: str, reached: Mapping[str, str], version: int = 0
) -> FileSetVersion:
    """a cut's full at ``reached`` (a replica's pin), its results rows, the other tables empty."""
    spec = _spec(cut)
    return await volume.writer().write_full(
        spec, version, {RESULTS_TABLE: _cut_rows(spec, night_parts[cut])}, data_time=_T0, reached=reached
    )


async def _standing(volume: _Volume, cut: str) -> CutStanding:
    """where a cut stands, as a claim reads it (``live.json`` alone)."""
    return standing_of(await volume.writer().live_positions(_SET, cut))


async def _checked(
    positions: FakeKvBucket, cut: str, standing: CutStanding, reached: Mapping[str, str]
) -> Exception | None:
    """rule 2's check, as a replica makes it under the full's claim before reading the full's rows: None when the full
    may be written, the refusal (``FullBelowSetError``) when not."""
    check_full = _built("check_full")
    refused: type[Exception] = _built("FullBelowSetError")
    try:
        await check_full(
            cast(KvBucketLike, positions), _spec(cut), standing, dict(reached), position_prefix=SET_POSITION_PREFIX
        )
    except refused as error:
        return error
    return None


async def _lands_unless_refused(
    volume: _Volume,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    cut: str,
    reached: Mapping[str, str],
    version: int = 0,
) -> Exception | None:
    """a full as a replica writes it under its claim: rule 2's check first once it is built (until then the full is
    written as the consumer writes it today, so the loss shows itself), then the full. The refusal, or None when the
    full landed."""
    if getattr(_cut_updates, "check_full", None) is not None:
        refused = await _checked(positions, cut, await _standing(volume, cut), reached)
        if refused is not None:
            return refused
    await _full_at(volume, night_parts, cut, reached, version)
    return None


async def _settle(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    cuts: Sequence[str],
    *,
    wanted: Mapping[str, str] | None = None,
    files_gone: bool = False,
) -> Any:
    """rule 1's settle (``settle_set``) over ``cuts``, as a replica runs it at the end of its fulls; ``wanted`` its
    copy's position (the log's head by default); ``files_gone`` as the caller says it."""
    settle_set = _built("settle_set")
    at = _at(pool, lists, volume, copy)
    if wanted is not None:
        at = replace(at, wanted=dict(wanted))
    with copy.store.lease(at.copy.version):
        return await settle_set(
            cast(KvBucketLike, positions),
            volume.writer(),
            at,
            [_spec(cut) for cut in cuts],
            position_prefix=SET_POSITION_PREFIX,
            failed_prefix=FAILED_CUT_PREFIX,
            files_gone=files_gone,
        )


class _BeforeClaimRead(_CountingWriter):
    """3tears' writer whose first read of one cut's listing runs ``before`` first: what another replica did between the
    pass's read of the set's position and the pass's claim of the cut (the claim's first step is that read,
    ``CutClaims._held_work``). ``before`` records what it found; it never raises into the claim."""

    def __init__(self, volume: _Volume, cut: str, before: Callable[[], Awaitable[None]]) -> None:
        super().__init__(volume.root, workers=volume.writing, handoff=volume.store)
        self._cut = cut
        self._before: Callable[[], Awaitable[None]] | None = before

    async def live_positions(self, set_name: str, cut: str) -> FileSetPositions | None:
        before = self._before
        if cut == self._cut and before is not None:
            self._before = None
            await before()
        return await super().live_positions(set_name, cut)


class _ReadsListings(_CountingWriter):
    """3tears' writer naming every cut whose listing it reads (``live_positions`` and ``live``)."""

    def __init__(self, volume: _Volume) -> None:
        super().__init__(volume.root, workers=volume.writing, handoff=volume.store)
        self.cuts_read: list[str] = []

    async def live_positions(self, set_name: str, cut: str) -> FileSetPositions | None:
        self.cuts_read.append(cut)
        return await super().live_positions(set_name, cut)

    async def live(self, set_name: str, cut: str, *, with_times: bool = False) -> Mapping[str, Any] | None:
        self.cuts_read.append(cut)
        return await super().live(set_name, cut, with_times=with_times)


def _refusal(found: Exception | None, cut: str) -> None:
    """a full refused by rule 2: ``FullBelowSetError`` naming the cut."""
    assert found is not None, f"{cut}'s full older than the set's position was not refused"
    assert type(found).__name__ == "FullBelowSetError", found
    assert getattr(found, "cut", None) == CutKey(_SET, cut), found


async def test_a_full_older_than_the_sets_position_never_lets_its_cut_skip_the_changes_between(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds rule 1 (rule 2 where it applies). The loss found 2026-12-08: replica A at pin 20 writes S07's and S01's
    fulls while replica B at pin 10 is still writing VA's; A's first pass derives the set's position from the cuts that
    have a file (20, VA left out); VA's full lands at 10; VA's next pass reads from 20 and never reads VA's change in
    (10, 20]. Flips if that loss stands: either VA's full is refused (older than a set's position) or no position is
    made without VA, and VA's next pass writes the change. Fails today on the loss itself."""
    cuts = ("VA", "S07", "S01")
    pin10 = dict(volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    pin20 = _pin(volume)
    for cut in ("S07", "S01"):
        await _full_at(volume, night_parts, cut, pin20)
    # replica A's first pass, VA's full still being written by B
    await _set_pass(pool, lists, volume, copy, positions, "pod-a", cuts)
    refused = await _lands_unless_refused(volume, positions, night_parts, "VA", pin10)
    if refused is not None:
        _refusal(refused, "VA")
        assert isinstance(await _standing(volume, "VA"), NoFile), "a refused full was written"
        return
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", cuts)
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]], (
        "VA's full landed below the set's position and its next pass skipped the change between"
    )
    assert done.reached is not None and reaches(Recorded(reached=done.reached), pin20)


async def test_no_set_position_is_made_while_a_cut_of_the_set_has_no_file(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds rule 1. Flips if a set's position is made, by a pass finding the key absent or by the settle at the end of
    the fulls, while a cut of the set has no file; or if the cuts with a file stop meanwhile: four of five cuts have
    their full, the unscoped one has none, one change names VA. The pass (provisional: nothing stored) writes VA's
    change, says the unscoped cut has no file (``SetUpdate.unfiled``) and leaves the key absent; the settle makes
    nothing and names the same cut. Fails today on the key: the pass re-derives and creates it without the cut."""
    await _set_up(volume, night_parts, ("VA", "S07", "S01", "S02"))
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", _SET_CUTS)
    assert await _stored(positions) is None, "a set's position was made while one of its cuts has no file"
    assert getattr(done, "unfiled", None) == (UNSCOPED,), "the pass did not say which cut has no file"
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]], (
        "the cuts with a file stopped while one had none"
    )
    settled = await _settle(pool, lists, volume, copy, positions, _SET_CUTS)
    assert not settled.created and settled.position is None
    assert settled.unfiled == (UNSCOPED,)
    assert await _stored(positions) is None, "the settle made a position while a cut has no file"


def _outlived(position: str) -> str:
    """a table's set position as a volume reset leaves it in the key: a count at or before the first files' and a list
    place of the list the reset removed (none of the list begun again is there)."""
    recorded = RecordedPosition.parse(position)
    return f"{recorded.incarnation}:{max(recorded.count - 1, 0)}@999"


async def test_a_set_position_that_outlived_its_files_is_replaced_by_the_first_files_position_and_never_otherwise(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds "A position that outlived its files" (2026-12-11). A reset emptied the volume (every cut's files and the
    lists) and left the set's key naming a list place gone, with a failed name of before it; every cut then got its
    first file. Flips if a settle the caller does not mark replaces the key (a set whose files were kept must fail its
    pass loudly, never be re-derived), or reads any listing for it; if the marked settle keeps the outlived position or
    its failed name, or makes another than rule 1 makes from the listings; or if a key past the one made (another
    replica's, moved on) is lowered. Then a change in VA is written from the replaced position."""
    await _set_up(volume, night_parts)
    outlived = {table: _outlived(at) for table, at in volume.start.items()}
    failed_field = _built("_FAILED_FIELD")
    await positions.put(
        key=set_position_key(_SET, prefix=SET_POSITION_PREFIX),
        value=json.dumps({**outlived, failed_field: ["S07"]}).encode(),
    )
    unmarked = await _settle(pool, lists, volume, copy, positions, _SET_CUTS)
    assert not unmarked.created and unmarked.listings_read == 0
    assert await _stored(positions) == outlived, "a settle the caller did not mark replaced the key"

    replaced = await _settle(pool, lists, volume, copy, positions, _SET_CUTS, files_gone=True)
    stored = await _stored(positions)
    assert replaced.created and replaced.unfiled == () and replaced.listings_read == len(_SET_CUTS)
    assert stored is not None and stored == dict(replaced.position)
    for table, position in stored.items():
        assert position != outlived[table], f"{table}: the outlived position was kept"
        assert RecordedPosition.parse(position).covers(RecordedPosition.parse(volume.start[table]))
    entry = await positions.get_entry(key=set_position_key(_SET, prefix=SET_POSITION_PREFIX))
    assert entry is not None and failed_field not in json.loads(entry[0]), "a failed name of before the reset was kept"

    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", _SET_CUTS)
    assert not done.rederived and done.named == ("VA",)
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]]

    # another replica's position, moved on past the first files': a marked settle never lowers it
    moved_on = await _stored(positions)
    assert moved_on is not None
    again = await _settle(pool, lists, volume, copy, positions, _SET_CUTS, files_gone=True)
    assert not again.created and await _stored(positions) == moved_on


async def test_a_files_gone_settle_places_a_kept_token_again_in_the_list_never_keeping_its_old_place(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Holds "A position that outlived its files" for a key past the first files (dev 2026-12-12: a reset began the
    lists again and a set's pass wrote back a place of the old list, 699672@4 where the new list holds 699675 at 3).
    The key's token on the results table is past the cuts' first files, its place one the list cannot have. Flips if
    the marked settle keeps the key whole (its wrong place with it: every later pass of the set failed on it), lowers
    the token, places it anywhere but where the list places it, does not say so once, or if the next change is not
    then read and written by its keys."""
    await _set_up(volume, night_parts)
    moved_on = volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    await _hold_at(positions, {**volume.start, RESULTS_TABLE: f"{moved_on}@999"})
    with caplog.at_level(logging.INFO, logger=_cut_updates.__name__):
        await _settle(pool, lists, volume, copy, positions, _SET_CUTS, files_gone=True)
    stored = await _stored(positions)
    assert stored is not None
    kept = RecordedPosition.parse(stored[RESULTS_TABLE])
    assert kept.token == moved_on, "the key's token past the first files was lowered"
    placed = await delta_list_position(volume.log, volume.root, RESULTS_TABLE, moved_on, workers=lists)
    assert placed.position is not None and kept.place == placed.position.position, (
        f"the kept token's place is not the list's: {stored[RESULTS_TABLE]}"
    )
    said = [r for r in caplog.records if "placed the set's tokens again" in r.getMessage()]
    assert len(said) == 1, "the kept token's new place was not said once"

    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", _SET_CUTS)
    assert not done.rederived and done.named == ("VA",)
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]]


@pytest.mark.parametrize("mark", ["unchanged", "moved"])
async def test_a_files_gone_settle_lifts_a_quiet_tables_token_before_its_restarted_list_by_the_writers_data_mark(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    mark: str,
) -> None:
    """Holds the settle's half of the quiet-table rule (cobalt dev 2026-12-16, after a reset: three geography tables
    quiet since :945032 while their lists began again past it; every ``files_gone`` settle made that same place again
    from the cuts' first files and every pass answered them ``before_list``, 746 of 767 cuts failed at every move).
    LSF is written once before the cuts' first files and never again; a reset begins its list after the results'
    change. Flips if, with the writer's data mark at or before LSF's token, the settle leaves the token before the list
    (on the code before it, it did), or lifts it past this replica's copy position; or if, with the mark past the token
    (a write between), it lifts it at all. With the token lifted, the next change is read and written by its keys."""
    await _set_up(volume, night_parts)
    reset_at = volume.log.commit(RESULTS_TABLE, written_file(volume.root, results_delta([("S07", _S07_GEO)]), "r1"))
    count = int(reset_at.rpartition(":")[2])
    volume.log.fold(volume.root, [table for table in SOURCES if table != LSF_TABLE])
    volume.log.fold(volume.root, [LSF_TABLE], starts_after=count)
    head = volume.log.head()
    data = volume.start[LSF_TABLE] if mark == "unchanged" else reset_at
    await asyncio.to_thread(
        publish_full_manifest, volume.root, term=1, tables={LSF_TABLE: FullTable(version=head, data_mark=(head, data))}
    )
    await _hold_at(positions, {table: _outlived(at) for table, at in volume.start.items()})
    await _settle(pool, lists, volume, copy, positions, _SET_CUTS, files_gone=True)
    stored = await _stored(positions)
    assert stored is not None
    lsf = RecordedPosition.parse(stored[LSF_TABLE])
    if mark == "moved":
        assert lsf.token == volume.start[LSF_TABLE], "a token the data mark does not vouch for was lifted"
        return
    assert lsf.token == head, f"the quiet table's token was left before its restarted list: {stored[LSF_TABLE]}"
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", _SET_CUTS)
    assert UnknownReason.BEFORE_LIST not in done.keys_unknown.values()
    # the results' change before the reset (S07's) is read with it: the results table's position is the first files'
    assert done.named == ("VA", "S07") and await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]]


async def test_a_pass_whose_quiet_table_stands_at_the_copys_token_before_its_restarted_list_names_its_keys(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds the empty-span rule for a set's pass (cobalt dev 2026-12-16: three quiet geography tables stood at
    :945032, the very token the copy held them at, before their restarted lists; every pass answered them
    ``before_list`` and 746 cuts of 16 sets failed at every move, forever). LSF is written once before the cuts' first
    files and never again, its list begun again past it, and the copy holds it at that same token. Flips if the pass
    answers LSF's keys unknown (on the code before it, ``before_list``) or does not read and write the results' change
    by its keys. No data mark is published: an empty span needs none."""
    await _set_up(volume, night_parts)
    reset_at = volume.log.commit(RESULTS_TABLE, written_file(volume.root, results_delta([("S07", _S07_GEO)]), "r1"))
    count = int(reset_at.rpartition(":")[2])
    volume.log.fold(volume.root, [table for table in SOURCES if table != LSF_TABLE])
    volume.log.fold(volume.root, [LSF_TABLE], starts_after=count)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    wanted = {**dict.fromkeys(SOURCES, volume.log.head()), LSF_TABLE: volume.start[LSF_TABLE]}
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", _SET_CUTS, wanted=wanted)
    assert LSF_TABLE not in done.keys_unknown, f"the quiet table's empty span was answered {done.keys_unknown}"
    assert done.named == ("VA", "S07") and await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]]


async def test_a_set_pass_after_the_fulls_reads_only_the_named_cuts_listings_and_runs_no_placing_job(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds rule 1's settle. Flips if the fulls leave no set position behind (the first change's pass then reads every
    cut's listing to re-derive it: 51 stray ``live.json`` reads a report at night size), or leave one recording no list
    place (the first pass then runs the placing jobs, up to 3 a table, that no steady pass runs): five cuts' fulls; the
    settle at their end makes the position, every table placed; the first change (VA) and the second (S07) each read
    only the named cut's listing, re-derive nothing, and run the same list jobs."""
    await _set_up(volume, night_parts)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    settled = await _settle(pool, lists, volume, copy, positions, _SET_CUTS)
    assert settled.created and settled.unfiled == () and settled.listings_read == len(_SET_CUTS)
    stored = await _stored(positions)
    assert stored is not None and set(stored) == set(SOURCES)
    for table, position in stored.items():
        recorded = RecordedPosition.parse(position)
        assert recorded.place is not None, f"{table}: the set's position records no list place"
        assert recorded.token == RecordedPosition.parse(volume.start[table]).token, "not the cuts' lowest position"
    passes: list[SetUpdate] = []
    for cut, geo in (("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)):
        if cut == "S07":
            volume.commit(RESULTS_TABLE, results_delta([("S07", geo)]))
        reading = _ReadsListings(volume)
        done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", writer=reading)
        assert not done.rederived and done.listings_read == 0, "the pass re-derived the set's position"
        assert done.named == (cut,)
        assert set(reading.cuts_read) == {cut}, f"listings read beyond the named cut: {reading.cuts_read}"
        (update,) = done.updates
        assert update.write is not None and update.write.wrote is Wrote.WRITTEN
        assert update.write.costs.delta_list_cost.jobs == 0, "the named cut ran list jobs of its own"
        assert await asyncio.to_thread(_deltas, volume, cut) == [[(cut, geo)]]
        passes.append(done)
    first, second = passes
    assert first.read_costs.delta_list_cost.jobs == second.read_costs.delta_list_cost.jobs, (
        "the first pass after the fulls ran placing jobs a steady pass does not"
    )


async def test_two_fulls_in_flight_while_a_third_replica_settles_make_no_position_until_both_land(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds rule 1, race (a). Flips if a third replica makes the set's position while two others are writing fulls of
    two cuts, or makes it from anything but the lowest cut once both land: S01 is listed at 10; replica x (pin 20)
    holds VA and replica y (pin 10) holds S07, each checked under its claim with no position to compare. The settle
    makes nothing while either has no file (naming them), nothing once VA alone has landed, and the lowest (10) once
    both have; S07's change in (10, 20] is then written."""
    cuts = ("VA", "S07", "S01")
    pin10 = dict(volume.start)
    await _full_at(volume, night_parts, "S01", pin10)
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    pin20 = _pin(volume)
    held = timedelta(seconds=30), timedelta(seconds=10)
    x = await volume.lease("pod-x").hold(cut_lease_key(CutKey(_SET, "VA")), ttl=held[0], renew_every=held[1])
    y = await volume.lease("pod-y").hold(cut_lease_key(CutKey(_SET, "S07")), ttl=held[0], renew_every=held[1])
    async with x, y:
        assert await _checked(positions, "VA", NoFile(), pin20) is None, "a full was refused with no position"
        assert await _checked(positions, "S07", NoFile(), pin10) is None, "a full was refused with no position"
        before = await _settle(pool, lists, volume, copy, positions, cuts)
        assert not before.created and before.unfiled == ("VA", "S07")
        await _full_at(volume, night_parts, "VA", pin20)
        between = await _settle(pool, lists, volume, copy, positions, cuts)
        assert not between.created and between.unfiled == ("S07",)
        await _full_at(volume, night_parts, "S07", pin10)
    assert await _stored(positions) is None, "a position was made while a full was in flight"
    after = await _settle(pool, lists, volume, copy, positions, cuts)
    assert after.created and after.unfiled == ()
    stored = await _stored(positions)
    assert stored is not None
    for table, position in stored.items():
        assert RecordedPosition.parse(position).token == pin10[table], "the set's position is not its lowest cut's"
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", cuts)
    assert done.named == ("S07",)
    assert await asyncio.to_thread(_deltas, volume, "S07") == [[("S07", _S07_GEO)]], (
        "S07, the oldest full, skipped its change"
    )
    assert (
        await asyncio.to_thread(_deltas, volume, "VA") == [] and await asyncio.to_thread(_deltas, volume, "S01") == []
    )


async def test_a_full_claimed_before_the_position_exists_and_landing_after_it_is_never_below_it(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds rule 1's cap (clause i), race (b). VA is a state new to the set: replica y (pin 20) claims it at its first
    data and checks it with no position to compare; S07 and S01 are listed at 30 by a newer replica; replica r, whose
    copy is still at 10 and holds no VA yet, settles the set it knows (S07, S01). Flips if the position is made past
    r's own pin (taken from the newer listings, 30, it would lie past VA's full, which lands at 20 after it, and VA's
    next pass would skip its change in (20, 30])."""
    pin10 = dict(volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    pin20 = _pin(volume)
    assert await _checked(positions, "VA", NoFile(), pin20) is None, "a full was refused with no position"
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    pin30 = _pin(volume)
    for cut in ("S07", "S01"):
        await _full_at(volume, night_parts, cut, pin30)
    settled = await _settle(pool, lists, volume, copy, positions, ("S07", "S01"), wanted=pin10)
    assert settled.created
    stored = await _stored(positions)
    assert stored is not None
    for table, position in stored.items():
        assert not RecordedPosition.parse(position).is_past(RecordedPosition.parse(pin10[table])), (
            "the set's position was made past the settling replica's own copy"
        )
    await _full_at(volume, night_parts, "VA", pin20)
    await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07", "S01"))
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[1])]], (
        "VA's full landed below the set's position and its next pass skipped its change"
    )
    assert (
        await asyncio.to_thread(_deltas, volume, "S07") == [] and await asyncio.to_thread(_deltas, volume, "S01") == []
    )


async def test_a_full_landing_between_a_passs_read_and_its_claim_is_taken_or_refused_when_older(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds rule 2 and its clause ii, race (c). A pass reads the set's position, then a full of a cut the change names
    lands, then the pass claims the cut. First a newer replica's full of VA at the copy's pin (a reset's): its check
    passes, and the pass finds VA current, writes nothing for it and moves the set. Then a lagging replica's full of VA
    at an older pin: refused (``FullBelowSetError``; older than the set's position and than VA's own listing), nothing
    written, and the pass writes VA's next change from the set's read. Flips if the newer full is refused, the older
    one lands, or a change of VA is written twice or skipped."""
    cuts = ("VA", "S07")
    await _set_up(volume, night_parts, cuts)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    pin20 = _pin(volume)
    first = await _set_pass(pool, lists, volume, copy, positions, "pod-a", cuts)
    assert first.advanced
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    pin30 = _pin(volume)
    landed: list[Exception | None] = []

    async def newer() -> None:
        landed.append(await _checked(positions, "VA", await _standing(volume, "VA"), pin30))
        if landed[-1] is None:
            await _full_at(volume, night_parts, "VA", pin30, version=2)

    second = await _set_pass(
        pool, lists, volume, copy, positions, "pod-a", cuts, writer=_BeforeClaimRead(volume, "VA", newer)
    )
    assert landed == [None], f"a full at the copy's position was refused: {landed}"
    va = _by_cut(second)["VA"]
    assert va.outcome.outcome is Outcome.CURRENT and va.write is None, "the pass wrote over the full that landed"
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]]
    assert second.advanced and second.reached is not None and reaches(Recorded(reached=second.reached), pin30)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[2])]))
    older: list[Exception | None] = []

    async def lagging() -> None:
        older.append(await _checked(positions, "VA", await _standing(volume, "VA"), pin20))
        if older[-1] is None:
            await _full_at(volume, night_parts, "VA", pin20, version=3)

    third = await _set_pass(
        pool, lists, volume, copy, positions, "pod-a", cuts, writer=_BeforeClaimRead(volume, "VA", lagging)
    )
    assert len(older) == 1
    _refusal(older[0], "VA")
    va = _by_cut(third)["VA"]
    assert va.outcome.outcome is Outcome.ADVANCED and va.write is not None and not va.write.own_read
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])], [("VA", _MOVED_GEO[2])]]
    assert await asyncio.to_thread(_deltas, volume, "S07") == []


async def test_a_set_position_lost_and_made_again_lower_is_never_merged_back_up(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds clause iii(2), race (d). While the key lives the set's position is never lowered (rule 2: no full lands
    below it or below a cut's listing), so two passes' positions merge by the higher. The one lowering is a key lost and
    made again from the cuts' listings (S07's, untouched since its full: the volume's start). A pass that read the lost
    position (20) and claims VA after the key was made again must leave the new one standing, never merge its own
    (30) back over it; VA's change is written once. Fails today on the merge."""
    cuts = ("VA", "S07")
    await _set_up(volume, night_parts, cuts)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    first = await _set_pass(pool, lists, volume, copy, positions, "pod-a", cuts)
    assert first.advanced
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    key = set_position_key(_SET, prefix=SET_POSITION_PREFIX)
    remade = dict(volume.start)

    async def lost_and_made_again() -> None:
        await positions.delete(key=key)
        await positions.create(key=key, value=json.dumps(remade).encode())

    await _set_pass(
        pool, lists, volume, copy, positions, "pod-b", cuts, writer=_BeforeClaimRead(volume, "VA", lost_and_made_again)
    )
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])], [("VA", _MOVED_GEO[1])]], (
        "VA's change lost or twice"
    )
    assert await _stored(positions) == remade, (
        "a pass merged the position it read before the key was lost back over the one made again from the listings"
    )


async def test_a_full_landing_below_a_lost_position_while_a_pass_that_read_it_is_in_flight_loses_nothing(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds clause iii(1) and (2), and rule 1 for the key made again, race (e). The set's position stands at 20 (S07's
    listing; VA, new to the set, has no file yet); a pass reads it, VA named by its change in (20, 30]; then the key is
    lost and a lagging replica (pin 10) lands VA's full, with no position for rule 2 to compare; then the pass claims
    VA. Flips if the pass gives VA the set's range from 20 (skipping VA's change in (10, 20]) or writes the lost
    position back: VA's one version holds both changes, the key stays absent, and the next pass makes it again from
    the listings (re-derived) and moves it to the copy's position. Fails today on the skip."""
    pin10 = dict(volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    pin20 = _pin(volume)
    await _full_at(volume, night_parts, "S07", pin20)
    await _hold_at(positions, pin20)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    key = set_position_key(_SET, prefix=SET_POSITION_PREFIX)
    refused: list[Exception | None] = []

    async def lagging_full() -> None:
        await positions.delete(key=key)
        refused.append(await _lands_unless_refused(volume, positions, night_parts, "VA", pin10))

    await _set_pass(
        pool,
        lists,
        volume,
        copy,
        positions,
        "pod-a",
        ("VA", "S07"),
        writer=_BeforeClaimRead(volume, "VA", lagging_full),
    )
    assert refused == [None], f"with no position to compare, VA's full was refused: {refused}"
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0]), ("VA", _MOVED_GEO[1])]], (
        "VA, listed below the position the pass read after the key was lost, skipped the changes between"
    )
    assert await _stored(positions) is None, "a pass wrote back the position it read before the key was lost"
    again = await _set_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"))
    assert again.rederived
    stored = await _stored(positions)
    assert stored is not None and reaches(Recorded(reached=stored), _pin(volume))
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0]), ("VA", _MOVED_GEO[1])]]


async def test_a_state_new_to_a_set_with_a_position_gets_no_full_older_than_it_and_loses_nothing(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Holds rule 2, race (f). The set (S07, S01) stands at 30; VA's state joins it (its first data at 20). A lagging
    replica's full of VA at 20 is refused (``FullBelowSetError``), nothing written; while VA has no file a pass naming
    it holds the set's position; the full at the copy's pin (40) lands; VA's next change is read from VA's own listing
    and written alone. Flips if the older full lands, the set moves past VA while it has no file, or a change of VA is
    skipped or written twice."""
    cuts = ("VA", "S07", "S01")
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    pin20 = _pin(volume)
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    pin30 = _pin(volume)
    for cut in ("S07", "S01"):
        await _full_at(volume, night_parts, cut, pin30)
    await _hold_at(positions, pin30)
    _refusal(await _checked(positions, "VA", NoFile(), pin20), "VA")
    assert isinstance(await _standing(volume, "VA"), NoFile)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    pin40 = _pin(volume)
    held = await _set_pass(pool, lists, volume, copy, positions, "pod-a", cuts)
    va = _by_cut(held)["VA"]
    assert va.write is not None and va.write.wrote is Wrote.NO_FILE
    assert not held.advanced and await _stored(positions) == pin30, "the set moved past VA while it had no file"
    assert await _checked(positions, "VA", NoFile(), pin40) is None, "a full at the copy's pin was refused"
    await _full_at(volume, night_parts, "VA", pin40)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[2])]))
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", cuts)
    va = _by_cut(done)["VA"]
    assert va.write is not None and va.write.wrote is Wrote.WRITTEN and va.write.own_read
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[2])]], (
        "VA's change after its full was skipped or doubled"
    )
    assert (
        await asyncio.to_thread(_deltas, volume, "S07") == [] and await asyncio.to_thread(_deltas, volume, "S01") == []
    )
    assert done.reached is not None and reaches(Recorded(reached=done.reached), _pin(volume))


# -- a floor that is only a quiet mark (cobalt dev round 3, 2026-12-10) ------------------------------------------------
#
# One replica's copy held quiet tables at the mark it loaded while the writer advanced their marks past them with no
# record of their own; the other replica's cuts lifted the sets to the newer mark, and 251 fulls were refused on the
# first though no row differed. Given the epoch log, ``check_full`` counts a floor past the pin only when the table may
# have a record of its own past the pin.

#: a table outside the set: its records move the log's head past the set's quiet tables
_ELSEWHERE: Final = "elsewhere"


class _NewestLog:
    """the epoch log's keyed read of each table's newest record (``EpochLogNewest``) over a ``MovedLog``, each read's
    tables recorded."""

    def __init__(self, log: MovedLog) -> None:
        self.log = log
        self.reads: list[tuple[str, ...]] = []

    async def newest_epochs(self, tables: Sequence[str]) -> tuple[ChangeLogState | None, dict[str, int]]:
        self.reads.append(tuple(tables))
        state = ChangeLogState(
            first_seq=self.log.first, last_seq=self.log.seq, bytes=0, max_bytes=None, incarnation=INCARNATION
        )
        newest = {
            table: max((seq for seq, record in self.log.records.items() if record.table == table), default=0)
            for table in tables
        }
        return state, newest


def _quiet_set() -> tuple[MovedLog, dict[str, str], dict[str, str]]:
    """a log with one record of each set table, a replica's pin at its head, then two records of a table outside the
    set: the set's position the other replica lifted every table to (a quiet mark, no record of the tables' own)."""
    log = MovedLog()
    for table in SOURCES:
        log.add(table, rows=[ChangedRow(ids=["x"])])
    pin = dict.fromkeys(SOURCES, log.head())
    log.add(_ELSEWHERE, rows=[ChangedRow(ids=["x"])])
    log.add(_ELSEWHERE, rows=[ChangedRow(ids=["x"])])
    return log, pin, dict.fromkeys(SOURCES, log.head())


async def _checked_by_log(
    positions: FakeKvBucket, reached: Mapping[str, str], reader: _NewestLog
) -> FullBelowSetError | None:
    """rule 2's check with the epoch log, for VA with no file: None when the full may be written, else the refusal."""
    try:
        await _cut_updates.check_full(
            cast(KvBucketLike, positions),
            _spec("VA"),
            NoFile(),
            dict(reached),
            position_prefix=SET_POSITION_PREFIX,
            reader=reader,
        )
    except FullBelowSetError as error:
        return error
    return None


async def test_a_full_pinned_below_a_quiet_mark_with_no_record_of_its_tables_between_is_accepted(
    positions: FakeKvBucket,
) -> None:
    """Flips if a full whose pin is below the set's position only by a quiet mark is refused: every set table's newest
    record is at the pin, the set's position past it by records of another table alone. One keyed read of the floor's
    tables, nothing else. Fails on the code before it: 251 such fulls refused on cobalt dev 2026-12-10."""
    log, pin, floor = _quiet_set()
    await _hold_at(positions, floor)
    reader = _NewestLog(log)
    assert await _checked_by_log(positions, pin, reader) is None, "a full reaching the same rows was refused"
    assert reader.reads == [tuple(SOURCES)], "not one keyed read of the floor's tables"


async def test_a_full_pinned_below_a_record_of_its_table_is_still_refused(positions: FakeKvBucket) -> None:
    """Flips if the floor stops counting where the table has a record of its own between the pin and the floor: a
    record of LSF between them refuses LSF's full exactly as before, its floor named."""
    log, pin, _ = _quiet_set()
    lsf_pin = {LSF_TABLE: pin[LSF_TABLE]}
    log.add(LSF_TABLE, rows=[ChangedRow(ids=["x"])])
    log.add(_ELSEWHERE, rows=[ChangedRow(ids=["x"])])
    floor = {LSF_TABLE: log.head()}
    await _hold_at(positions, floor)
    refused = await _checked_by_log(positions, lsf_pin, _NewestLog(log))
    _refusal(refused, "VA")
    assert isinstance(refused, FullBelowSetError)
    assert dict(refused.floor) == floor and dict(refused.reached) == lsf_pin


async def test_a_refusal_over_quiet_and_moved_tables_names_only_the_table_with_a_record_between(
    positions: FakeKvBucket,
) -> None:
    """Flips if a quiet table is named in a refusal, or a table with a record of its own between pin and floor is let
    through beside it: results has a record between, the other set tables none; refused, results alone named."""
    log, pin, _ = _quiet_set()
    log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.add(_ELSEWHERE, rows=[ChangedRow(ids=["x"])])
    floor = dict.fromkeys(SOURCES, log.head())
    await _hold_at(positions, floor)
    refused = await _checked_by_log(positions, pin, _NewestLog(log))
    _refusal(refused, "VA")
    assert isinstance(refused, FullBelowSetError)
    assert dict(refused.floor) == {RESULTS_TABLE: floor[RESULTS_TABLE]}, refused.floor


class _WalkedLog(_NewestLog):
    """the epoch log's keyed reads with its walk of one table's records too (``EpochChangeReader``), each walk recorded
    with the records it handed back: a walk is complete when it reaches the record asked, as 3tears' own walk is."""

    def __init__(self, log: MovedLog) -> None:
        super().__init__(log)
        self.walks: list[tuple[str, str, str]] = []
        self.handed = 0

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        record = self.log.records.get(int(token.rpartition(":")[2]))
        return record if record is not None and record.table == table_name else None

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple([await self.change(table_name, token) for token in tokens])

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        self.walks.append((table_name, after, upto))
        low, high = int(after.rpartition(":")[2]), int(upto.rpartition(":")[2])
        found = tuple(
            record
            for seq, record in sorted(self.log.records.items())
            if low < seq <= high and record.table == table_name
        )
        self.handed += len(found)
        complete = bool(found) and int(found[-1].token.rpartition(":")[2]) >= high
        return EpochWalk(changes=found, complete=complete, reason="record_dropped")


def _written_after_the_floor(log: MovedLog, table: str, *, reset: bool = False) -> str:
    """the set's position at the log's head now (a quiet mark), then ``table`` written again past it, six records on
    (dev replay 2026-12-12: mark 704263, the table's next record 704269); answers the position."""
    floor = log.head()
    for _ in range(5):
        log.add(_ELSEWHERE, rows=[ChangedRow(ids=["x"])])
    if reset:
        log.add(table, whole_table=True, reason=RESET_REASON)
    else:
        log.add(table, rows=[ChangedRow(ids=["x"])])
    return floor


async def test_a_full_pinned_below_a_quiet_mark_whose_table_was_written_after_it_is_accepted(
    positions: FakeKvBucket,
) -> None:
    """Flips if a full pinned below the set's position only by a quiet mark is refused because its table was written
    again after the mark (its newest record past the floor): no record of the table lies between the pin and the
    floor, so the full reaches the same rows. One walk of the table's own records since the pin, its newest read by
    key before and after. Fails on the code before it (dev replay 2026-12-12)."""
    log, pin, _ = _quiet_set()
    lsf_pin = {LSF_TABLE: pin[LSF_TABLE]}
    floor = {LSF_TABLE: _written_after_the_floor(log, LSF_TABLE)}
    await _hold_at(positions, floor)
    reader = _WalkedLog(log)
    assert await _checked_by_log(positions, lsf_pin, reader) is None, "a full reaching the same rows was refused"
    assert reader.walks == [(LSF_TABLE, pin[LSF_TABLE], log.head())] and reader.handed == 1
    assert reader.reads == [(LSF_TABLE,), (LSF_TABLE,)]


async def test_a_full_pinned_below_a_record_of_its_table_and_written_after_the_floor_is_still_refused(
    positions: FakeKvBucket,
) -> None:
    """Flips if a record of the table between the pin and the floor is passed over because the table was also written
    after the floor: the walk finds it, and the full is refused as before, its floor named."""
    log, pin, _ = _quiet_set()
    lsf_pin = {LSF_TABLE: pin[LSF_TABLE]}
    log.add(LSF_TABLE, rows=[ChangedRow(ids=["x"])])
    floor = {LSF_TABLE: _written_after_the_floor(log, LSF_TABLE)}
    await _hold_at(positions, floor)
    refused = await _checked_by_log(positions, lsf_pin, _WalkedLog(log))
    _refusal(refused, "VA")
    assert isinstance(refused, FullBelowSetError) and dict(refused.floor) == floor


async def test_a_full_pinned_below_a_quiet_mark_whose_table_was_reset_after_it_is_still_refused(
    positions: FakeKvBucket,
) -> None:
    """Flips if a reset of the table after the floor is taken for a later write: its rollup may have removed a record
    between the pin and the floor that nothing names, so the full is refused as before."""
    log, pin, _ = _quiet_set()
    lsf_pin = {LSF_TABLE: pin[LSF_TABLE]}
    floor = {LSF_TABLE: _written_after_the_floor(log, LSF_TABLE, reset=True)}
    await _hold_at(positions, floor)
    refused = await _checked_by_log(positions, lsf_pin, _WalkedLog(log))
    _refusal(refused, "VA")


# -- a floor lifted to a quiet head, only cleanup between (cobalt dev 2026-12-16) --------------------------------------
#
# demographic_analysis and race_detail's set positions were lifted to a quiet-moved full's token (:1050283, the log's
# head, another table's record); every replica's pin stayed at the copy's data mark (:945032), and between them lay only
# quiet-time cleanup's records (old ones naming no newest data record, then ones that do), the log aged past the pin.
# 306 cuts refused every minute. Built with the hub's own log (``EpochGenerationSource``/``Reader`` over the memory
# bus) and the writer's own list round, so the records are as the hub writes them.

#: the floor quiet-time cleanup's records were worked out against (any row epoch)
_QUIET_CLEANUP_FLOOR: Final = 7


async def _listed_by_the_writer(root: Path, bus: FakeNatsClient, table: str) -> None:
    """the writer's list round over every record of ``table`` the log holds, with the writer's own calls (as
    ``test_delta_fold``'s of the same name)."""
    state = await bus.change_log(EPOCH_CHANGES_BUCKET).state()
    assert state is not None
    front = f"{state.incarnation}:{max(state.held_from - 1, 0)}"
    begin_delta_list_job(str(root), (table,))
    head = as_the_pool(delta_list_head_job, str(root), table, state.incarnation)
    position, through = (0, front) if head is None else (head[0], head[1])
    now = await EpochGenerationSource(bus).current(table)
    walk = await EpochGenerationReader(bus).changes_after(table, through, now)
    assert walk.complete, walk
    as_the_pool(
        append_delta_list_job,
        str(root),
        table,
        state.incarnation,
        front,
        tuple(await delta_list_entries(position + 1, walk.changes)),
    )


async def _lifted_to_a_quiet_head(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, data_between: bool = False, listed: bool = False
) -> tuple[FakeNatsClient, str, str]:
    """2026-12-16 dev's state for LSF: a write (the copy's data mark, the pin), then cleanup's records only (two a hub
    built before ``newest_data`` wrote, then two a restarted hub wrote, which copy the old one forward), then records of
    another table, the set's position at the head (a quiet mark). ``data_between``: a real write of LSF among the
    cleanup records. ``listed``: one more cleanup record past the floor, and the writer listed LSF's records. Answers
    the bus, the pin and the floor."""
    bus = FakeNatsClient()
    hub = EpochGenerationSource(bus)
    await hub.advance_with_change(LSF_TABLE, [ChangedRow(ids=["TX", "0"])])
    pin = await hub.advance_with_change(LSF_TABLE, [ChangedRow(ids=["TX", "1"])])
    with monkeypatch.context() as old_hub:
        # a hub built before the field: its cleanup records name no newest data record
        old_hub.setattr(epoch_generation, "epoch_body_naming_data", lambda body, newest_data: body)
        for _ in range(2):
            await hub.advance_with_change(LSF_TABLE, [ChangedRow(ids=["TX", "0"])], cleanup_floor=_QUIET_CLEANUP_FLOOR)
    restarted = EpochGenerationSource(bus)
    if data_between:
        await restarted.advance_with_change(LSF_TABLE, [ChangedRow(ids=["NC", "0"])])
    for _ in range(2):
        await restarted.advance_with_change(
            LSF_TABLE, [ChangedRow(ids=["TX", "0"])], cleanup_floor=_QUIET_CLEANUP_FLOOR
        )
    await restarted.advance_with_change(_ELSEWHERE, [ChangedRow(ids=["x"])])
    floor = await restarted.advance_with_change(_ELSEWHERE, [ChangedRow(ids=["x"])])
    if listed:
        # quiet-time cleanup goes on past the floor, and the writer lists it: the list's newest entry is past the floor
        await restarted.advance_with_change(
            LSF_TABLE, [ChangedRow(ids=["TX", "0"])], cleanup_floor=_QUIET_CLEANUP_FLOOR
        )
        await _listed_by_the_writer(root, bus, LSF_TABLE)
    return bus, pin, floor


async def _age_past_the_pin(bus: FakeNatsClient, floor: str) -> None:
    """the log's retention passes the pin: every record before the floor's (another table's) leaves it."""
    bus.change_log(EPOCH_CHANGES_BUCKET).age_out(int(floor.rpartition(":")[2]) - 1)


async def _checked_by_the_hub_log(
    positions: FakeKvBucket, bus: FakeNatsClient, pin: str, floor: str, root: Path, lists: ProcessWorkers
) -> FullBelowSetError | None:
    """rule 2's check of VA's full pinned at ``pin`` under a set position at ``floor``, with the hub's log and the
    durable lists: None when the full may be written, else the refusal."""
    await _hold_at(positions, {LSF_TABLE: floor})
    try:
        await _cut_updates.check_full(
            cast(KvBucketLike, positions),
            _spec("VA"),
            NoFile(),
            {LSF_TABLE: pin},
            position_prefix=SET_POSITION_PREFIX,
            reader=EpochGenerationReader(bus),
            list_root=root,
            list_workers=lists,
        )
    except FullBelowSetError as error:
        return error
    return None


async def test_a_full_pinned_at_its_data_mark_below_a_quiet_head_with_only_cleanup_between_is_written(
    tmp_path: Path, positions: FakeKvBucket, lists: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if quiet-time cleanup's records between a full's pin and a set position lifted to a quiet head count as
    writes: they change no row a reader sees (the data marks pass them), old ones naming no newest data record as
    well. The log still covers the pin: one walk of the table's own records vouches. Fails on the code before it (cobalt
    dev 2026-12-16: 306 cuts refused every minute)."""
    bus, pin, floor = await _lifted_to_a_quiet_head(tmp_path, monkeypatch)
    assert await _checked_by_the_hub_log(positions, bus, pin, floor, tmp_path, lists) is None


async def test_a_full_pinned_below_a_quiet_head_the_log_aged_past_is_written_from_the_durable_list(
    tmp_path: Path, positions: FakeKvBucket, lists: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a full pinned at its data mark, the log aged past the pin and only cleanup's records listed between
    the pin and the set's quiet position, is refused: the durable list, read from the pin's place, says nothing was
    written. Fails on the code before it (dev 2026-12-16: the log's front past :945033)."""
    bus, pin, floor = await _lifted_to_a_quiet_head(tmp_path, monkeypatch, listed=True)
    await _age_past_the_pin(bus, floor)
    assert await _checked_by_the_hub_log(positions, bus, pin, floor, tmp_path, lists) is None


@pytest.mark.parametrize("aged", [False, True], ids=["log-covers", "log-aged-list-covers"])
async def test_a_full_pinned_below_a_write_among_the_cleanup_records_is_still_refused(
    tmp_path: Path, positions: FakeKvBucket, lists: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, aged: bool
) -> None:
    """Flips if a real write of the table between the pin and the floor is passed over with the cleanup records around
    it, whether the log's walk or the durable list finds it: the full is refused, its floor named."""
    bus, pin, floor = await _lifted_to_a_quiet_head(tmp_path, monkeypatch, data_between=True, listed=aged)
    if aged:
        await _age_past_the_pin(bus, floor)
    refused = await _checked_by_the_hub_log(positions, bus, pin, floor, tmp_path, lists)
    _refusal(refused, "VA")
    assert isinstance(refused, FullBelowSetError) and dict(refused.floor) == {LSF_TABLE: floor}


async def test_a_full_pinned_below_a_quiet_head_the_log_aged_past_with_no_list_is_still_refused(
    tmp_path: Path, positions: FakeKvBucket, lists: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a span the log aged past and no durable list covers is vouched for: nothing can say what lay between
    the pin and the floor, so the full is refused loudly, its floor named (late, never wrong)."""
    bus, pin, floor = await _lifted_to_a_quiet_head(tmp_path, monkeypatch)
    await _age_past_the_pin(bus, floor)
    refused = await _checked_by_the_hub_log(positions, bus, pin, floor, tmp_path, lists)
    _refusal(refused, "VA")
    assert isinstance(refused, FullBelowSetError) and dict(refused.floor) == {LSF_TABLE: floor}


def _published_data_mark(root: Path, floor: str, data: str) -> None:
    """the writer's quiet move of LSF: a full at ``floor`` saying the table's newest data record at or before it is
    ``data`` (``FullTable.data_mark``). Blocking."""
    publish_full_manifest(root, term=1, tables={LSF_TABLE: FullTable(version=floor, data_mark=(floor, data))})


async def test_a_refusal_the_log_aged_past_with_no_list_ends_when_the_writer_publishes_the_tables_data_mark(
    tmp_path: Path, positions: FakeKvBucket, lists: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a full refused for a span the log aged past and no durable list covers stays refused once the writer
    publishes its quiet-moved full with the table's data mark at the pin (the mark copies already start from): the
    current manifest, read by name in a worker, says no data record lies between the pin and the set's floor, and the
    full is written. Fails on the code before it: refused every minute for good (cobalt dev 2026-12-16)."""
    bus, pin, floor = await _lifted_to_a_quiet_head(tmp_path, monkeypatch)
    await _age_past_the_pin(bus, floor)
    _refusal(await _checked_by_the_hub_log(positions, bus, pin, floor, tmp_path, lists), "VA")
    await asyncio.to_thread(_published_data_mark, tmp_path, floor, pin)
    assert await _checked_by_the_hub_log(positions, bus, pin, floor, tmp_path, lists) is None


@pytest.mark.parametrize("mark", ["data-past-the-pin", "floor-below-the-sets"])
async def test_a_data_mark_that_does_not_cover_the_span_still_refuses(
    tmp_path: Path, positions: FakeKvBucket, lists: ProcessWorkers, monkeypatch: pytest.MonkeyPatch, mark: str
) -> None:
    """Flips if the writer's data mark vouches a span it does not cover: a mark past the pin (a write between) or a
    full whose floor is below the set's floor refuses the full loudly, its floor named."""
    bus, pin, floor = await _lifted_to_a_quiet_head(tmp_path, monkeypatch, data_between=True)
    await _age_past_the_pin(bus, floor)
    incarnation, _, count = pin.rpartition(":")
    if mark == "data-past-the-pin":
        await asyncio.to_thread(_published_data_mark, tmp_path, floor, f"{incarnation}:{int(count) + 3}")
    else:
        below = f"{incarnation}:{int(floor.rpartition(':')[2]) - 1}"
        await asyncio.to_thread(_published_data_mark, tmp_path, below, pin)
    refused = await _checked_by_the_hub_log(positions, bus, pin, floor, tmp_path, lists)
    _refusal(refused, "VA")
    assert isinstance(refused, FullBelowSetError) and dict(refused.floor) == {LSF_TABLE: floor}


# -- one walk a move (cobalt dev 2026-12-16) ---------------------------------------------------------------------------
#
# After a cold start every claimed cut's full check of one move walked the same span (pin :945032 to head :1050406, about
# 100k cleanup records) and judged it on the loop: 72 stalls in 2 minutes. Given the move's ``QuietSpans``, the span is
# walked once and every other cut's check answered from it. Looked up when the test runs, so the module imports on the
# code before it.

#: the cuts of one move whose fulls are checked at one pin under one set position
_MOVE_CUTS: Final = ("VA", "MD", "TX", "NC", "GA", "PA")


async def _move_checked(
    positions: FakeKvBucket, reached: Mapping[str, str], reader: _WalkedLog
) -> list[FullBelowSetError | None]:
    """rule 2's check of every cut of :data:`_MOVE_CUTS`, together as a move's claims run them, sharing one move's
    answers: per cut, None when its full may be written, else its refusal."""
    spans = _delta_list.QuietSpans()

    async def checked(cut: str) -> FullBelowSetError | None:
        try:
            await _cut_updates.check_full(
                cast(KvBucketLike, positions),
                _spec(cut),
                NoFile(),
                dict(reached),
                position_prefix=SET_POSITION_PREFIX,
                reader=reader,
                spans=spans,
            )
        except FullBelowSetError as error:
            return error
        return None

    done = list(await asyncio.gather(*(checked(cut) for cut in _MOVE_CUTS)))
    # and once more after the move's claims ran: answered from the same run
    done.append(await checked(_MOVE_CUTS[0]))
    assert spans.runs == 1 and spans.shared == len(_MOVE_CUTS), (spans.runs, spans.shared)
    return done


async def test_a_moves_fulls_at_one_pin_and_floor_walk_the_log_once(positions: FakeKvBucket) -> None:
    """Flips if each of a move's fulls pinned below its set's quiet position walks the table's records for itself:
    six cuts' checks (and a seventh after) at one pin and floor make one walk and one pair of keyed reads, and every
    one is written, as each alone is. Fails on the code before it (cobalt dev 2026-12-16: a walk of ~100k records a
    cut)."""
    log, pin, _ = _quiet_set()
    lsf_pin = {LSF_TABLE: pin[LSF_TABLE]}
    floor = {LSF_TABLE: _written_after_the_floor(log, LSF_TABLE)}
    await _hold_at(positions, floor)
    reader = _WalkedLog(log)
    assert await _move_checked(positions, lsf_pin, reader) == [None] * (len(_MOVE_CUTS) + 1)
    assert reader.walks == [(LSF_TABLE, pin[LSF_TABLE], log.head())], reader.walks
    assert reader.reads == [(LSF_TABLE,), (LSF_TABLE,)], reader.reads


async def test_a_moves_fulls_below_a_record_of_their_table_are_each_refused_from_one_walk(
    positions: FakeKvBucket,
) -> None:
    """Flips if the shared answer lets a full through that its own check refuses: a record of the table between the
    pin and the floor refuses every cut's full, its floor named, from one walk."""
    log, pin, _ = _quiet_set()
    lsf_pin = {LSF_TABLE: pin[LSF_TABLE]}
    log.add(LSF_TABLE, rows=[ChangedRow(ids=["x"])])
    floor = {LSF_TABLE: _written_after_the_floor(log, LSF_TABLE)}
    await _hold_at(positions, floor)
    reader = _WalkedLog(log)
    refused = await _move_checked(positions, lsf_pin, reader)
    assert all(isinstance(each, FullBelowSetError) and dict(each.floor) == floor for each in refused), refused
    assert len(reader.walks) == 1, reader.walks


# -- one manifest read a move (2026-12-16, the review of the quiet-check fallback) -------------------------------------
#
# A full's check the quiet rule refused reads the writer's data mark in the current full (``_past_the_data_marks``): the
# manifest decoded in a worker. Each refused cut of a move read it for itself, so a move stranded on a span nothing else
# answers paid one decode a refused cut. Given the move's ``QuietSpans`` it is read once a move.

#: the worker jobs that decode the current full manifest for a check, by name
_MANIFEST_JOBS: Final = frozenset({"full_data_marks", "every_full_data_mark"})


class _ManifestCounted(ProcessWorkers):
    """the lists' workers, counting each job that decoded the current full manifest."""

    def __init__(self) -> None:
        super().__init__(workers=1, name=_LISTS)
        self.decodes = 0

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        if getattr(job, "__name__", "") in _MANIFEST_JOBS:
            self.decodes += 1
        return await super().run(job, *args, inline=inline)


@pytest.fixture
async def counted_lists() -> AsyncIterator[_ManifestCounted]:
    made = _ManifestCounted()
    yield made
    await made.close()


async def _move_checked_by_the_hub_log(
    positions: FakeKvBucket, bus: FakeNatsClient, pin: str, floor: str, root: Path, lists: ProcessWorkers
) -> list[FullBelowSetError | None]:
    """rule 2's check of every cut of :data:`_MOVE_CUTS` pinned at ``pin`` under a set position at ``floor``, with the
    hub's log and the durable lists, together as a move's claims run them sharing one move's answers, then once more
    after: per cut, None when its full may be written, else its refusal."""
    await _hold_at(positions, {LSF_TABLE: floor})
    spans = _delta_list.QuietSpans()

    async def checked(cut: str) -> FullBelowSetError | None:
        try:
            await _cut_updates.check_full(
                cast(KvBucketLike, positions),
                _spec(cut),
                NoFile(),
                {LSF_TABLE: pin},
                position_prefix=SET_POSITION_PREFIX,
                reader=EpochGenerationReader(bus),
                list_root=root,
                list_workers=lists,
                spans=spans,
            )
        except FullBelowSetError as error:
            return error
        return None

    done = list(await asyncio.gather(*(checked(cut) for cut in _MOVE_CUTS)))
    done.append(await checked(_MOVE_CUTS[0]))
    return done


async def test_a_moves_refused_cuts_decode_the_current_full_manifest_once(
    tmp_path: Path, positions: FakeKvBucket, counted_lists: _ManifestCounted, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if each refused cut of one move decodes the current full manifest for itself: a move of seven checks
    (six together, one after) stranded on a span the log aged past and no list covers decodes it once, and every one
    is still refused, its floor named. Fails on the code before it: seven decodes, one a refused cut."""
    bus, pin, floor = await _lifted_to_a_quiet_head(tmp_path, monkeypatch)
    await _age_past_the_pin(bus, floor)
    refused = await _move_checked_by_the_hub_log(positions, bus, pin, floor, tmp_path, counted_lists)
    assert all(isinstance(each, FullBelowSetError) and dict(each.floor) == {LSF_TABLE: floor} for each in refused)
    assert counted_lists.decodes == 1, f"{counted_lists.decodes} manifest decodes for one move"


async def test_a_moves_cuts_let_through_by_the_writer_s_data_mark_decode_the_manifest_once(
    tmp_path: Path, positions: FakeKvBucket, counted_lists: _ManifestCounted, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the shared read changes a verdict: with the writer's data mark at the pin published, every cut of the
    move is written, from one decode of the manifest."""
    bus, pin, floor = await _lifted_to_a_quiet_head(tmp_path, monkeypatch)
    await _age_past_the_pin(bus, floor)
    await asyncio.to_thread(_published_data_mark, tmp_path, floor, pin)
    written = await _move_checked_by_the_hub_log(positions, bus, pin, floor, tmp_path, counted_lists)
    assert written == [None] * (len(_MOVE_CUTS) + 1)
    assert counted_lists.decodes == 1, f"{counted_lists.decodes} manifest decodes for one move"


async def test_a_failed_read_of_a_moves_data_marks_keeps_nothing() -> None:
    """Flips if a move's read of the data marks that failed is handed to the next asker: its askers are raised what it
    raised, and the next asker reads again; concurrent askers of one read share it."""
    spans = _delta_list.QuietSpans()
    reads: list[int] = []

    async def failing() -> Mapping[str, tuple[str | None, str | None]]:
        reads.append(1)
        await asyncio.sleep(0)
        raise OSError("the volume answered EIO")

    async def answering() -> Mapping[str, tuple[str | None, str | None]]:
        reads.append(2)
        await asyncio.sleep(0)
        return {LSF_TABLE: ("inc:5", "inc:3")}

    first = await asyncio.gather(*(spans.full_data_marks("/root", failing) for _ in range(3)), return_exceptions=True)
    assert all(isinstance(each, OSError) for each in first) and reads == [1]
    again = await asyncio.gather(*(spans.full_data_marks("/root", answering) for _ in range(3)))
    assert again == [{LSF_TABLE: ("inc:5", "inc:3")}] * 3 and reads == [1, 2]
    assert spans.marks_read == 2


# -- a failed cut's record (the owner, 2026-12-09) ---------------------------------------------------------------------
#
# The design: "A failed cut's record" in this module's subject, ``cut_updates``' module docstring. A cut whose own
# build failed no longer holds its set's position: one key beside the position records it, the set moves on, and the
# cut is built whole when its own data moves. The record's names are looked up when a test runs (``_failed``), so this
# module imports before they exist.

#: the caller's code identity every pass below runs as
_CODE: Final = "build-1"


def _failed(name: str) -> Any:
    """a name of ``threetears.core.collections.failed_cuts``, looked up when the test runs: until it is built, the test
    fails here, saying which."""
    try:
        module = importlib.import_module("threetears.core.collections.failed_cuts")
    except ImportError:
        pytest.fail("not built yet: threetears.core.collections.failed_cuts (a failed cut's record)")
    found = getattr(module, name, None)
    if found is None:
        pytest.fail(f"not built yet: threetears.core.collections.failed_cuts.{name}")
    return found


def _counted(metric: str) -> float:
    return REGISTRY.get_sample_value(metric) or 0.0


async def _record_of(positions: FakeKvBucket, cut: str) -> Any:
    """the cut's failed record as its key holds it (``read_failed``); None when absent."""
    read_failed = _failed("read_failed")
    return await read_failed(cast(KvBucketLike, positions), CutKey(_SET, cut), prefix=FAILED_CUT_PREFIX)


async def _code_pass(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    pod: str,
    cuts: Sequence[str],
    *,
    choices: VersionChoices | None = None,
    writer: FileSetWriter | None = None,
) -> SetUpdate:
    """a set's pass as a caller that names its code runs it (``update_set(code=)``)."""
    at = _at(pool, lists, volume, copy)
    with copy.store.lease(at.copy.version):
        return await update_set(
            cast(KvBucketLike, positions),
            volume.lease(pod),
            volume.writer() if writer is None else writer,
            at,
            [_spec(cut) for cut in cuts],
            concurrency=2,
            position_prefix=SET_POSITION_PREFIX,
            choices=choices,
            code=_CODE,
            failed_prefix=FAILED_CUT_PREFIX,
        )


def _failing(cut: str, version: int) -> VersionChoices:
    """choices under which ``cut``'s delta fails in its own work (its computed tables raise, after its rows are read)
    at ``version``; every other cut takes the defaults."""

    async def raising(moved: Any) -> ComputedTables:
        raise LookupError("a group's inputs cannot be read by key")

    async def choices(key: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        return VersionChoice(version=version, computed=raising) if key.cut == cut else VersionChoice()

    return choices


async def _va_failed(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> SetUpdate:
    """VA and S07 at the volume's start, the set there; VA's change written by a pass whose VA build fails."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    return await _code_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=_failing("VA", 7))


async def test_a_failed_cuts_record_is_one_key_beside_the_sets_position_saying_cut_version_code_pin_and_why(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a cut whose own delta failed leaves no record, or one keyed or shaped other than the design says: its
    key ``file_set_failed.<set segments>.<cut>`` in the positions bucket, its value the cut, the version it failed at,
    the caller's code, the copy position the build was pinned at, when, and the failure's type name; counted once and
    logged as an error."""
    failed_cut_key = _failed("failed_cut_key")
    assert failed_cut_key(CutKey("a/b", "VA"), prefix=FAILED_CUT_PREFIX) == "file_set_failed.a.b.VA"
    recorded = _counted("file_set_cut_failed_recorded_total")
    done = await _va_failed(pool, lists, volume, copy, positions, night_parts)
    va = _by_cut(done)["VA"]
    assert va.outcome.outcome is Outcome.FAILED and isinstance(va.error, LookupError)
    assert va.outcome.failed_by == _failed_by("CUT_WORK")
    entry = await positions.get_entry(key=failed_cut_key(CutKey(_SET, "VA"), prefix=FAILED_CUT_PREFIX))
    assert entry is not None, "no record for the failed cut"
    value = json.loads(entry[0])
    assert (value["cut"], value["version"], value["code"], value["error"]) == ("VA", 7, _CODE, "LookupError")
    assert value["pinned"] == dict(_pin(volume)) and isinstance(value["when"], str)
    assert len(entry[0]) < 512, "the record is not small"
    record = await _record_of(positions, "VA")
    assert (record.cut, record.version, record.code) == (CutKey(_SET, "VA"), 7, _CODE)
    assert va.failed == record, "the pass's result does not carry the record it left"
    assert _counted("file_set_cut_failed_recorded_total") - recorded == 1


def _failed_by(name: str) -> Any:
    from threetears.core.collections import cut_claims

    source = getattr(cut_claims, "FailedBy", None)
    if source is None:
        pytest.fail("not built yet: threetears.core.collections.cut_claims.FailedBy")
    return getattr(source, name)


async def test_a_failed_cut_no_longer_holds_the_set_and_is_not_named_again_until_its_own_keys_move(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a cut with a record holds the set's position at the pass's start (every later pass would read the
    range from before the failure again, sized by history), or is named again by a change that is not its own: the set
    moves to the copy's position past VA's failed change; S07's change is then read alone, one key row, and VA is
    neither named nor claimed."""
    done = await _va_failed(pool, lists, volume, copy, positions, night_parts)
    assert done.advanced and done.reached is not None, "the failed cut held the set's position"
    assert reaches(Recorded(reached=done.reached), _pin(volume))
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    after = await _code_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"))
    assert after.named == ("S07",), "the failed cut was named by a change not its own"
    assert after.read_costs.rows_read == 1, "the pass read past the new change: the range from before the failure"
    assert after.read_costs.delta_files_read == 1
    assert await asyncio.to_thread(_deltas, volume, "VA") == [] and await asyncio.to_thread(_deltas, volume, "S07") == [
        [("S07", _S07_GEO)]
    ]
    assert await _record_of(positions, "VA") is not None, "the record went without a success"


async def test_a_failed_cut_whose_own_keys_move_is_answered_whole_and_its_successful_full_clears_the_record(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a failed cut below the set's position is served a delta from the set's read (it would skip its failed
    change), or if its whole build's success leaves the record: VA's next change names it; the pass answers it
    ``Wrote.BEHIND`` with nothing written and nothing read from the copy; the caller's full at its pin lands (rule 2
    lets it) and ``clear_failed`` deletes the record, counted and logged; the next change of VA is a delta from the
    full."""
    clear_failed = _failed("clear_failed")
    await _va_failed(pool, lists, volume, copy, positions, night_parts)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    named = await _code_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"))
    va = _by_cut(named)["VA"]
    assert va.write is not None and va.write.wrote is _built_wrote("BEHIND"), va.write
    assert va.write.costs.rows_read == 0 and _files(volume, "VA", "d") == [], "a delta was served from the set's read"
    assert va.failed is not None, "the record was not handed to the caller with the cut"
    pin = _pin(volume)
    assert await _checked(positions, "VA", await _standing(volume, "VA"), pin) is None
    await _full_at(volume, night_parts, "VA", pin, version=8)
    cleared = _counted("file_set_cut_failed_cleared_total")
    assert await clear_failed(cast(KvBucketLike, positions), CutKey(_SET, "VA"), upto=pin, prefix=FAILED_CUT_PREFIX)
    assert await _record_of(positions, "VA") is None
    assert _counted("file_set_cut_failed_cleared_total") - cleared == 1
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[2])]))
    then = await _code_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    assert _by_cut(then)["VA"].write is not None and _written(_by_cut(then)["VA"])
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[2])]]


def _built_wrote(name: str) -> Wrote:
    found = getattr(Wrote, name, None)
    if found is None:
        pytest.fail(f"not built yet: Wrote.{name}")
    return cast(Wrote, found)


async def test_a_record_whose_cut_later_reached_its_pin_is_stale_and_the_pass_deletes_it(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a record outlives a success it did not hear of (another replica's full, written without reading it):
    VA's full at the copy's pin lands with the record left; the next pass naming VA finds its listing at or past the
    record's pin, deletes the record and writes VA's change as a delta."""
    await _va_failed(pool, lists, volume, copy, positions, night_parts)
    await _full_at(volume, night_parts, "VA", _pin(volume), version=8)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    cleared = _counted("file_set_cut_failed_cleared_total")
    done = await _code_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"))
    va = _by_cut(done)["VA"]
    assert va.write is not None and va.write.wrote is Wrote.WRITTEN, va.write
    assert await _record_of(positions, "VA") is None, "a stale record was kept"
    assert va.failed is None
    assert _counted("file_set_cut_failed_cleared_total") - cleared == 1
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[1])]]


async def test_a_writer_refusal_or_a_listing_read_failure_writes_no_record_and_holds_the_set_as_today(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a failure that is not the cut's own build writes a record (so the set would move past a cut whose
    state is unknown or that another replica has), or if the failure's source is not typed: a version the writer
    refuses is ``FailedBy.WRITER_REFUSAL``, a listing that cannot be read under the claim ``FailedBy.CLAIM_READ``;
    neither leaves a record, and the set stays where it was."""
    spec = _spec("VA")
    await volume.writer().write_full(
        spec, 5, {RESULTS_TABLE: _cut_rows(spec, night_parts["VA"])}, data_time=_T0, reached=volume.start
    )
    await _set_up(volume, night_parts, ("S07",))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))

    async def refused(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        return VersionChoice(version=3) if cut.cut == "VA" else VersionChoice()

    done = await _code_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=refused)
    va = _by_cut(done)["VA"]
    assert va.outcome.outcome is Outcome.FAILED and isinstance(va.error, ValueError)
    assert va.outcome.failed_by == _failed_by("WRITER_REFUSAL")
    assert await _record_of(positions, "VA") is None and va.failed is None
    assert await _stored(positions) == dict(volume.start), "a refused cut no longer holds the set"

    class _Unreadable(_CountingWriter):
        async def live_positions(self, set_name: str, cut: str) -> FileSetPositions | None:
            if cut == "VA":
                raise OSError("the volume is not readable")
            return await super().live_positions(set_name, cut)

    unread = _Unreadable(volume.root, workers=volume.writing, handoff=volume.store)
    again = await _code_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), writer=unread)
    va = _by_cut(again)["VA"]
    assert va.outcome.outcome is Outcome.FAILED and va.outcome.failed_by == _failed_by("CLAIM_READ")
    assert await _record_of(positions, "VA") is None
    assert await _stored(positions) == dict(volume.start)


class _FailingOtherwise(_CountingWriter):
    """3tears' writer, but VA's version write fails with a ``ValueError`` that is not "overtaken" (a change to a table
    the set does not declare, say): the cut's own write failing, not another replica's."""

    async def write_version(self, *args: Any, **kwargs: Any) -> FileSetVersion:
        spec = args[0] if args else kwargs["spec"]
        if spec.cut == "VA":
            raise ValueError("a change to table 'undeclared', which the set does not declare")
        return await super().write_version(*args, **kwargs)


async def test_only_an_overtaken_version_is_the_writers_refusal_any_other_value_error_is_the_cuts_failure(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if the writer's refusal is told by ``ValueError`` and not by ``VersionOvertakenError``: a version another
    replica overtook is ``FailedBy.WRITER_REFUSAL`` and leaves no record, while any other ``ValueError`` from the
    version write is the cut's own failed build (``FailedBy.CUT_WORK``), recorded as a failed cut as any build failure
    is. Before 2026-12-09 every ``ValueError`` was read as the refusal, so a write that failed for another reason
    recorded nothing and the cut was named again at every pass."""
    spec = _spec("VA")
    await volume.writer().write_full(
        spec, 5, {RESULTS_TABLE: _cut_rows(spec, night_parts["VA"])}, data_time=_T0, reached=volume.start
    )
    await _set_up(volume, night_parts, ("S07",))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))

    async def refused(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        return VersionChoice(version=3) if cut.cut == "VA" else VersionChoice()

    done = await _code_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=refused)
    va = _by_cut(done)["VA"]
    assert va.outcome.outcome is Outcome.FAILED and isinstance(va.error, VersionOvertakenError), va.error
    assert va.outcome.failed_by == _failed_by("WRITER_REFUSAL")
    assert await _record_of(positions, "VA") is None and va.failed is None

    otherwise = _FailingOtherwise(volume.root, workers=volume.writing, handoff=volume.store)
    again = await _code_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), writer=otherwise)
    va = _by_cut(again)["VA"]
    assert va.outcome.outcome is Outcome.FAILED, va.outcome
    assert isinstance(va.error, ValueError) and not isinstance(va.error, VersionOvertakenError), va.error
    assert va.outcome.failed_by == _failed_by("CUT_WORK"), "a writer error that is not an overtake was read as one"
    record = await _record_of(positions, "VA")
    assert record is not None, "the cut's failed write left no record"
    assert va.failed == record


async def test_two_replicas_failing_one_cut_at_one_version_leave_one_record_counted_once(
    positions: FakeKvBucket,
) -> None:
    """Flips if a second replica's failure of the same cut at the same version and code replaces the first's record
    (its ``when`` lost) or counts again, or if a newer version's failure does not replace it."""
    record_failed = _failed("record_failed")
    cut = CutKey(_SET, "VA")
    pinned = {RESULTS_TABLE: "inc:3"}
    positions_kv = cast(KvBucketLike, positions)
    recorded = _counted("file_set_cut_failed_recorded_total")
    first, second = await asyncio.gather(
        record_failed(positions_kv, cut, version=4, code=_CODE, pinned=pinned, error="E", prefix=FAILED_CUT_PREFIX),
        record_failed(positions_kv, cut, version=4, code=_CODE, pinned=pinned, error="E", prefix=FAILED_CUT_PREFIX),
    )
    assert first == second, "two records for one failure"
    assert _counted("file_set_cut_failed_recorded_total") - recorded == 1, "one failure counted twice"
    kept = await _record_of(positions, "VA")
    assert kept.when == first.when
    newer = await record_failed(
        positions_kv, cut, version=5, code=_CODE, pinned=pinned, error="E", prefix=FAILED_CUT_PREFIX
    )
    assert newer.version == 5 and (await _record_of(positions, "VA")).version == 5
    assert _counted("file_set_cut_failed_recorded_total") - recorded == 2


async def test_rule_1_and_a_lost_position_skip_a_recorded_cut(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a recorded cut blocks the set's position or pulls it back: a cut whose first full failed (no file, a
    record) does not stop ``settle_set`` creating the position from the other cuts; and a position lost after the set
    moved past VA's failure is re-derived from the cuts with no record, never from VA's old listing (which would read
    the range from before the failure again)."""
    record_failed = _failed("record_failed")
    await _set_up(volume, night_parts, ("S07", "S01"))
    await record_failed(
        cast(KvBucketLike, positions),
        CutKey(_SET, "VA"),
        version=1,
        code=_CODE,
        pinned=_pin(volume),
        error="E",
        prefix=FAILED_CUT_PREFIX,
    )
    settled = await _settle(pool, lists, volume, copy, positions, ("VA", "S07", "S01"))
    assert settled.created and settled.unfiled == (), "a recorded cut with no file blocked the position"
    await positions.delete(key=set_position_key(_SET, prefix=SET_POSITION_PREFIX))
    await positions.delete(key=_failed("failed_cut_key")(CutKey(_SET, "VA"), prefix=FAILED_CUT_PREFIX))
    # VA with a file at the start, failed past it; S07 and S01 moved on
    await _full_at(volume, night_parts, "VA", volume.start)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    failed = await _code_pass(
        pool, lists, volume, copy, positions, "pod-a", ("VA", "S07", "S01"), choices=_failing("VA", 7)
    )
    assert failed.advanced
    moved_on = _pin(volume)
    for cut in ("S07", "S01"):
        await _full_at(volume, night_parts, cut, moved_on, version=2)
    await positions.delete(key=set_position_key(_SET, prefix=SET_POSITION_PREFIX))
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    again = await _code_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07", "S01"))
    assert again.rederived and again.start == moved_on, "re-derived back to the failed cut's old listing"
    assert again.named == ("S07",) and again.read_costs.rows_read == 1


async def test_a_lost_record_with_a_lost_position_falls_back_to_today_and_loses_nothing(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a NATS restart (the bucket memory: the record and the position lost together) loses VA's failed
    change or proves anything past it: the position is re-derived from every listing, VA's included, so the next pass
    reads from VA's listing, names VA again and, its build working now, writes the failed change with the new one."""
    await _va_failed(pool, lists, volume, copy, positions, night_parts)
    positions.wipe()
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    done = await _code_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"))
    assert done.rederived and done.start == dict(volume.start), "re-derived past the failed cut's listing"
    assert done.named == ("VA", "S07")
    assert await asyncio.to_thread(_deltas, volume, "VA") == [[("VA", _MOVED_GEO[0])]], "the failed change was lost"
    assert await asyncio.to_thread(_deltas, volume, "S07") == [[("S07", _S07_GEO)]]


async def test_a_lost_record_with_the_position_kept_never_serves_a_delta_from_the_sets_read(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a cut below the set's position with no record (lost alone, by hand) takes its keys from the set's read
    (its failed change skipped, silently): it is answered ``Wrote.BEHIND``, nothing written, and with no record it
    holds the set's position as today."""
    done = await _va_failed(pool, lists, volume, copy, positions, night_parts)
    await positions.delete(key=_failed("failed_cut_key")(CutKey(_SET, "VA"), prefix=FAILED_CUT_PREFIX))
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    after = await _code_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"))
    va = _by_cut(after)["VA"]
    assert va.write is not None and va.write.wrote is _built_wrote("BEHIND"), va.write
    assert _files(volume, "VA", "d") == [], "a delta was served from the set's read"
    assert not after.advanced and await _stored(positions) == done.reached, "a cut below the set with no record let go"


async def test_a_pass_with_no_failed_cut_reads_one_record_key_a_named_cut_and_nothing_else_more(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if the record adds any read beyond the design's: a pass naming one cut of five reads the set's position
    (once, then once more under the cut's claim) and the named cut's record key once; no other cut's record, no
    listing of keys."""
    failed_cut_key = _failed("failed_cut_key")
    await _set_up(volume, night_parts)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    read: list[str] = []
    original = positions.get_entry

    async def counted(*, key: str) -> tuple[bytes, int] | None:
        read.append(key)
        return await original(key=key)

    monkeypatch.setattr(positions, "get_entry", counted)
    done = await _code_pass(pool, lists, volume, copy, positions, "pod-a", _SET_CUTS)
    assert done.named == ("VA",)
    position = set_position_key(_SET, prefix=SET_POSITION_PREFIX)
    assert sorted(read) == sorted([position, position, failed_cut_key(CutKey(_SET, "VA"), prefix=FAILED_CUT_PREFIX)]), (
        read
    )


async def _failed_names(positions: FakeKvBucket) -> list[str]:
    """the names of the cuts the set moved past with a failed record, as the set's position value holds them."""
    field = _built("_FAILED_FIELD")
    entry = await positions.get_entry(key=set_position_key(_SET, prefix=SET_POSITION_PREFIX))
    assert entry is not None, "the set has no position"
    return list(json.loads(entry[0]).get(field, []))


async def test_the_move_past_a_failed_cut_and_its_name_are_one_compare_and_set(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if the set moves past a failed cut without naming it in the same write (a record lost later would leave
    nothing saying the cut stands below the set), or names it without the move: a pass whose compare-and-set lands
    writes the position past VA and VA's name together; a pass that loses every compare-and-set writes neither."""
    lost = await FakeNatsClient().kv_bucket(name="file-set-positions-lost")
    original = lost.update

    async def losing(*, key: str, value: bytes, revision: int, ttl: timedelta | None = None) -> int | None:
        if key == set_position_key(_SET, prefix=SET_POSITION_PREFIX):
            return None
        return await original(key=key, value=value, revision=revision, ttl=ttl)

    monkeypatch.setattr(lost, "update", losing)
    held = await _va_failed(pool, lists, volume, copy, lost, night_parts)
    assert not held.advanced and await _stored(lost) == dict(volume.start)
    assert await _failed_names(lost) == [], "a name was written without the move"
    done = await _code_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"), choices=_failing("VA", 7))
    assert done.advanced
    assert await _failed_names(positions) == ["VA"], "the set moved past the failed cut without naming it"


async def test_a_failed_name_is_pruned_once_the_cuts_full_lands_and_an_old_value_reads_as_no_names(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a failed cut's name outlives its full (a later change of the cut, standing below a set moved on as any
    unnamed cut does, would be written whole again for nothing), or if a position value written before the names
    existed does not read as naming none: VA fails, is answered BEHIND, its full lands and its record is cleared; the
    next pass, naming S07 alone, reads VA's listing (one ``live.json``, no KV read) and drops VA's name in its write."""
    read_position = _built("_read_position")
    await _hold_at(positions, volume.start)
    held = await read_position(
        cast(KvBucketLike, positions), set_position_key(_SET, prefix=SET_POSITION_PREFIX), tuple(SOURCES)
    )
    assert held[2] == frozenset(), "a value with no names field did not read as naming none"
    await positions.delete(key=set_position_key(_SET, prefix=SET_POSITION_PREFIX))
    await _va_failed(pool, lists, volume, copy, positions, night_parts)
    assert await _failed_names(positions) == ["VA"]
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[1])]))
    await _code_pass(pool, lists, volume, copy, positions, "pod-b", ("VA", "S07"))
    pin = _pin(volume)
    await _full_at(volume, night_parts, "VA", pin, version=8)
    await _failed("clear_failed")(cast(KvBucketLike, positions), CutKey(_SET, "VA"), upto=pin, prefix=FAILED_CUT_PREFIX)
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    done = await _code_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    assert done.named == ("S07",) and done.advanced
    assert await _failed_names(positions) == [], "the failed cut's name outlived its full"


async def _names_answer(positions: FakeKvBucket) -> Any:
    """the set's failed names as a consumer reads them (``failed_names``: one read of the set's key)."""
    return await _built("failed_names")(cast(KvBucketLike, positions), _SET, position_prefix=SET_POSITION_PREFIX)


async def test_the_settle_names_each_cut_it_leaves_out_for_a_record_and_marks_the_names_whole(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if the settle that makes a set's position leaves a recorded cut out of it without naming it (a cut whose
    first full failed: its record stood with no name, so one read of the set's value said it had none), or does not
    mark the names whole: VA's first full failed (recorded outside a pass, before the set had a position); the settle
    over VA, S07 and S01 makes the position from S07 and S01, names VA, and the one read answers whole, VA alone."""
    record_failed = _failed("record_failed")
    await _set_up(volume, night_parts, ("S07", "S01"))
    await record_failed(
        cast(KvBucketLike, positions),
        CutKey(_SET, "VA"),
        version=1,
        code=_CODE,
        pinned=_pin(volume),
        error="E",
        prefix=FAILED_CUT_PREFIX,
    )
    settled = await _settle(pool, lists, volume, copy, positions, ("VA", "S07", "S01"))
    assert settled.created
    answer = await _names_answer(positions)
    assert answer.whole, answer
    assert answer.names == frozenset({"VA"}), "the settle left a recorded cut out without naming it"


async def test_a_name_whose_record_still_stands_is_kept_though_its_listing_reaches_the_sets_start(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a failed cut's name is dropped while its record stands (one read of the set's value would then say
    it had none, and a consumer prove it unchanged with its failed change missing): the set held at VA's listing (as
    for a reset), VA's full after the pass failed at a later pin and was recorded through ``record_cut_failed``; the
    next pass, naming S07 alone, finds VA's listing at its start but VA's record standing, and keeps the name."""
    record_cut_failed = _built("record_cut_failed")
    await _set_up(volume, night_parts, ("VA", "S07"))
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("S07", _S07_GEO)]))
    recorded = await record_cut_failed(
        cast(KvBucketLike, positions),
        CutKey(_SET, "VA"),
        version=3,
        code=_CODE,
        pinned=_pin(volume),
        error="E",
        position_prefix=SET_POSITION_PREFIX,
        failed_prefix=FAILED_CUT_PREFIX,
    )
    assert recorded is not None and await _failed_names(positions) == ["VA"], "named after its record"
    done = await _code_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    assert done.named == ("S07",) and done.advanced
    assert await _record_of(positions, "VA") is not None
    assert await _failed_names(positions) == ["VA"], "a name dropped while its record stands"


async def test_a_pass_over_a_marked_value_keeps_it_whole_and_names_its_own_failure(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a pass loses the mark it read, or records a cut's failure the one read does not name: the settle makes
    the position marked; VA's change then fails in its own work; the one read answers whole, VA alone."""
    await _set_up(volume, night_parts, ("VA", "S07"))
    settled = await _settle(pool, lists, volume, copy, positions, ("VA", "S07"))
    assert settled.created and (await _names_answer(positions)).whole
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    done = await _code_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"), choices=_failing("VA", 7))
    assert _by_cut(done)["VA"].failed is not None and done.advanced
    answer = await _names_answer(positions)
    assert answer.whole and answer.names == frozenset({"VA"}), answer


def test_a_position_naming_every_cut_of_a_night_size_set_stays_far_under_the_kv_value_limit() -> None:
    """Flips if the position's value, with every cut of a night-size set named (the worst case: 51 states, the
    national cut and the unscoped one, each failed), comes near the KV value limit (``_POSITION_VALUE_LIMIT``, NATS's
    default ``max_payload``): its bound is the set's cuts, never rows."""
    encoded = _built("_encoded")
    limit = _built("_POSITION_VALUE_LIMIT")
    cuts = frozenset([*(f"S{n:02d}" for n in range(51)), "US", UNSCOPED])
    tables = {f"table_{n:02d}": f"incarnation-{n:04d}:{10**12 + n}@{10**9 + n}" for n in range(12)}
    value = encoded(tables, cuts)
    assert len(value) * 100 < limit, f"{len(value)} bytes against {limit}"


# -- a definition changed under existing files (the owner's ruling, 2026-12-10: rebuilt whole, never patched) ----------


def _narrower(cut: str) -> FileSetSpec:
    """the cut as an older definition declared it: its results table without ``upload_timestamp`` (the definition then
    gained the column)."""
    spec = _spec(cut)
    results = spec.tables[RESULTS_TABLE]
    schema = pa.schema([field for field in results.schema if field.name != "upload_timestamp"])
    return replace(spec, tables={**spec.tables, RESULTS_TABLE: replace(results, schema=schema)})


async def test_a_cut_whose_files_were_written_under_an_older_definition_is_answered_whole_with_nothing_written(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a named cut whose full was written before its results table gained a column is written a delta of the
    new columns onto that full (the 2026-12-10 dev pass), leaves a delta saved and unlisted, or lets the set's position
    pass it before its whole rewrite lands: VA (written under the narrower definition) is answered
    ``Wrote.REDEFINED`` with nothing under its deltas; S07 (written under the current one) writes its change; the set
    stays where it was. Once VA's full is written whole under the new definition, the next pass moves the set."""
    writer = volume.writer()
    await _full(writer, _narrower("VA"), night_parts["VA"], volume.start)
    await _full(writer, _spec("S07"), night_parts["S07"], volume.start)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    by_cut = _by_cut(done)
    va, s07 = by_cut["VA"].write, by_cut["S07"].write
    assert va is not None and s07 is not None
    assert va.wrote.name == "REDEFINED", va.wrote
    assert _files(volume, "VA", "d") == [] and _files(volume, "VA", "md") == [], "a delta was saved for VA"
    assert by_cut["VA"].failed is None, "a definition change was recorded as a failed build"
    assert s07.wrote is Wrote.WRITTEN and await asyncio.to_thread(_deltas, volume, "S07") == [[("S07", _S07_GEO)]]
    assert not done.advanced and await _stored(positions) == dict(volume.start), "the set passed VA before its full"
    live = await volume.writer().live(_SET, "VA")
    assert live is not None and [entry["name"] for entry in live["files"]] == ["full/0-0.arrow"], "VA's files went"
    # the caller's whole rewrite, at a version above the live one, reaching where VA's keys were read to
    assert va.reached is not None
    spec = _spec("VA")
    await volume.writer().write_full(
        spec, 1, {RESULTS_TABLE: _cut_rows(spec, night_parts["VA"])}, data_time=_T0, reached=va.reached
    )
    after = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    assert {update.outcome.outcome for update in after.updates} <= {Outcome.CURRENT}
    assert after.reached is not None and reaches(Recorded(reached=after.reached), _pin(volume))


async def test_a_table_the_set_gained_after_its_cuts_were_written_gets_a_position_once_they_are_written_whole(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flips if a set whose cuts were all written before it gained a source table (no listing records a position for
    it) never gets a position again (the 2026-12-10 dev log), if the refusal says "a cut has no file yet" when every cut
    has one, or if the cuts to write whole are not named: the settle and a pass name both cuts as unpositioned (no
    position made, no range read), saying the true reason; once both are written whole reaching every table, the
    settle makes the position."""
    cuts = ("VA", "S07")
    gained = LSF_TABLE
    before = {table: at for table, at in volume.start.items() if table != gained}
    for cut in cuts:
        await _full_at(volume, night_parts, cut, before)
    with caplog.at_level(logging.WARNING, logger=_cut_updates.__name__):
        settled = await _settle(pool, lists, volume, copy, positions, cuts)
    assert settled.position is None and not settled.created
    assert settled.unfiled == (), "a cut with a file was said to have none"
    assert getattr(settled, "unpositioned", None) == cuts, "the cuts to write whole were not named"
    said = [record for record in caplog.records if "no set position created" in record.getMessage()]
    assert said and all("has no file yet" not in line.getMessage() for line in said), [x.getMessage() for x in said]
    assert all(line.getMessage().endswith("no listing records a position for every source table") for line in said)
    assert all(getattr(line, "extra_data", {}).get("unplaced_tables") == [gained] for line in said), "the table named"
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", cuts)
    assert done.start is None and done.unpositioned == cuts and done.updates == ()
    assert await _stored(positions) is None
    # the caller's whole rewrites, reaching every table of the set
    for cut in cuts:
        await _full_at(volume, night_parts, cut, _pin(volume), version=1)
    settled = await _settle(pool, lists, volume, copy, positions, cuts)
    assert settled.created and settled.unpositioned == ()
    assert settled.position is not None and set(settled.position) == set(SOURCES)


async def test_a_settle_that_makes_no_position_says_which_reason_holds_and_names_the_tables_no_listing_places(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flips if a settle that makes no position says "a cut of the set has no file yet" when no cut's listing was read
    at all (every cut left out by its failed record), or names no tables: a cut with no file says that; a set whose
    only cut is left out says no listing was read; each line names the tables no listing places (here, all of them).
    The third reason, a table no listing records, is the gained-table test's."""
    record_failed = _failed("record_failed")
    await record_failed(
        cast(KvBucketLike, positions),
        CutKey(_SET, "VA"),
        version=1,
        code=_CODE,
        pinned=_pin(volume),
        error="E",
        prefix=FAILED_CUT_PREFIX,
    )
    lines = {}
    for cut in ("S07", "VA"):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=_cut_updates.__name__):
            settled = await _settle(pool, lists, volume, copy, positions, (cut,))
        assert settled.position is None and not settled.created
        (line,) = [record for record in caplog.records if "no set position created" in record.getMessage()]
        lines[cut] = line
    assert lines["S07"].getMessage().endswith("a cut of the set has no file yet"), lines["S07"].getMessage()
    assert lines["VA"].getMessage().endswith("no cut's listing was read"), lines["VA"].getMessage()
    for line in lines.values():
        assert sorted(getattr(line, "extra_data", {}).get("unplaced_tables", ())) == sorted(SOURCES), line


# -- a file's key changed under existing files (the owner's ruling, 2026-12-11 06:06Z: a definition change) ------------


def _rekeyed(cut: str) -> FileSetSpec:
    """the cut as an older definition declared it: its results table keyed in the other order (the definition then
    reordered the key)."""
    spec = _spec(cut)
    results = spec.tables[RESULTS_TABLE]
    return replace(spec, tables={**spec.tables, RESULTS_TABLE: replace(results, key=tuple(reversed(results.key)))})


async def test_a_cut_whose_files_were_keyed_otherwise_is_answered_whole_with_nothing_written(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a named cut whose full was written under another key (the same columns) is refused, failed, or written
    a delta keyed the new way onto that full, or lets the set's position pass it before its whole rewrite lands: VA
    (keyed the old way) is answered ``Wrote.REDEFINED`` with nothing under its deltas and no failed record, as a cut
    whose columns changed is; S07 (keyed as the definition is now) writes its change; one cut's key, one cut rebuilt.
    Once VA's full is written whole under the new key, the next pass moves the set."""
    writer = volume.writer()
    await _full(writer, _rekeyed("VA"), night_parts["VA"], volume.start)
    await _full(writer, _spec("S07"), night_parts["S07"], volume.start)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0]), ("S07", _S07_GEO)]))
    done = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    by_cut = _by_cut(done)
    va, s07 = by_cut["VA"].write, by_cut["S07"].write
    assert va is not None and s07 is not None
    assert va.wrote is Wrote.REDEFINED, va.wrote
    assert _files(volume, "VA", "d") == [] and _files(volume, "VA", "md") == [], "a delta was saved for VA"
    assert by_cut["VA"].failed is None, "a key change was recorded as a failed build"
    assert s07.wrote is Wrote.WRITTEN and await asyncio.to_thread(_deltas, volume, "S07") == [[("S07", _S07_GEO)]]
    assert not done.advanced and await _stored(positions) == dict(volume.start), "the set passed VA before its full"
    live = await volume.writer().live(_SET, "VA")
    assert live is not None and [entry["name"] for entry in live["files"]] == ["full/0-0.arrow"], "VA's files went"
    assert va.reached is not None
    spec = _spec("VA")
    await volume.writer().write_full(
        spec, 1, {RESULTS_TABLE: _cut_rows(spec, night_parts["VA"])}, data_time=_T0, reached=va.reached
    )
    after = await _set_pass(pool, lists, volume, copy, positions, "pod-a", ("VA", "S07"))
    assert {update.outcome.outcome for update in after.updates} <= {Outcome.CURRENT}
    assert after.reached is not None and reaches(Recorded(reached=after.reached), _pin(volume))


async def test_a_cut_whose_listing_records_another_key_reads_no_key_when_the_copy_was_rekeyed(
    pool: SharedArrowPool, lists: ProcessWorkers, volume: _Volume, copy: NightCopy, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a cut whose files record the old key, when the definition now keys its table otherwise and the copy's
    files in its range are still keyed the old way (a range across the copy's re-key), has its keys read: the read
    refuses it (``DeltaKeyMismatchError``) before its write can say it was redefined, and the cut stays stale until a
    person acts (the owner's ruling, 2026-12-11 06:06Z: a key change is rebuilt whole, never refused). Decided from the
    listing the claim read: ``Wrote.REDEFINED``, no key, part or row read, nothing written."""
    old = _spec("VA")
    writer = volume.writer()
    await _full(writer, old, night_parts["VA"], volume.start)
    volume.commit(RESULTS_TABLE, results_delta([("VA", _MOVED_GEO[0])]))
    new = _rekeyed("VA")
    rekeyed = replace(SOURCES[RESULTS_TABLE], key=new.tables[RESULTS_TABLE].key)
    at = replace(
        _at(pool, lists, volume, copy),
        sources=tuple(rekeyed if s.table == RESULTS_TABLE else s for s in SOURCES.values()),
    )
    standing = standing_of(await writer.live_positions(old.set_name, old.cut))
    assert isinstance(standing, Recorded) and standing.defined, "the listing's definitions were not carried"
    with copy.store.lease(at.copy.version):
        done = await write_cut_update(at, writer, new, standing)
    assert done.wrote is Wrote.REDEFINED, done.wrote
    assert done.costs.rows_read == 0 and done.costs.parts_read == 0, done.costs
    assert _files(volume, "VA", "d") == [] and _files(volume, "VA", "md") == [], "a delta was saved"
    # the same cut under its own definition reads its keys as ever
    with copy.store.lease(at.copy.version):
        same = await write_cut_update(_at(pool, lists, volume, copy), writer, old, standing)
    assert same.wrote is Wrote.WRITTEN, same.wrote


# -- a source every cut reads (``MovedSource.every_cut``) ---------------------------------------------------------------


async def test_a_change_to_a_source_every_cut_reads_writes_every_cut_at_a_fresh_number_or_is_refused_at_a_listed_one(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
) -> None:
    """Flips if a change to a source every cut reads is written to its own scope's cut alone, if a cut with its own
    change beside it loses either or takes one twice, if the set's one read is read again per cut, or if the version
    rule differs from any other change's: an upsert under ``US`` to the flagged results table and a VA change of the
    unflagged newest-rows table, one pass over VA, S07 and ``US``. All three are named; VA's file holds the ``US`` row
    once and its own row, ``US``'s and S07's the ``US`` row alone. A cut given no number is written at its listing's
    next (1, after the full's 0); S07 offered the number it lists (0, as a caller numbering a cut by its own scopes'
    epochs alone would, none of S07's having moved) fails, nothing of it written: the flag names a cut, the caller's
    number must still be past the cut's listing."""
    cuts = ("VA", "S07", UNSCOPED)
    await _set_up(volume, night_parts, cuts)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([(UNSCOPED, 3)]))
    volume.commit(LSF_TABLE, lsf_delta([("VA", 2, "VA-S")]))
    sources = tuple(replace(source, every_cut=source.table == RESULTS_TABLE) for source in SOURCES.values())
    at = replace(_at(pool, lists, volume, copy), sources=sources)

    async def choices(cut: CutKey, live: Mapping[str, Any]) -> VersionChoice:
        return VersionChoice(version=int(live["version"])) if cut.cut == "S07" else VersionChoice()

    with copy.store.lease(at.copy.version):
        done = await update_set(
            cast(KvBucketLike, positions),
            volume.lease("pod-a"),
            volume.writer(),
            at,
            [_spec(cut) for cut in cuts],
            concurrency=2,
            position_prefix=SET_POSITION_PREFIX,
            choices=choices,
            failed_prefix=FAILED_CUT_PREFIX,
        )
    assert done.named == cuts, "a change to a source every cut reads named its own scope's cut alone"
    assert done.read_costs.delta_files_read == 2, "the set's one read is the two commits' files"
    by_cut = _by_cut(done)
    national = [(UNSCOPED, 3)]
    for cut in ("VA", UNSCOPED):
        update = by_cut[cut]
        assert update.outcome.outcome is Outcome.ADVANCED and update.write is not None, cut
        assert update.write.costs.delta_files_read == 0, f"{cut} read the changes again"
        assert int(_written(update).live["version"]) == 1, cut
        assert await asyncio.to_thread(_deltas, volume, cut) == [national], cut
    (va_file,) = _files(volume, "VA", "d")
    lsf = (await asyncio.to_thread(_tables_in, va_file))[LSF_TABLE]
    assert list(zip(lsf[SCOPE_COLUMN].to_pylist(), lsf["item_key"].to_pylist(), strict=True)) == [("VA", "VA-S")]
    s07 = by_cut["S07"]
    # the writer answers the number's record as it stands (the full's), not this change: the claim finds the listing
    # short of the advance's positions and fails it, nothing of the change written (a number below the listing's is
    # refused outright, ``VersionOvertakenError``: test_a_cut_whose_version_the_writer_refuses_...)
    assert s07.outcome.outcome is Outcome.FAILED and isinstance(s07.error, AdvanceNotListedError), s07.error
    assert _files(volume, "S07", "d") == [], "the refused version was written"
    assert not done.advanced, "a refused cut holds the set where it was"


@pytest.mark.parametrize("every_cut", [True, False], ids=["every-cut", "unflagged"])
async def test_a_change_to_a_source_every_cut_reads_names_every_cut_but_the_shared_one(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    volume: _Volume,
    copy: NightCopy,
    positions: FakeKvBucket,
    night_parts: dict[str, pa.Table],
    every_cut: bool,
) -> None:
    """Flips if the set's naming of a change to a source every cut reads (its keys filed under one cut row,
    ``EVERY_CUT``) names the shared cut or leaves out a scope's cut or the unscoped one, or if the same change to the
    table unflagged names any cut but ``US``: a five-row upsert under ``US``, one pass over four scope cuts, ``US`` and
    the shared cut. The moved keys' side of the same change, at night size, is
    ``test_moved_keys``' ``test_a_five_row_upsert_to_a_source_every_cut_reads_names_every_cut_...``."""
    cuts = (*_SET_CUTS, SHARED)
    await _set_up(volume, night_parts)
    await _full(volume.writer(), _spec(SHARED), night_parts[UNSCOPED].slice(0, 0), volume.start)
    await _hold_at(positions, volume.start)
    volume.commit(RESULTS_TABLE, results_delta([(UNSCOPED, n) for n in range(5)]))
    sources = tuple(
        replace(source, every_cut=every_cut and source.table == RESULTS_TABLE) for source in SOURCES.values()
    )
    at = replace(_at(pool, lists, volume, copy), sources=sources)
    with copy.store.lease(at.copy.version):
        done = await update_set(
            cast(KvBucketLike, positions),
            volume.lease("pod-a"),
            volume.writer(),
            at,
            [_spec(cut) for cut in cuts],
            concurrency=2,
            position_prefix=SET_POSITION_PREFIX,
            failed_prefix=FAILED_CUT_PREFIX,
        )
    if every_cut:
        assert done.named == _SET_CUTS, "every cut but the shared one is named"
    else:
        assert done.named == (UNSCOPED,), "an unflagged source's upsert under US names US alone"
