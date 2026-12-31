"""a lost advance's backstop: a dead writer's window announced from its beat, a migration run's from the runner.

What these hold:

- a writer's beat carries its ledger's watermark; a dead writer's window runs from it (less the clocks' skew) to now
  (its last beat plus the grace at most), plus the skew;
- the recovery holder announces a stale writer's window from the change notes of exactly that window and deletes its
  key; a live writer's key is left; a window that fails is kept for the next pass; a replica that finds the lease
  held does nothing;
- a process stopping with its lost advances landed deletes its key; one with some left beats instead.

The migration runner's window: ``tests/unit/data/migrations/test_runner_announces.py``.

Against a real database: ``tests/integration/test_lost_writes_live.py``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from prometheus_client import REGISTRY

from packages.core.tests.unit.collections.epoch_range_db import (
    EPOCHS,
    REGION,
    RESULTS,
    RUNS,
    SCOPE,
    STAMPED,
    VERSIONED,
    RangeDb,
)
from threetears.core.collections.manifest import load_declared_collections
from threetears.core.collections.change_notes import PoolNotedKeysReader
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.delta_files import read_delta_key_rows
from threetears.core.collections.delta_recreate import DeltaRecreator
from threetears.core.collections.epoch_change import (
    ChangedRow,
    EpochChange,
    delta_file_ranges,
    delta_range_keys,
    epoch_change_body,
    read_epoch_change_body,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.eviction import Declared, Policy
from threetears.core.collections.epoch_reads import RangeRow, epoch_range, range_rows
from threetears.core.collections.lost_writes import (
    WriteBackstop,
    WriterBeats,
    announce_window,
)
from threetears.core.collections.table_restore import RestoredTable, restored_tables
from threetears.core.coordination.lease import KVLease
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.collections.generation import advance_for_write
from threetears.core.collections.table_restore import tenant_value_sql
from threetears.core.tenancy import (
    TENANCY_UNDECLARED,
    TENANT_BY_SCHEMA,
    PodTenants,
    Tenancy,
    epoch_change_key,
    no_tenant,
    owner_reads,
    record_tenant,
    schema_tenant,
    tenant_column,
)
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.utils.write_ledger import CLOCK_SKEW, WRITE_GRACE, WriteLedger
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationReader, EpochGenerationSource

_TABLE = "lost_writes_rows"
_START = 1_800_000_000.0

#: the stale time the backstops here are built with
_STALE = 30.0


class _Clock:
    def __init__(self, at: float = _START) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at


def _at(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, tz=UTC)


class _Pool(RangeDb):
    """the database: one stamped table in the platform schema, holding one row ``(CA, x)`` written as the dead
    writer's window began; each window read is the epoch range its bucket reads bind."""

    def __init__(self) -> None:
        super().__init__()
        self.declared = {STAMPED: RUNS}
        self.stamped("CA", "x", 3, int(_START * 1000) << 15)

    @property
    def windows(self) -> list[tuple[int, int]]:
        """each window read, as its floor and ceiling: one a pass, however many buckets it reads."""
        bounds = {
            tuple(arg for arg in args if isinstance(arg, int) and arg > 1 << 40) for _, args in self.data_reads(STAMPED)
        }
        return sorted(bounds)  # type: ignore[arg-type]


class _Source:
    """a recording source; fails while ``failing`` is set."""

    def __init__(self) -> None:
        self.records: list[tuple[str, list[list[str]] | None, bool]] = []
        self.failing = False

    async def current(self, table_name: str) -> str:
        return "inc:0"

    async def advance(self, table_name: str) -> str:
        raise AssertionError("a recording source is advanced with its change")

    async def advance_with_change(
        self, table_name: str, rows: Sequence[ChangedRow] | None, *, keys_unknown: bool = False
    ) -> str:
        if self.failing:
            raise GenerationUnavailableError("the epoch bucket is away")
        self.records.append((table_name, None if rows is None else [row.ids for row in rows], keys_unknown))
        return f"inc:{len(self.records)}"


class _Tenants:
    """a generation source that records each advance's tenant."""

    def __init__(self) -> None:
        self.tenants: list[str | None] = []

    async def current(self, table_name: str) -> str:
        return "inc:0"

    async def advance(self, table_name: str) -> str:
        return "inc:1"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
    ) -> str:
        self.tenants.append(tenant)
        return f"inc:{len(self.tenants)}"


async def _beaten(bucket: Any, key: str) -> bool:
    """whether ``key`` holds a beat within a second: the first beat runs in the beat loop, not in start()."""
    for _ in range(100):
        if await bucket.get(key=key) is not None:
            return True
        await asyncio.sleep(0.01)
    return False


def _backstop(
    nats: FakeNatsClient,
    process: str,
    clock: _Clock,
    source: _Source,
    pool: _Pool,
    ledger: WriteLedger,
    *,
    recover: bool = True,
) -> WriteBackstop:
    return WriteBackstop(
        pool,  # type: ignore[arg-type]
        generation_source=source,
        notes_schema="platform",
        lease=KVLease(nats, pod_id=process),
        process_id=process,
        ledger=ledger,
        recover=recover,
        stale_seconds=_STALE,
        clock=clock,
    )


async def test_a_dead_writer_s_window_is_announced_from_its_rows_and_its_key_deleted() -> None:
    """Flips if a writer that died after committing, before its advance, is never announced, or is announced from
    another window than the one its beat names, or its key outlives the recovery (announced again every pass)."""
    nats, pool, source = FakeNatsClient(), _Pool(), _Source()
    writer_clock, holder_clock = _Clock(), _Clock()
    writer_ledger = WriteLedger(clock=writer_clock)
    writer = _backstop(nats, "writer", writer_clock, source, pool, writer_ledger)
    holder = _backstop(nats, "holder", holder_clock, source, pool, WriteLedger(clock=holder_clock))

    writer_ledger.begin()  # a write open when the writer beat, then it died
    writer_clock.at += 10
    beat = await writer.beat()
    assert beat.watermark == _at(_START)

    holder_clock.at = writer_clock.at + _STALE - 1
    await holder.beat()
    early = await holder.recover_pass()
    assert early.live == 2 and early.recovered == () and source.records == []

    holder_clock.at = writer_clock.at + _STALE + 5
    done = await holder.recover_pass()
    assert done.recovered == ("writer",) and done.live == 1
    assert source.records == [(STAMPED, [["CA", "x"]], False)]
    (window,) = pool.windows
    since, until = _at(_START) - CLOCK_SKEW, _at(holder_clock.at) + CLOCK_SKEW
    assert window == (int(since.timestamp() * 1000) << 15, ((int(until.timestamp() * 1000) + 1) << 15) - 1)
    assert until < beat.beat_at + WRITE_GRACE + CLOCK_SKEW + timedelta(seconds=1)
    bucket = await KVLease(nats, pod_id="reader").bucket()
    assert await bucket.get(key=writer.key) is None
    assert await bucket.get(key=holder.key) is not None
    assert (await holder.recover_pass()).recovered == ()


class _HandedRows:
    """a read of a relation's rows stamped in an epoch range, handed in through ``rows_in_range``: each relation's
    range names one row ``(TX, y)``; each call kept as its relation, floor, ceiling and page."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int, int, int]] = []

    async def __call__(
        self, pool: Any, relation: RestoredTable, floor: int, ceiling: int, *, page: int
    ) -> AsyncIterator[list[RangeRow]]:
        self.calls.append((relation.schema, relation.table, floor, ceiling, page))
        yield [RangeRow(keys=("TX", "y"), tenant=None, columns=None)]


def test_the_read_of_a_window_s_rows_defaults_to_l3_s_own() -> None:
    """Flips if ``announce_window`` or ``WriteBackstop`` reads a window's rows by anything but
    ``epoch_reads.range_rows`` when no reader is handed in (production would stop reading L3's stamped rows)."""
    assert inspect.signature(announce_window).parameters["rows_in_range"].default is range_rows
    assert inspect.signature(WriteBackstop).parameters["rows_in_range"].default is range_rows


async def test_a_window_s_rows_handed_in_are_recorded_and_l3_s_rows_are_not_read() -> None:
    """Flips if ``announce_window(rows_in_range=)`` is not asked for each relation's rows in the window's epoch range
    (one record's worth plus one a page), or if the rows it names are not the ones recorded, or if the table's rows are
    still read from the pool beside it."""
    pool, source, handed = _Pool(), _Source(), _HandedRows()
    since, until = _at(_START - 1), _at(_START + 1)

    done = await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=since,
        until=until,
        why="recovery",
        rows_in_range=handed,
    )

    assert done.advanced == (STAMPED,) and not done.failed
    floor, ceiling = epoch_range((since, until))
    assert [call[:4] for call in handed.calls] == [("platform", STAMPED, floor, ceiling)]
    assert handed.calls[0][4] > 1, "a page holds more than one row"
    assert source.records == [(STAMPED, [["TX", "y"]], False)], "the handed-in rows, never the pool's (CA, x)"
    assert pool.data_reads(STAMPED) == []


async def test_a_backstop_s_migration_window_reads_its_rows_by_the_reader_it_was_built_with() -> None:
    """Flips if ``WriteBackstop(rows_in_range=)`` is not the read its migration hook (``announce_window``) records a
    window's rows from."""
    nats, pool, source, handed = FakeNatsClient(), _Pool(), _Source(), _HandedRows()
    clock = _Clock()
    backstop = WriteBackstop(
        pool,  # type: ignore[arg-type]
        generation_source=source,
        notes_schema="platform",
        lease=KVLease(nats, pod_id="writer"),
        process_id="writer",
        ledger=WriteLedger(clock=clock),
        recover=False,
        stale_seconds=_STALE,
        clock=clock,
        rows_in_range=handed,
    )

    done = await backstop.announce_window(_at(_START - 1), _at(_START + 1), schema="platform")

    assert done.advanced == (STAMPED,) and not done.failed
    assert [call[:2] for call in handed.calls] == [("platform", STAMPED)]
    assert source.records == [(STAMPED, [["TX", "y"]], False)]
    assert pool.data_reads(STAMPED) == []


async def test_a_window_that_cannot_be_announced_keeps_the_key_for_the_next_pass() -> None:
    nats, pool, source = FakeNatsClient(), _Pool(), _Source()
    clock = _Clock()
    writer = _backstop(nats, "writer", _Clock(), source, pool, WriteLedger(clock=clock))
    holder = _backstop(nats, "holder", clock, source, pool, WriteLedger(clock=clock))
    await writer.beat()
    clock.at += _STALE + 1
    source.failing = True
    failed = await holder.recover_pass()
    assert failed.failed == ("writer",) and failed.recovered == ()
    source.failing = False
    clock.at += 5  # past the first wait (one beat): a failed window is tried again after it, never at once
    assert (await holder.recover_pass()).recovered == ("writer",)


class _TwoTablesPool(_Pool):
    """the database: both tables declared, each holding a row written as the dead writer's window began."""

    def __init__(self) -> None:
        super().__init__()
        self.declared = {STAMPED: RUNS, VERSIONED: RESULTS}
        self.version("CA", "run1", "c1", int(_START * 1000) << 15)


class _OneTableFailing(_Source):
    """a recording source whose advances of ``failing_table`` fail while it is set."""

    def __init__(self) -> None:
        super().__init__()
        self.failing_table: str | None = None

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        prefixes: Sequence[Any] | None = None,
        reason: str | None = None,
    ) -> str:
        if table_name == self.failing_table:
            raise GenerationUnavailableError("the epoch bucket is away")
        return await super().advance_with_change(table_name, rows, keys_unknown=keys_unknown)


async def test_a_window_announced_in_part_waits_then_announces_only_the_tables_that_failed() -> None:
    """Flips if a dead writer's window that failed for one table is announced again at the very next pass (no wait),
    or if a later try announces again a table that already advanced (each such advance costs every follower
    a re-read of the window's keys, a run deleted in it a whole reload by every copy), or if the wait never ends."""
    nats, pool, source = FakeNatsClient(), _TwoTablesPool(), _OneTableFailing()
    clock = _Clock()
    writer = _backstop(nats, "writer", _Clock(), source, pool, WriteLedger(clock=clock))
    holder = _backstop(nats, "holder", clock, source, pool, WriteLedger(clock=clock))
    await writer.beat()
    clock.at += _STALE + 1
    source.failing_table = STAMPED

    first = await holder.recover_pass()
    assert first.failed == ("writer",)
    assert [record[0] for record in source.records] == [VERSIONED]

    source.failing_table = None
    clock.at += 1  # the next pass, inside the first wait (one beat)
    early = await holder.recover_pass()
    assert [record[0] for record in source.records] == [VERSIONED], "tried again at once, before its wait"
    assert early.waiting == ("writer",) and early.recovered == ()

    clock.at += 5
    done = await holder.recover_pass()
    assert done.recovered == ("writer",)
    assert [record[0] for record in source.records] == [VERSIONED, STAMPED], "a table that advanced was announced again"


async def test_a_replica_that_finds_the_recovery_lease_held_does_nothing() -> None:
    nats, pool, source = FakeNatsClient(), _Pool(), _Source()
    clock = _Clock()
    held = await KVLease(nats, pod_id="other").acquire("write-ledger-recovery", ttl_seconds=15, max_wait_seconds=0)
    try:
        skipped = await _backstop(nats, "holder", clock, source, pool, WriteLedger(clock=clock)).recover_pass()
    finally:
        await held.release()
    assert skipped.skipped


async def test_stopping_with_every_repair_landed_deletes_the_key_and_with_one_left_beats() -> None:
    """Flips if a clean stop leaves its key (read as a dead writer: its window announced for nothing), or a stop with a
    lost advance still held deletes it (the advance would never be announced)."""
    nats, pool, source = FakeNatsClient(), _Pool(), _Source()
    clock = _Clock()
    ledger = WriteLedger(clock=clock)
    backstop = _backstop(nats, "writer", clock, source, pool, ledger, recover=False)
    bucket = await KVLease(nats, pod_id="reader").bucket()
    await backstop.start()
    assert await _beaten(bucket, backstop.key)
    assert await backstop.stop(drain_seconds=0) == 0
    assert await bucket.get(key=backstop.key) is None

    async def never() -> None:
        raise GenerationUnavailableError("away")

    await backstop.start()
    ledger.lost_advance(_TABLE, never)
    assert await backstop.stop(drain_seconds=0) == 1
    raw = await bucket.get(key=backstop.key)
    assert raw is not None and datetime.fromisoformat(json.loads(raw)["watermark"]) == _at(_START)


async def test_start_never_waits_on_the_leases_bucket_and_beats_once_it_is_declared() -> None:
    """Flips if start() waits on (or fails for) a leases bucket the hub has not declared yet: a service the hub's own
    start waits on (identity-core) then never starts (2026-11-22 replay), or if no beat lands once it is declared."""
    nats, pool, source = FakeNatsClient(), _Pool(), _Source()
    clock = _Clock()
    backstop = WriteBackstop(
        pool,  # type: ignore[arg-type]
        generation_source=source,
        notes_schema="platform",
        lease=KVLease(nats, pod_id="writer", create_if_missing=False),
        process_id="writer",
        ledger=WriteLedger(clock=clock),
        recover=False,
        beat_seconds=0.02,
        stale_seconds=_STALE,
        clock=clock,
    )
    await asyncio.wait_for(backstop.start(), timeout=5)
    try:
        # the hub declares it after
        bucket = await KVLease(nats, pod_id="hub").bucket()
        assert await _beaten(bucket, backstop.key)
    finally:
        await backstop.stop(drain_seconds=0)


async def _a_stop_behind_a_retry_that_hangs() -> float:
    """a lost advance whose retry never answers (an epoch bucket that hangs), then ``stop(drain_seconds=0.3)`` under
    the test's 5 s cap: the retry stays held and the stop beats once more; the seconds the stop took."""
    nats, pool, source = FakeNatsClient(), _Pool(), _Source()
    clock = _Clock()
    ledger = WriteLedger(clock=clock)
    backstop = _backstop(nats, "writer", clock, source, pool, ledger, recover=False)
    bucket = await KVLease(nats, pod_id="reader").bucket()
    await backstop.start()

    async def hangs() -> None:
        await asyncio.Event().wait()

    ledger.lost_advance(_TABLE, hangs)
    started = asyncio.get_running_loop().time()
    left = await asyncio.wait_for(backstop.stop(drain_seconds=0.3), timeout=5)
    took = asyncio.get_running_loop().time() - started
    assert left == 1
    assert await bucket.get(key=backstop.key) is not None
    return took


async def test_a_retry_that_hangs_never_holds_a_stop_past_its_drain() -> None:
    """Flips if a lost advance whose retry never answers (an epoch bucket that hangs) holds stop() for good: the
    retry is bounded, stays held, and the stop beats once more so recovery announces it. How soon the stop returns
    is bounded apart, in ``test_a_stop_behind_a_retry_that_hangs_returns_within_two_seconds``."""
    await _a_stop_behind_a_retry_that_hangs()


@pytest.mark.loop_timing
async def test_a_stop_behind_a_retry_that_hangs_returns_within_two_seconds() -> None:
    """the speed bound of the test above: a 0.3 s drain holds the stop under 2 s, well before the 5 s cap. A timing,
    so it runs apart; that the stop returns at all is the test above, which every suite runs."""
    assert await _a_stop_behind_a_retry_that_hangs() < 2


async def test_writer_beats_tell_a_writer_gone_only_once_its_key_is_deleted_never_by_its_beat_s_age() -> None:
    """Flips if a writer is read as gone while its beat key is kept (however old: a hub still loading, its loop slow),
    or never once the key is deleted (a clean stop, or the recovery's delete of a dead writer's key), or a key that is
    no beat's is asked after."""
    nats, pool, source = FakeNatsClient(), _Pool(), _Source()
    clock = _Clock()
    backstop = _backstop(nats, "hub-1", clock, source, pool, WriteLedger(clock=clock), recover=False)
    beats = WriterBeats(KVLease(nats, pod_id="pod", create_if_missing=False))
    await backstop.beat()
    clock.at += _STALE * 100
    assert await beats.gone(backstop.key) is False, "an old beat is still a kept beat: the recovery judges age"
    assert await backstop.stop(drain_seconds=0) == 0
    assert await beats.gone(backstop.key) is True
    with pytest.raises(ValueError, match="beat"):
        await beats.gone("leases.someone-else")


def _lost_writes_reloads(table: str) -> float:
    """``collection_whole_reloads_total{why="lost_writes"}`` of ``table``."""
    return REGISTRY.get_sample_value("collection_whole_reloads_total", {"table": table, "why": "lost_writes"}) or 0.0


class _RunDeletedPool(_Pool):
    """the database: the versioned table alone declared, one of its runs deleted (its run marker) as the dead
    writer's window began: a whole change of the window, recorded again by its prefixes."""

    def __init__(self) -> None:
        super().__init__()
        self.declared = {VERSIONED: RESULTS}
        self.run_marker("CA", "run9", int(_START * 1000) << 15)


class _WholeSource(_Source):
    """a recording source that records a whole change's tenant and prefixes too."""

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        prefixes: Sequence[Any] | None = None,
        reason: str | None = None,
    ) -> str:
        return await super().advance_with_change(table_name, rows, keys_unknown=keys_unknown)


async def test_a_dead_writer_s_whole_change_recorded_again_is_counted_as_a_lost_writes_reload_and_said_at_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flips if the backstop records a dead writer's whole change again (every copy then reloads the table whole)
    without counting it under ``collection_whole_reloads_total{why="lost_writes"}`` with its table, or without saying
    so at WARNING (Pace, 2026-11-26: a recovery reload is never silent, and a replay fails on one); or if a migration
    run's own whole change, announced from its window, is counted as one."""
    nats, pool, source = FakeNatsClient(), _RunDeletedPool(), _WholeSource()
    clock = _Clock()
    writer = _backstop(nats, "writer", _Clock(), source, pool, WriteLedger(clock=clock))
    holder = _backstop(nats, "holder", clock, source, pool, WriteLedger(clock=clock))

    # the counter is the process's: another test of this worker may have counted this table's lost writes before this
    # one runs (1 failure in about 61,000 on the pool, 2026-11-30, and four since 11-26), so the migration's window is
    # held to counting nothing more, never to the counter reading zero
    at_start = _lost_writes_reloads(VERSIONED)
    migrated = await holder.announce_window(_at(_START - 1), _at(_START + 1))
    assert migrated.advanced == (VERSIONED,)
    before = _lost_writes_reloads(VERSIONED)
    assert before == at_start, "a migration's own window is no lost write"

    await writer.beat()
    clock.at += _STALE + 1
    with caplog.at_level("WARNING"):
        assert (await holder.recover_pass()).recovered == ("writer",)

    assert _lost_writes_reloads(VERSIONED) == before + 1
    said = [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and getattr(record, "extra_data", {}).get("why") == "lost_writes"
    ]
    assert said and said[0].extra_data["table"] == VERSIONED  # type: ignore[attr-defined]


async def test_only_a_lost_writes_window_reaches_the_whole_changes_and_a_live_writer_never_does() -> None:
    """the proving test of the whole changes declared in lost_writes._changes_of (kind recovery, Pace 2026-11-26): only
    a lost write's window reaches it, a dead writer's (the recovery pass) or a migration run's (its announcement);
    a recovery pass that finds every writer live reads no window and records nothing whole. Seen at the database: a
    window is _changes_of's read of the table's rows in it, and its whole changes its read of the run markers. Flips if
    a pass with no dead writer reaches it, or a dead writer's window holding a run deleted does not record that change
    whole."""
    nats, pool, source = FakeNatsClient(), _RunDeletedPool(), _WholeSource()
    clock = _Clock()
    writer = _backstop(nats, "writer", _Clock(), source, pool, WriteLedger(clock=clock))
    holder = _backstop(nats, "holder", clock, source, pool, WriteLedger(clock=clock))
    await holder.beat()
    assert (await holder.recover_pass()).live == 1
    assert pool.data_reads(VERSIONED) == [], "a pass with every writer live reads no window"
    assert pool.data_reads(RUN_MARKERS_TABLE) == [], "a pass with every writer live reads no whole change"

    await writer.beat()
    clock.at += _STALE + 1
    await holder.beat()  # the holder lives on; the writer died
    before = _lost_writes_reloads(VERSIONED)
    assert (await holder.recover_pass()).recovered == ("writer",)
    assert pool.data_reads(VERSIONED), "the dead writer's window is read"
    assert pool.data_reads(RUN_MARKERS_TABLE), "the dead writer's window's whole changes are read"
    assert _lost_writes_reloads(VERSIONED) == before + 1, "the run deleted in the window is recorded whole again"


# --- owed files: a window's advances name a file the table's owner writes by key ---------------------------------------


async def _logged() -> EpochGenerationSource:
    source = EpochGenerationSource(FakeNatsClient(), database="platform")
    await source.start_log()
    return source


async def _recorded(source: EpochGenerationSource, table: str) -> list[EpochChange]:
    """every record the window advanced ``table`` with, in log order."""
    head = await source.current(table)
    walk = await source.changes_after(table, f"{head.rpartition(':')[0]}:0", head)
    return list(walk.changes)


class _RowsAndRunPool(_RunDeletedPool):
    """the run deleted as the window began, and a version written in the window after it."""

    def __init__(self) -> None:
        super().__init__()
        self.version("CA", "run9", "c1", (int(_START * 1000) + 5) << 15)


class _Gate:
    """the owners' gate as the hub answers it (awaited: one keyed read a relation), each relation it was asked about
    kept in order."""

    def __init__(self, answer: Callable[[RestoredTable], bool]) -> None:
        self._answer = answer
        self.asked: list[RestoredTable] = []

    async def __call__(self, relation: RestoredTable) -> bool:
        self.asked.append(relation)
        await asyncio.sleep(0)
        return self._answer(relation)


@pytest.mark.parametrize("owners", [None, "no"])
async def test_a_window_of_an_owner_that_writes_no_owed_files_is_recorded_as_today(owners: str | None) -> None:
    """Flips if a window of a table whose owner declared no owed files names one (an older owner would never write it,
    and every reader would wait on it for ever)."""
    gate = None if owners is None else _Gate(lambda relation: False)
    source = await _logged()
    done = await announce_window(
        _RowsAndRunPool(),
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=gate,
    )
    assert done.advanced == (VERSIONED,)
    assert gate is None or len(gate.asked) == 1, "the gate is awaited once for the one relation"
    records = await _recorded(source, VERSIONED)
    assert records and all(record.delta_file is None and record.delta_file_owed is None for record in records)
    assert [record.whole_table for record in records] == [True, False], (
        "the run deleted is recorded first, then the rows (the merged order)"
    )


async def test_a_window_of_an_owner_that_writes_owed_files_names_one_each_advance_clears_first_and_reloads_nothing() -> (
    None
):
    """Flips if, for a table whose owner writes owed files, a window's advance names none (a reader then meets keys
    unknown or reloads), the run deleted is not recorded before the rows written after it (a reader applying its clear
    after the rows' keys would drop a row L3 holds), a record's kind is not ``keys`` (its prefixes, its rows), or the
    dead writer's whole change is still counted as a whole reload (every copy applies the owner's file)."""
    source = await _logged()
    before = _lost_writes_reloads(VERSIONED)
    done = await announce_window(
        _RowsAndRunPool(),
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: relation.table == VERSIONED),
    )
    assert done.advanced == (VERSIONED,)
    run, rows = await _recorded(source, VERSIONED)
    assert run.whole_table and run.prefixes and run.delta_file_owed == "keys" and run.delta_file_unconfirmed
    assert not rows.whole_table and rows.rows and rows.delta_file_owed == "keys"
    assert run.delta_file != rows.delta_file and all(
        str(record.delta_file).startswith(f"{VERSIONED}/") for record in (run, rows)
    )
    assert _lost_writes_reloads(VERSIONED) == before, "an owed file is no reload"


async def test_a_dead_writer_s_run_deleted_for_an_owner_of_owed_files_names_its_owed_file_and_its_dates() -> None:
    """Flips if a dead writer's run deleted, recorded for an owner that writes owed files, loses its delete epochs, its
    owed file, or reads back malformed beside both (owner's ruling 2026-12-08: both stand on one record): every reader
    would then stop on it, or a copy could not tell it from an older writer's load."""
    source = await _logged()
    await announce_window(
        _RowsAndRunPool(),
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: relation.table == VERSIONED),
    )
    run, _rows = await _recorded(source, VERSIONED)
    assert run.whole_table and run.prefixes and run.reason is None
    assert run.delta_file_owed == "keys" and run.delta_file_unconfirmed and run.delta_file is not None
    assert run.run_deleted_at == [int(_START * 1000) << 15], "the prefix's delete epoch, beside the owed file"


async def test_a_window_of_too_many_rows_owes_a_keys_file_of_its_bracket_never_keys_unknown_alone() -> None:
    """Flips if a window holding more rows than one record names, for an owner that writes owed files, is recorded
    with no owed file, or with no bracket ``[s_min, s_max]`` the owner reads its keys by (the window's epoch range)."""
    pool = _Pool()
    pool.declared = {VERSIONED: RESULTS}
    pool.bulk_versions("CA", "run1", 10_001, (int(_START * 1000) + 5) << 15)
    source = await _logged()
    since, until = _at(_START - 1), _at(_START + 1)
    gate = _Gate(lambda relation: True)
    await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=since,
        until=until,
        why="recovery",
        owners_write_owed=gate,
    )
    assert [relation.table for relation in gate.asked] == [VERSIONED], "awaited once for the relation, never a row"
    records = await _recorded(source, VERSIONED)
    assert records and all(record.delta_file_owed == "keys" and record.delta_file_keys_only for record in records)
    assert {(record.s_min, record.s_max) for record in records} == {epoch_range((since, until))}


async def test_a_bracket_s_owed_file_holds_cleanup_in_the_owner_s_schema_after_its_append() -> None:
    """Flips if a bracket's owed ``keys`` file (its owner reads the bracket through the restore index) gets no hold
    row in the owner's own schema, a row naming another file or bracket than its record, or a row inserted before the
    append that names the file (the insert is sent after the log holds the record)."""
    pool = _Pool()
    pool.declared = {VERSIONED: RESULTS}
    pool.bulk_versions("CA", "run1", 10_001, (int(_START * 1000) + 5) << 15)
    source = await _logged()
    since, until = _at(_START - 1), _at(_START + 1)
    appended_before_hold: list[int] = []
    real_execute = pool.execute

    async def execute_after_the_append(query: str, *args: Any) -> str:
        # the log's records of the table when the hold is inserted: the append that names the file has landed
        appended_before_hold.append(len(await _recorded(source, VERSIONED)))
        return await real_execute(query, *args)

    pool.execute = execute_after_the_append  # type: ignore[method-assign]
    await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=since,
        until=until,
        why="recovery",
        owners_write_owed=_Gate(lambda relation: True),
    )
    [record] = await _recorded(source, VERSIONED)
    s_min, s_max = epoch_range((since, until))
    assert pool.holds() == [(VERSIONED, s_min, str(record.delta_file), s_max)]
    assert appended_before_hold == [1], "the hold is inserted once, after the record naming its file is in the log"


async def test_no_hold_for_an_owed_file_of_named_rows_or_prefixes_which_reads_nothing_from_l3() -> None:
    """Flips if an owed file that reads nothing from L3 (a ``keys`` file of named rows, or of a run deleted's
    prefixes) holds cleanup: only a bracket's file reads the restore index."""
    pool = _RowsAndRunPool()
    source = await _logged()
    await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: True),
    )
    assert [record.delta_file_owed for record in await _recorded(source, VERSIONED)] == ["keys", "keys"]
    assert pool.holds() == []
    assert not any(query.startswith("INSERT") for query, _ in pool.sent), "nothing is written for them"


class _AwaySource(_Source):
    """a source that takes every field a bracket's owed file is recorded with, and whose append always fails."""

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        noted_between: tuple[datetime, datetime] | None = None,
        s_min: int | None = None,
        s_max: int | None = None,
        owed_delta_file: str | None = None,
        owed_kind: str | None = None,
    ) -> str:
        raise GenerationUnavailableError("the epoch bucket is away")


async def test_a_bracket_whose_append_failed_holds_nothing() -> None:
    """Flips if a hold is inserted before its record's append (an append that fails would leave a hold for a file no
    record names, holding cleanup for ever)."""
    pool = _Pool()
    pool.declared = {VERSIONED: RESULTS}
    pool.bulk_versions("CA", "run1", 10_001, (int(_START * 1000) + 5) << 15)
    done = await announce_window(
        pool,
        generation_source=_AwaySource(),
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: True),
    )
    assert VERSIONED in done.failed
    assert pool.holds() == []


async def test_a_reset_in_a_window_owes_the_clear_alone() -> None:
    """Flips if a reset recorded again from a lost window, for an owner that writes owed files, owes anything but the
    clear alone (``cleared``): a file of its own under the table's name, and no bracket (a clear reads no key).

    The window holds the reset as a real reset leaves it: its marker in the run-marker table, nothing else.
    A whole change naming no prefixes that is no reset is refused where the owed file is named, and is not reached
    here: no window can hold one (the window's whole changes are ``table_resets``' resets and
    ``run_marker_changes``' runs, each naming at least one prefix), so no honest data produces it."""
    pool = _Pool()
    pool.declared = {VERSIONED: RESULTS}
    pool.reset_marker(int(_START * 1000) << 15)
    source = await _logged()
    done = await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: True),
    )
    assert done.advanced == (VERSIONED,) and not done.failed
    [reset] = await _recorded(source, VERSIONED)
    assert reset.whole_table and reset.reason == "reset" and not reset.prefixes
    name = reset.delta_file
    assert name is not None and name.startswith(f"{VERSIONED}/owed-") and reset.delta_file_owed == "cleared"
    assert (reset.s_min, reset.s_max) == (None, None)
    assert pool.holds() == [], "a cleared file reads nothing from L3, so it holds nothing"


# --- owed files: two owners' tables of one name, told apart by their relation ----------------------------------------

#: two owners, each keeping the versioned table in a schema of its own under the one name
_OWNER_A: Final = "owner_a"
_OWNER_B: Final = "owner_b"


async def _a_declares(relation: RestoredTable) -> bool:
    """owner A declared it writes owed files; owner B did not."""
    return relation.schema == _OWNER_A


def _two_owners() -> _Pool:
    """both owners' versioned tables: each a run deleted as the window began and a version written after it."""
    pool = _Pool()
    pool.declared = {VERSIONED: RESULTS}
    for owner in (_OWNER_A, _OWNER_B):
        pool.owner_schema(owner)
        pool.run_marker("CA", "run9", int(_START * 1000) << 15, schema=owner)
        pool.version("CA", "run9", "c1", (int(_START * 1000) + 5) << 15, schema=owner)
    return pool


async def _owner_records(bus: FakeNatsClient, owner: str) -> list[dict[str, Any]]:
    """every record under the owner's own key of the table, read by that key, as stored."""
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    entries = await log.records_after(epoch_change_key(VERSIONED, schema_tenant(owner)), 0, 1 << 40)
    return [json.loads(entry.value) for entry in entries]


async def _logged_on(bus: FakeNatsClient) -> EpochGenerationSource:
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    return source


async def _announced_by_relation(
    tables: dict[str, tuple[RestoredTable, ...]] | None, why: str, owners: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """owner A's records and owner B's after a window of both owners' tables is announced."""
    bus = FakeNatsClient()
    source = await _logged_on(bus)
    pool = _two_owners()
    if tables is not None:
        # the cascade's shape: the children's relations, read from the catalogue, grouped by name across schemas
        tables = {VERSIONED: tuple(r for r in await restored_tables(pool) if r.schema in (_OWNER_A, _OWNER_B))}
    done = await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why=why,
        tables=tables,
        owners_write_owed=owners,
    )
    assert done.advanced == (VERSIONED,) and not done.failed
    return await _owner_records(bus, _OWNER_A), await _owner_records(bus, _OWNER_B)


@pytest.mark.parametrize(
    ("tables", "why"),
    [(None, "recovery"), (None, "migration"), ({}, "repair")],
    ids=["lost-write-window", "migration-window", "cascade"],
)
async def test_two_owners_of_one_table_name_only_the_declaring_owner_s_records_name_owed_files(
    tables: dict[str, tuple[RestoredTable, ...]] | None, why: str
) -> None:
    """Flips if the owners' gate is asked by the table's bare name, which two owners' schemas share: owner A's "yes"
    would make owner B's records name an owed file B never writes, and B's readers would wait on it for ever. Each
    owner's records are read by its own key: A's (its run deleted, its rows) each name an owed file of its own, B's
    name none. The cascade is a parent's foreign-key children announced with their relations as the catalogue groups
    them, by name across schemas."""
    a, b = await _announced_by_relation(tables, why, _a_declares)
    assert len(a) == 2 and all(record.get("owed_delta_file") for record in a), "the declaring owner's records owe"
    assert all(record["owed_kind"] == "keys" for record in a)
    assert len(b) == 2 and not any("owed_delta_file" in record for record in b), "never the other owner's"


async def test_two_owners_both_declaring_each_owe_a_file_of_their_own_never_one_shared() -> None:
    """Flips if two owners' same-named tables are recorded as one advance: their rows' records then name one owed
    file, its parts counted across both owners' keys, so neither owner (each reading its own key) ever finds the
    whole change, and its readers wait on a file never written whole."""
    gate = _Gate(lambda relation: True)
    a, b = await _announced_by_relation(None, "recovery", gate)
    schemas = [relation.schema for relation in gate.asked]
    assert len(schemas) == len(set(schemas)) and {_OWNER_A, _OWNER_B} <= set(schemas), "awaited once a relation"
    files_a = {record["owed_delta_file"] for record in a}
    files_b = {record["owed_delta_file"] for record in b}
    assert len(files_a) == 2 and len(files_b) == 2 and not files_a & files_b, "each owner's files its own"
    assert all(record.get("part", [0, 1]) == [0, 1] for record in (*a, *b)), "each change whole under its owner's key"


async def test_a_relation_of_too_many_rows_never_hides_another_owner_s_run_deleted() -> None:
    """Flips if a window of two schemas' same-named tables stops reading at the first relation holding more rows than
    one record names: the next owner's run deleted in the window (its run marker) is then never read, and its
    followers keep the run's rows, since a bracket's keys never act on a run deleted."""
    pool = _Pool()
    pool.declared = {VERSIONED: RESULTS}
    pool.owner_schema(_OWNER_A)
    pool.owner_schema(_OWNER_B)
    pool.bulk_versions("CA", "run1", 10_001, (int(_START * 1000) + 5) << 15, schema=_OWNER_A)
    pool.run_marker("CA", "run9", int(_START * 1000) << 15, schema=_OWNER_B)
    bus = FakeNatsClient()
    source = await _logged_on(bus)
    await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="migration",
    )
    b = await _owner_records(bus, _OWNER_B)
    assert any(record.get("whole_table") and record.get("prefixes") for record in b), "owner B's run deleted"
    assert not any(record.get("keys_unknown") for record in b), "owner B's window held no row: no bracket of A's"


# --- one change, one record, under the key its owner's reader reads ----------------------------------------------------

#: the owner's own schema, holding a table no class declares (a tool pod's own, its declaration naming no tenancy)
_POD: Final = "agent_owner"

#: the versioned table as a pod declares it naming no tenancy: its restore declaration says so, and no class in this
#: process declares the table. Its owner reads it under ``_all`` (``PodTenants(schema=...).keys_for``), so every record
#: of a change of it goes there, and nowhere else
_UNDECLARED_RESULTS: Final = TableSchema(
    name=VERSIONED,
    primary_key=(SCOPE, "run_id", "candidate"),
    columns=[
        Column(SCOPE, STRING_TYPE),
        Column("run_id", STRING_TYPE),
        Column("candidate", STRING_TYPE),
        Column("votes", BIGINT_TYPE),
    ],
    row_epoch=row_versions(SCOPE, epochs=EPOCHS, scope_prefix="state:"),
    l1_eviction=Declared(Policy.EVICTABLE, "a test's versioned table naming no tenancy"),
)


def _bulk_pool(declared: TableSchema) -> _Pool:
    """the owner's schema holding the versioned table, more rows in the window than one record names."""
    pool = _Pool()
    pool.declared = {VERSIONED: declared}
    pool.owner_schema(_POD)
    pool.bulk_versions("CA", "run1", 10_001, (int(_START * 1000) + 5) << 15, schema=_POD)
    return pool


async def _by_key(bus: FakeNatsClient, tenant: str | None) -> list[EpochChange]:
    """every record of the versioned table under one key, read by that key."""
    entries = await bus.change_log(EPOCH_CHANGES_BUCKET).records_after(epoch_change_key(VERSIONED, tenant), 0, 1 << 40)
    return [read_epoch_change_body(entry.value, VERSIONED, f"inc:{entry.seq}") for entry in entries]


def _owner_followed() -> FollowedTable:
    return FollowedTable(
        name=VERSIONED,
        key=(SCOPE, "run_id", "candidate"),
        columns=tuple(Column(name, STRING_TYPE) for name in (SCOPE, "run_id", "candidate")),
        delta_files=True,
    )


def _undeclared_count(table: str) -> float:
    """``threetears_undeclared_table_total`` for ``table``, every lookup: a registry asked about it."""
    return sum(
        REGISTRY.get_sample_value("threetears_undeclared_table_total", {"table": table, "lookup": lookup}) or 0.0
        for lookup in ("tenancy", "write_generation", "l2_first")
    )


async def _owner_confirms_and_platform_reads(
    bus: FakeNatsClient, pool: _Pool, start: str, tmp_path: Path
) -> tuple[list[EpochChange], list[EpochChange], Any]:
    """the owner's reader's records of the table, after it wrote every owed file it found; then a platform reader of
    every key (``*.<table>.e``): its records, and ``delta_range_keys`` over its range."""
    owner = EpochGenerationReader(bus, tenants=PodTenants(schema=_POD))
    head = await owner.read(VERSIONED)
    assert head is not None, "the owner's reader sees the table's change"
    owned = list((await owner.changes_after(VERSIONED, start, head)).changes)
    recreator = DeltaRecreator(
        [_owner_followed()],
        pool,
        owner,
        root=tmp_path,
        notes=PoolNotedKeysReader(pool, notes_schema="platform", tenant_token=schema_tenant(_POD)),
    )
    for record in owned:
        if record.delta_file_owed is not None:
            assert await recreator.confirm_owed(VERSIONED, record) == "recreated"
    platform = EpochGenerationReader(bus)
    end = await platform.read(VERSIONED) or head
    seen = list((await platform.changes_after(VERSIONED, start, end)).changes)
    (span,) = await delta_file_ranges(platform, {VERSIONED: (start, end)})
    reads = {
        str(record.file): read_delta_key_rows(tmp_path / str(record.file), state_column=SCOPE, table=VERSIONED)
        for record in span.records
        if record.file is not None
    }
    return owned, seen, delta_range_keys(span, reads)


async def test_an_undeclared_pod_tables_bracket_is_one_record_under_the_owner_s_key_and_read_from_its_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a window of too many rows of a table naming no tenancy, kept in a pod's own schema, is recorded under
    any key but the one its owner's reader reads (``_all``: ``PodTenants(schema=...).keys_for``), or under two. It was
    a pair: the bracket under ``s-<schema>`` (naming no file) and ``_all`` (naming the owed one), so a platform reader
    of ``*.<table>.e`` met the change twice, and ``delta_range_keys`` answered the ``s-`` record ``unknown``
    (``no_file``): a reader of every key started again from a full. Now one record, under ``_all``: the owner finds it
    and writes its file, the platform reader sees the change once and answers it from the file. The relation's key is
    its restore declaration's, so no registry is asked about the table (nothing reported undeclared)."""
    await asyncio.to_thread(load_declared_collections)
    before = _undeclared_count(VERSIONED)
    pool = _bulk_pool(_UNDECLARED_RESULTS)
    bus = FakeNatsClient()
    source = await _logged_on(bus)
    start = f"{(await source.log_state()).incarnation}:0"  # type: ignore[union-attr]
    since, until = _at(_START - 1), _at(_START + 1)
    with caplog.at_level(logging.ERROR, logger="threetears.core.collections.undeclared_tables"):
        await announce_window(
            pool,
            generation_source=source,
            notes_schema="platform",
            since=since,
            until=until,
            why="recovery",
            owners_write_owed=_Gate(lambda relation: relation.schema == _POD),
        )
    assert [r for r in caplog.records if VERSIONED in r.getMessage()] == []
    assert _undeclared_count(VERSIONED) == before, "no registry asked about the table"
    assert await _by_key(bus, schema_tenant(_POD)) == [], "nothing under the schema's key: its owner never reads it"
    everyone = await _by_key(bus, None)
    assert [(record.keys_unknown, record.delta_file_owed) for record in everyone] == [(True, "keys")]
    assert (everyone[0].s_min, everyone[0].s_max) == epoch_range((since, until))

    owned, seen, keys = await _owner_confirms_and_platform_reads(bus, pool, start, tmp_path)
    assert [record.delta_file for record in owned] == [everyone[0].delta_file], "the owner's reader sees the record"
    assert [record.keys_unknown for record in seen] == [True], "a reader of every key sees the change once"
    assert keys.outcome == "known", keys


async def test_an_undeclared_pod_tables_named_rows_go_under_the_owner_s_key_and_owe_their_file(tmp_path: Path) -> None:
    """Flips if a lost window's few rows of a table naming no tenancy, kept in a pod's own schema, are recorded under
    ``s-<schema>``: its owner's reader (``_all``) never sees them, so the owner never hears of the rows, and their record
    names no owed file (``owner_reads`` refuses the key), which a reader of every key answers ``unknown``. Now they go
    under ``_all``, the one key, naming an owed ``keys`` file the owner writes from the record alone."""
    await asyncio.to_thread(load_declared_collections)
    pool = _Pool()
    pool.declared = {VERSIONED: _UNDECLARED_RESULTS}
    pool.owner_schema(_POD)
    pool.version("CA", "run1", "c1", (int(_START * 1000) + 5) << 15, schema=_POD)
    pool.version("CA", "run1", "c2", (int(_START * 1000) + 6) << 15, schema=_POD)
    bus = FakeNatsClient()
    source = await _logged_on(bus)
    start = f"{(await source.log_state()).incarnation}:0"  # type: ignore[union-attr]
    await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: relation.schema == _POD),
    )
    assert await _by_key(bus, schema_tenant(_POD)) == [], "nothing under the schema's key: its owner never reads it"
    (record,) = await _by_key(bus, None)
    assert sorted(tuple(row.ids) for row in record.rows or ()) == [("CA", "run1", "c1"), ("CA", "run1", "c2")]
    assert record.delta_file_owed == "keys"

    owned, seen, keys = await _owner_confirms_and_platform_reads(bus, pool, start, tmp_path)
    assert [change.delta_file for change in owned] == [record.delta_file], "the owner's reader sees the rows"
    assert len(seen) == 1, "a reader of every key sees the change once"
    assert keys.outcome == "known", keys


async def test_a_by_schema_tables_named_rows_stay_under_its_schema_s_key() -> None:
    """Flips if the one rule moves a by-schema table's rows off ``s-<schema>``, the one key its owner reads."""
    pool = _Pool()
    pool.declared = {VERSIONED: RESULTS}
    pool.owner_schema(_POD)
    pool.version("CA", "run1", "c1", (int(_START * 1000) + 5) << 15, schema=_POD)
    bus = FakeNatsClient()
    source = await _logged_on(bus)
    await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: relation.schema == _POD),
    )
    (record,) = await _by_key(bus, schema_tenant(_POD))
    assert [tuple(row.ids) for row in record.rows or ()] == [("CA", "run1", "c1")] and record.delta_file_owed == "keys"
    assert await _by_key(bus, None) == []


@pytest.mark.parametrize("schema", [_POD, "platform"])
@pytest.mark.parametrize(
    "tenancy",
    [TENANT_BY_SCHEMA, tenant_column("run_id"), no_tenant("a platform-wide test table"), TENANCY_UNDECLARED],
    ids=["by-schema", "by-column", "no-tenant", "undeclared"],
)
async def test_every_writer_keys_a_relation_s_change_where_its_owner_s_reader_reads_it(
    schema: str, tenancy: Tenancy
) -> None:
    """Flips if any writer of a change derives its key by a rule of its own: a lost window's rows and brackets
    (``record_tenant``), the restore's rows (``tenant_value_sql``), and a live write's rowless record (``advance_for_write``) each name the one key the owner's reader reads the relation under
    (``owner_reads``, ``PodTenants(schema=...).keys_for``), for a change of no one row."""
    pool = _Pool()
    pool.declared = {VERSIONED: RESULTS}
    if schema != "platform":
        pool.owner_schema(schema)
    (relation,) = [replace(r, tenancy=tenancy) for r in await restored_tables(pool) if r.schema == schema]
    key = record_tenant(schema, tenancy)
    assert owner_reads(schema, tenancy, key), "the owner's reader reads the rule's key"
    assert (key or "_all") in PodTenants(schema=schema).keys_for(tenancy)
    if tenancy.kind != "column":
        assert tenant_value_sql(relation) == ("NULL::text" if key is None else f"'{key}'::text")
    recorded = _Tenants()
    await advance_for_write(recorded, VERSIONED, None, schema=schema, tenancy=tenancy)
    assert recorded.tenants == [key], "a live rowless write names the same key"


async def test_a_by_schema_tables_bracket_still_names_its_owed_file_under_its_schema_s_key() -> None:
    """Flips if the owner-key rule moves a by-schema table's owed bracket off ``s-<schema>``, the one key its owner
    reads (``TENANT_BY_SCHEMA``)."""
    pool = _bulk_pool(RESULTS)
    bus = FakeNatsClient()
    source = await _logged_on(bus)
    await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: relation.schema == _POD),
    )
    pods, everyone = await _by_key(bus, schema_tenant(_POD)), await _by_key(bus, None)
    assert [(record.keys_unknown, record.delta_file_owed) for record in pods] == [(True, "keys")]
    assert everyone == []


#: the versioned table declared tenant by its nullable :data:`REGION` (in no key): a row naming a region goes under
#: that region's key (``v-<region>``), a row naming none under ``_all``, the key the table's owner reads
_BY_REGION: Final = TableSchema(
    name=VERSIONED,
    primary_key=(SCOPE, "run_id", "candidate"),
    columns=[
        Column(SCOPE, STRING_TYPE),
        Column("run_id", STRING_TYPE),
        Column("candidate", STRING_TYPE),
        Column("votes", BIGINT_TYPE),
        Column(REGION, STRING_TYPE, nullable=True),
    ],
    tenancy=tenant_column(REGION),
    row_epoch=row_versions(SCOPE, epochs=EPOCHS, scope_prefix="state:"),
    l1_eviction=Declared(Policy.EVICTABLE, "a test's versioned table, tenant by a nullable column"),
)

#: the versioned table declared tenant by its run: a run deleted (its prefix naming the run) is that run's tenant's
_BY_RUN: Final = TableSchema(
    name=VERSIONED,
    primary_key=(SCOPE, "run_id", "candidate"),
    columns=[
        Column(SCOPE, STRING_TYPE),
        Column("run_id", STRING_TYPE),
        Column("candidate", STRING_TYPE),
        Column("votes", BIGINT_TYPE),
    ],
    tenancy=tenant_column("run_id"),
    row_epoch=row_versions(SCOPE, epochs=EPOCHS, scope_prefix="state:"),
    l1_eviction=Declared(Policy.EVICTABLE, "a test's versioned table, tenant by its run"),
)


def _rows_of(records: Sequence[EpochChange]) -> list[tuple[list[list[str]], str | None]]:
    """each record's rows' keys, and the kind of owed file it names."""
    return [([list(row.ids) for row in record.rows or ()], record.delta_file_owed) for record in records]


async def test_a_column_tables_rows_owe_a_file_on_the_owner_s_key_alone_and_every_other_key_s_rows_are_as_before() -> (
    None
):
    """Flips if a window's rows of a column table (each under its own tenant's key) are one advance naming one owed
    file: its records then go under each customer's key, which the table's owner (``PodTenants(schema=...)``, reading
    such a table under ``_all``) never reads, so the file is never written whole (the epoch source refuses an owed
    file over two tenants, and the table's announce fails). Each tenant's rows are their own advance; only the
    ``_all`` rows (a ``NULL`` tenant column) owe; a customer's rows name none, as before owed files."""
    pool = _Pool()
    pool.declared = {VERSIONED: _BY_REGION}
    pool.owner_schema(_POD)
    pool.version("CA", "r1", "c1", (int(_START * 1000) + 5) << 15, schema=_POD, region="r1")
    pool.version("CA", "r1", "c2", (int(_START * 1000) + 6) << 15, schema=_POD, region="r1")
    pool.version("CA", "r2", "c1", (int(_START * 1000) + 7) << 15, schema=_POD)
    bus = FakeNatsClient()
    source = await _logged_on(bus)
    done = await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: relation.schema == _POD),
    )
    assert done.advanced == (VERSIONED,) and not done.failed, "no advance spans two keys"
    customer = await _by_key(bus, record_tenant(_POD, tenant_column(REGION), "r1"))
    assert _rows_of(customer) == [([["CA", "r1", "c1"], ["CA", "r1", "c2"]], None)], "a customer's rows name none"
    assert all(record.delta_file is None for record in customer)
    assert _rows_of(await _by_key(bus, None)) == [([["CA", "r2", "c1"]], "keys")], "the owner's key's rows owe"


async def test_a_column_tables_rowless_change_under_a_customer_s_key_names_no_owed_file() -> None:
    """Flips if a rowless record of a column table under a customer's key (a run deleted, its prefix naming the run's
    tenant) names an owed file: the table's owner reads it under ``_all`` alone, so a file named there is never
    written, and every platform reader of the table waits on it for ever. Its rows of that tenant name none either."""
    pool = _Pool()
    pool.declared = {VERSIONED: _BY_RUN}
    pool.owner_schema(_POD)
    pool.run_marker("CA", "r1", int(_START * 1000) << 15, schema=_POD)
    pool.version("CA", "r1", "c1", (int(_START * 1000) + 5) << 15, schema=_POD)
    bus = FakeNatsClient()
    source = await _logged_on(bus)
    done = await announce_window(
        pool,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: relation.schema == _POD),
    )
    assert done.advanced == (VERSIONED,) and not done.failed
    run, rows = await _by_key(bus, record_tenant(_POD, tenant_column("run_id"), "r1"))
    assert run.whole_table and not run.rows and run.prefixes, "the run deleted: rowless, under the run's key"
    assert run.delta_file is None and run.delta_file_owed is None
    assert _rows_of([rows]) == [([["CA", "r1", "c1"]], None)]
    assert await _by_key(bus, None) == [], "nothing under the owner's key: the window held no row of no tenant"


class _RunDeletedThenRewrittenPool(_Pool):
    """the database: the versioned table alone declared; in the dead writer's window one of its runs deleted twice
    (two run markers, the newer the one L3 hides by), then one of its rows written again under it."""

    def __init__(self) -> None:
        super().__init__()
        self.declared = {VERSIONED: RESULTS}
        self.run_marker("CA", "run9", int(_START * 1000) << 15)
        self.run_marker("CA", "run9", (int(_START * 1000) << 15) + 7)
        self.version("CA", "run9", "c1", (int(_START * 1000) << 15) + 9)


class _DatedSource(_Source):
    """a recording source that records a whole change's prefixes and each prefix's delete epoch."""

    def __init__(self) -> None:
        super().__init__()
        self.whole: list[tuple[int, list[dict[str, str]] | None, list[int] | None]] = []

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        prefixes: Sequence[Any] | None = None,
        reason: str | None = None,
        run_deleted_at: Sequence[int] | None = None,
    ) -> str:
        token = await super().advance_with_change(table_name, rows, keys_unknown=keys_unknown)
        if rows is None and not keys_unknown:
            self.whole.append(
                (
                    len(self.records) - 1,
                    None if prefixes is None else [dict(prefix) for prefix in prefixes],
                    None if run_deleted_at is None else list(run_deleted_at),
                )
            )
        return token


async def test_a_dead_writer_s_run_deleted_is_recorded_dated_and_before_the_rows_written_again() -> None:
    """Flips if a run deleted in a dead writer's window is recorded without each prefix's delete epoch (a copy of a
    table that opts in to delta files cannot tell it from an older writer's load, so it reloads what the prefixes name
    from the writer's next full), with an epoch other than the newest marker's (the one L3 hides rows by), or after
    the window's rows (a copy clearing the prefix at the record's epoch would then remove a row the window wrote again
    under it)."""
    nats, pool, source = FakeNatsClient(), _RunDeletedThenRewrittenPool(), _DatedSource()
    clock = _Clock()
    writer = _backstop(nats, "writer", _Clock(), source, pool, WriteLedger(clock=clock))
    holder = _backstop(nats, "holder", clock, source, pool, WriteLedger(clock=clock))
    await writer.beat()
    clock.at += _STALE + 1
    assert (await holder.recover_pass()).recovered == ("writer",)

    assert len(source.whole) == 1, "the run deleted is recorded whole, once"
    at, prefixes, deleted_at = source.whole[0]
    assert prefixes is not None and len(prefixes) == 1
    assert deleted_at == [(int(_START * 1000) << 15) + 7], "each prefix's newest delete epoch"
    rows = [index for index, (_, named, _) in enumerate(source.records) if named]
    assert rows and all(at < index for index in rows), "the run deleted is recorded before the rows written again"


#: the record bound a recording source holds each record to (``epoch_change._EPOCH_CHANGE_MAX_RECORD_BYTES``)
_RECORD_BOUND = 256 * 1024

#: the runs a whole load deleted (2026-12-05: ``lsf_county_projections``, whose one record of them was 392,639 bytes)
_LOAD_RUNS = 3734


class _ManyRunsDeletedPool(_Pool):
    """the database: the versioned table alone declared, a whole load's runs deleted (one run marker each) in the dead
    writer's window, each run's id shaped like a model run's (``test_restored_reach._deleted_runs``)."""

    def __init__(self) -> None:
        super().__init__()
        self.declared = {VERSIONED: RESULTS}
        states = ("PA", "GA", "AZ", "MI", "WI", "NV", "NC")
        for run in range(_LOAD_RUNS):
            state = states[run % len(states)]
            self.run_marker(
                state,
                f"2026-11-03-G-{state}-{run % 40:02d}-{run:08x}-5d1c-7a4e-9b2f-{run * 7919:012x}",
                (int(_START * 1000) << 15) + run,
            )


class _BoundSource(_Source):
    """a recording source that stores each whole change's record as the epoch log does (``epoch_change_body``, which
    refuses one past the record bound), and fails its whole advance numbered ``fail_at`` (from 0) once."""

    def __init__(self) -> None:
        super().__init__()
        self.stored: list[tuple[list[dict[str, str]], list[int] | None, int]] = []
        self.fail_at: int | None = None
        self._tried = 0

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        prefixes: Sequence[Any] | None = None,
        reason: str | None = None,
        run_deleted_at: Sequence[int] | None = None,
    ) -> str:
        if rows is None and not keys_unknown and prefixes:
            tried, self._tried = self._tried, self._tried + 1
            if tried == self.fail_at:
                raise GenerationUnavailableError("the epoch bucket is away")
            body = epoch_change_body(table_name, None, prefixes=prefixes, reason=reason, run_deleted_at=run_deleted_at)
            self.stored.append(
                (
                    [dict(prefix) for prefix in prefixes],
                    None if run_deleted_at is None else list(run_deleted_at),
                    len(body),
                )
            )
        return await super().advance_with_change(table_name, rows, keys_unknown=keys_unknown)


@pytest.fixture
def many_runs_deleted() -> _ManyRunsDeletedPool:
    """the pool, built off the event loop: 3,734 markers inserted one by one hold a loop turn for seconds."""
    return _ManyRunsDeletedPool()


def _named(stored: Sequence[tuple[list[dict[str, str]], list[int] | None, int]]) -> list[tuple[str, int]]:
    """each prefix the stored records name, as its run and delete epoch, in the order named."""
    return [
        (prefix["run_id"], epoch)
        for prefixes, epochs, _ in stored
        for prefix, epoch in zip(prefixes, epochs or [], strict=True)
    ]


def _deleted() -> list[tuple[str, int]]:
    """every run :class:`_ManyRunsDeletedPool` deleted, as its run and delete epoch, in the order the change names
    them (the run markers' key order: its scope, then its run, the run's id naming its state first)."""
    states = ("PA", "GA", "AZ", "MI", "WI", "NV", "NC")
    return sorted(
        (
            f"2026-11-03-G-{states[run % 7]}-{run % 40:02d}-{run:08x}-5d1c-7a4e-9b2f-{run * 7919:012x}",
            (int(_START * 1000) << 15) + run,
        )
        for run in range(_LOAD_RUNS)
    )


async def test_a_dead_writer_s_3734_runs_deleted_are_recorded_as_several_records_each_within_the_bound(
    many_runs_deleted: _ManyRunsDeletedPool,
) -> None:
    """Flips if a dead writer's window holding a whole load's runs deleted is recorded as ONE whole-table record of
    every prefix (past the 262,144-byte bound: the advance raises on every try and the window is never repaired), or
    if the split drops a prefix, names one twice, loses its delete epoch, or counts the one change as several
    reloads."""
    nats, pool, source = FakeNatsClient(), many_runs_deleted, _BoundSource()
    clock = _Clock()
    writer = _backstop(nats, "writer", _Clock(), source, pool, WriteLedger(clock=clock))
    holder = _backstop(nats, "holder", clock, source, pool, WriteLedger(clock=clock))
    await writer.beat()
    clock.at += _STALE + 1
    before = _lost_writes_reloads(VERSIONED)

    done = await holder.recover_pass()

    assert done.recovered == ("writer",) and done.failed == (), "the window is repaired"
    assert len(source.stored) > 1, "the prefixes are split across records"
    assert all(size <= _RECORD_BOUND for _, _, size in source.stored), [size for _, _, size in source.stored]
    named = _named(source.stored)
    assert named == _deleted(), "every prefix once, in the change's order, each with its own delete epoch"
    assert _lost_writes_reloads(VERSIONED) == before + 1, "one change deleted, one reload counted"


async def test_a_split_run_deleted_cut_short_after_its_first_record_is_named_whole_by_the_next_try(
    many_runs_deleted: _ManyRunsDeletedPool,
) -> None:
    """Flips if a dead writer's window whose split run deleted failed after its first record landed is taken as
    repaired (its key deleted with the later prefixes never named: every follower keeps rows L3 deleted), or if the
    next try does not name every prefix (naming the first run's again is harmless: a follower drops it twice)."""
    nats, pool, source = FakeNatsClient(), many_runs_deleted, _BoundSource()
    clock = _Clock()
    writer = _backstop(nats, "writer", _Clock(), source, pool, WriteLedger(clock=clock))
    holder = _backstop(nats, "holder", clock, source, pool, WriteLedger(clock=clock))
    await writer.beat()
    clock.at += _STALE + 1
    source.fail_at = 1

    first = await holder.recover_pass()
    assert first.failed == ("writer",) and first.recovered == (), "a window cut short is not repaired"
    assert len(source.stored) == 1, "the first record landed, the second failed"
    bucket = await KVLease(nats, pod_id="reader").bucket()
    assert await bucket.get(key=writer.key) is not None, "the dead writer's key is kept for the next try"
    landed = len(source.stored)

    clock.at += 5  # past the first wait (one beat)
    again = await holder.recover_pass()

    assert again.recovered == ("writer",), "the next try repairs the window"
    redone = _named(source.stored[landed:])
    assert redone == _deleted(), "every prefix named by the redo, once, in order"
    assert all(size <= _RECORD_BOUND for _, _, size in source.stored)
    assert await bucket.get(key=writer.key) is None, "the key is deleted once every record landed"


async def test_a_split_run_deleted_of_an_owner_of_owed_files_names_one_owed_file_and_its_own_dates_each_run(
    many_runs_deleted: _ManyRunsDeletedPool,
) -> None:
    """Flips if a split run deleted, recorded for an owner that writes owed files, shares one owed file across its
    records (the owner writes each file from its own record's prefixes alone), names a run with no owed file, or
    loses a run's own delete epochs beside it (owner's ruling 2026-12-08)."""
    source = await _logged()
    await announce_window(
        many_runs_deleted,
        generation_source=source,
        notes_schema="platform",
        since=_at(_START - 1),
        until=_at(_START + 1),
        why="recovery",
        owners_write_owed=_Gate(lambda relation: relation.table == VERSIONED),
    )
    runs = [record for record in await _recorded(source, VERSIONED) if record.whole_table]
    assert len(runs) > 1, "the prefixes are split across records"
    assert all(record.delta_file_owed == "keys" and record.delta_file_unconfirmed for record in runs)
    assert len({record.delta_file for record in runs}) == len(runs), "one owed file a record"
    assert all(
        record.prefixes and record.run_deleted_at and len(record.run_deleted_at) == len(record.prefixes)
        for record in runs
    ), "each run its own delete epochs, one a prefix"
    named = [
        (prefix["run_id"], epoch)
        for record in runs
        for prefix, epoch in zip(record.prefixes or [], record.run_deleted_at or [], strict=True)
    ]
    assert named == _deleted(), "every prefix once, in the change's order, each with its own delete epoch"


async def test_a_stopped_and_a_recovered_writer_s_beat_keys_leave_nothing_in_the_leases_bucket() -> None:
    """Flips if a writer's beat key outlives its process in the shared, bounded leases bucket: a clean stop or the
    recovery of a dead writer leaving a delete marker that is never written over (the key names a process id no process
    takes again), kept until the hub's next start swept it and listed by every recovery pass meanwhile."""
    nats, pool, source = FakeNatsClient(), _Pool(), _Source()
    writer_clock, holder_clock, clean_clock = _Clock(), _Clock(), _Clock()
    writer = _backstop(nats, "writer", writer_clock, source, pool, WriteLedger(clock=writer_clock), recover=False)
    holder = _backstop(nats, "holder", holder_clock, source, pool, WriteLedger(clock=holder_clock))
    clean = _backstop(nats, "clean", clean_clock, source, pool, WriteLedger(clock=clean_clock), recover=False)
    bucket = await nats.kv_bucket(name="leases")

    await writer.beat()  # then it died
    await clean.start()
    assert await _beaten(bucket, clean.key)
    assert await clean.stop(drain_seconds=0) == 0
    holder_clock.at = writer_clock.at + _STALE + 5
    await holder.beat()
    assert (await holder.recover_pass()).recovered == ("writer",)

    bucket.advance_clock(timedelta(seconds=6))  # past a removal marker's lifetime (lease.RELEASED_MARKER_TTL)
    assert bucket.stored_messages == 1, "only the live holder's beat is left"
    assert await bucket.get(key=holder.key) is not None
