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
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from prometheus_client import REGISTRY

from packages.core.tests.unit.collections.epoch_range_db import RESULTS, RUNS, STAMPED, VERSIONED, RangeDb
from threetears.core.collections.epoch_change import ChangedRow, epoch_change_body
from threetears.core.collections.lost_writes import WriteBackstop, WriterBeats
from threetears.core.coordination.lease import KVLease
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.utils.write_ledger import CLOCK_SKEW, WRITE_GRACE, WriteLedger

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


async def test_a_retry_that_hangs_never_holds_a_stop_past_its_drain() -> None:
    """Flips if a lost advance whose retry never answers (an epoch bucket that hangs) holds stop() past drain_seconds:
    the retry is bounded, stays held, and the stop beats once more so recovery announces it."""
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
    assert left == 1
    assert asyncio.get_running_loop().time() - started < 2
    assert await bucket.get(key=backstop.key) is not None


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
