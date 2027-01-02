"""The log keeper anchors the change log, raises its bound once an anchor is in, and sets the fill gauge on its timer.

Design: ``docs/design-change-log-stays-under-its-bound.md``, "How the log stays under its bound". A reset record
replaces its table's older records (``Nats-Rollup: sub``); where that table held the log's oldest record the log's first
sequence would jump forward and every quiet follower whose mark is older would be judged ``aged_out``: a false recovery.
The keeper's anchor, a record on a key no reset names, written at declare, at restore (first) and every quiet-pass
interval, keeps the first sequence moving only by age.

The fake change log rolls up as the stream does: a reset record appended with ``supersedes`` drops its
key's older records, and removing the first record moves ``first_seq`` to the next held (``memstore.go:2004``). The
live check is ``packages/core/tests/integration/test_log_keeper_anchors_live.py``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from threetears.core.collections.epoch_change import ChangedRow, EpochChange, quiet_pass_interval
from threetears.core.collections.log_keeper import LogKeeper
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.collections.quiet_cleanup import LoadGate
from threetears.core.ddl.row_epoch import restore_floor
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochChangeRetention, EpochGenerationSource
from threetears.nats import KvError, set_default_namespace

from packages.core.tests.unit.collections.restore_pool import (
    RestorePool as _Pool,
    RING as _RING,
    TABLE as _TABLE,
    lost_log as _lost_log,
    restored_records as _restored_records,
)

#: the anchors' table and key, spelled here so a keeper that writes none fails on behaviour, not on an import
_ANCHOR = "threetears_log_anchor"
_ANCHOR_KEY = f"_all.{_ANCHOR}.e"


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("logkeeperanchors")


class _Clock:
    """the keeper's monotonic clock, moved by the test."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _keeper(pool: _Pool, source: EpochGenerationSource, **kwargs: Any) -> LogKeeper:
    return LogKeeper(pool, schema=_RING, log=source, **kwargs)


async def _records(source: EpochGenerationSource) -> list[EpochChange]:
    state = await source.log_state()
    assert state is not None
    found = [await source.epoch_at(seq) for seq in range(state.first_seq, state.last_seq + 1)]
    return [record for record in found if record is not None]


async def test_a_declared_log_starts_with_an_anchor() -> None:
    """Flips if the keeper declares a log without an anchor as its first record, on ``_all`` (a key no reset names),
    naming X of the keeper's first mark as its ``s_min`` (so the cleanup floor is defined while it is the oldest)."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    now = datetime.now(UTC)
    pool = _Pool("none", now, [])

    done = await _keeper(pool, source).run_pass()

    assert done.started is not None and done.anchor is not None, done
    first = await bus.change_log(EPOCH_CHANGES_BUCKET).at(1)
    assert first is not None and first.key == _ANCHOR_KEY, first
    [anchor] = await _records(source)
    assert anchor.table == _ANCHOR and anchor.keys_unknown, anchor
    assert anchor.s_min == restore_floor(int(now.timestamp() * 1000)), anchor


async def test_a_restored_log_s_first_record_is_an_anchor_before_any_restored_record() -> None:
    """Flips if a restore appends any record before its anchor, or the anchor names a higher ``s_min`` than X of the
    lost log's oldest mark (the cleanup floor it gives would then pass a restored record's)."""
    _bus, source, lost = await _lost_log()
    now = datetime.now(UTC)
    mark_at = now - timedelta(minutes=5)
    floor = restore_floor(int(mark_at.timestamp() * 1000))
    pool = _Pool(
        lost,
        now,
        [
            {"log_incarnation": lost, "seq": 0, "at": mark_at, "id": 1},
            {"log_incarnation": lost, "seq": 3, "at": now - timedelta(minutes=1), "id": 2},
        ],
    )
    pool.scopes = [("state:CA", floor + 10)]
    pool.versions = [("CA", "r1", "ann", floor + 5, False)]

    done = await _keeper(pool, source).run_pass()

    assert done.restored is not None, done
    records = await _restored_records(source)
    assert [record.table for record in records] == [_ANCHOR, _TABLE], records
    assert records[0].s_min == floor, "X of the lost log's oldest mark"


async def test_a_second_anchor_is_written_after_a_quiet_pass_interval() -> None:
    """Flips if the keeper anchors again before a quiet-pass interval (the log's max_age over 4) or not after one."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    clock = _Clock()
    pool = _Pool("none", datetime.now(UTC), [])
    keeper = _keeper(pool, source, clock=clock)
    assert (await keeper.run_pass()).anchor is not None
    state = await source.log_state()
    every = quiet_pass_interval(state).total_seconds()
    assert every == timedelta(hours=6).total_seconds(), "4 per retention at the default 24 h"

    clock.now += every - 1
    assert (await keeper.run_pass()).anchor is None
    clock.now += 1
    assert (await keeper.run_pass()).anchor is not None
    assert [record.table for record in await _records(source)].count(_ANCHOR) == 2


async def test_a_log_with_no_label_gets_one_so_that_the_next_pass_sees_it_come_back_empty() -> None:
    """a log from before there were labels. Its writers label nothing where a keeper runs, so the keeper alone can: a log
    back empty under its old settings is else taken for the one it was, and never restored."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, restored_from_l3=True)
    incarnation = await source.start_log()
    for _ in range(3):
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["CA", "r1", "ann"])], tenant="rpt")
    state = await source.log_state()
    assert state is not None and not state.tells_its_loss
    now = datetime.now(UTC)
    pool = _Pool(incarnation, now, [{"log_incarnation": incarnation, "seq": 3, "at": now, "id": 1}])
    keeper = _keeper(pool, source)

    done = await keeper.run_pass()

    state = await source.log_state()
    assert done.restored is None and state is not None and state.tells_its_loss
    assert state.incarnation == incarnation, "only the label is new"

    bus.change_log(EPOCH_CHANGES_BUCKET).empty_as_it_was()
    done = await keeper.run_pass()

    assert done.restored is not None, done
    state = await source.log_state()
    assert state is not None and state.incarnation != incarnation


async def test_a_reset_rolling_up_the_oldest_record_leaves_a_quiet_follower_complete() -> None:
    """The central case. Flips if, once a reset's rollup removes the table that held the log's oldest record, the log's
    first sequence moves past the oldest anchor, so a quiet follower of another table is walked ``aged_out`` (a false
    recovery) instead of complete."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    keeper = _keeper(_Pool("none", datetime.now(UTC), []), source)
    await keeper.run_pass()  # declares the log, its anchor first
    await keeper.run_pass()  # the anchor is in: the bound is raised and rollups turned on
    head = await source.log_state()
    assert head is not None
    # a quiet table's follower, its mark at the head before the loaded table's first record
    quiet_mark = f"{head.incarnation}:{head.last_seq}"
    await source.advance_with_change(_TABLE, [ChangedRow(ids=["CA", "r1", "ann"])])
    await source.advance_with_change(_TABLE, [ChangedRow(ids=["CA", "r1", "bob"])])
    reset = await source.advance_with_change(_TABLE, None, reason="reset")

    state = await source.log_state()
    assert state is not None
    held = await bus.change_log(EPOCH_CHANGES_BUCKET).records_after(f"_all.{_TABLE}.e", 0, state.last_seq)
    assert [f"{state.incarnation}:{entry.seq}" for entry in held] == [reset], "the reset rolled up its table's records"
    anchors = [record for record in await _records(source) if record.table == _ANCHOR]
    assert anchors and state.first_seq <= int(anchors[0].token.rpartition(":")[2]), state
    # the quiet table wrote nothing since its mark, so its generation read is its mark: the walk is complete exactly
    # while the log still holds the sequence after the mark (generation.py changes_after: first_seq <= mark + 1)
    walk = await source.changes_after("quiet_rows", quiet_mark, quiet_mark)
    assert walk.complete, walk
    assert not (await source.quiet_after("quiet_rows", quiet_mark)).aged_out


async def test_the_scrub_skips_the_anchor_and_a_removed_sequence() -> None:
    """Flips if the scrub counts an anchor as a record a restore cannot read back, or fails on a sequence a rollup
    removed (``epoch_at`` answers None for it)."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database=_RING)
    incarnation = await source.start_log()
    await source.raise_bound(rollups=True)
    now = datetime.now(UTC)
    pool = _Pool(incarnation, now, [{"log_incarnation": incarnation, "seq": 0, "at": now, "id": 1}])
    pool.own = [_TABLE]
    await source.advance_with_change(_ANCHOR, None, keys_unknown=True, tenant="_all")
    gone = await source.advance_with_change(_TABLE, [ChangedRow(ids=["CA", "r1", "old"])], tenant="s-gone")
    # a reset of that key alone rolls the record up: its sequence is a hole the scrub meets
    await source.advance_with_change(_TABLE, None, reason="reset", tenant="s-gone")
    await source.advance_with_change(_TABLE, [ChangedRow(ids=["CA", "r1", "ann"])])
    assert await source.epoch_at(int(gone.rpartition(":")[2])) is None
    keeper = _keeper(pool, source, scrub_every=timedelta(0))

    await keeper.run_pass()  # the first pass's scrub takes the head the next one checks up to
    scrubbed = (await keeper.run_pass()).scrub

    assert scrubbed.missing == 0, scrubbed
    assert scrubbed.checked == 2, "the table's held records (the reset, ann): anchors and the rolled-up hole skipped"


class _RaisingSource(EpochGenerationSource):
    """a source that offers ``raise_bound`` (the epoch order's public method), each call recorded with whether the log
    held an anchor at that moment."""

    def __init__(self, bus: FakeNatsClient) -> None:
        super().__init__(bus)
        self.bus = bus
        self.raised: list[tuple[bool, bool]] = []

    async def raise_bound(self, *, rollups: bool) -> None:
        held = await self.bus.change_log(EPOCH_CHANGES_BUCKET).records_after(_ANCHOR_KEY, 0, 1 << 40)
        self.raised.append((rollups, bool(held)))


async def test_the_bound_is_raised_with_rollups_only_after_an_anchor_once_per_lease_claim() -> None:
    """Flips if the keeper asks for the raise before its anchor is in the log, without rollups, more than once per lease
    claim and log, or not again after a new claim."""
    bus = FakeNatsClient()
    source = _RaisingSource(bus)
    keeper = _keeper(_Pool("none", datetime.now(UTC), []), source)

    await keeper.run_pass()
    await keeper.run_pass()
    await keeper.run_pass()
    assert source.raised == [(True, True)], source.raised
    keeper.lease_claimed()
    await keeper.run_pass()
    assert source.raised == [(True, True), (True, True)], source.raised


async def test_the_fill_gauge_is_set_by_a_keeper_mark_with_no_scrape(caplog: pytest.LogCaptureFixture) -> None:
    """Flips if a keeper's mark does not observe the log's fill (``observe_change_log_fill``): the gauge and its 75 %
    WARNING would then wait for a Prometheus scrape."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, change_retention=EpochChangeRetention(max_bytes=3000))
    incarnation = await source.start_log()
    for each in range(17):
        await source.advance_with_change(_TABLE, [ChangedRow(ids=[f"row-{each:04d}"])])
    calls: list[float | None] = []
    observe = source.observe_change_log_fill

    async def counted() -> float | None:
        ratio = await observe()
        calls.append(ratio)
        return ratio

    source.observe_change_log_fill = counted  # type: ignore[method-assign]
    pool = _Pool(incarnation, datetime.now(UTC), [])
    with caplog.at_level(logging.WARNING):
        assert (await _keeper(pool, source).run_pass()).marked
    assert len(calls) == 1 and calls[0] is not None and calls[0] > 0.75, calls
    assert any("nearly full" in record.getMessage() for record in caplog.records)


async def test_the_load_gate_ignores_an_anchor() -> None:
    """Flips if a change-log load gate hears the keeper's anchor as a load (it would pause cleanup for its quiet time at
    every anchor), or stops hearing a write."""
    listeners: list[Any] = []

    def on_record(listener: Any) -> Any:
        listeners.append(listener)
        return lambda: None

    gate = LoadGate.from_change_log(on_record, quiet_after=30.0)
    assert await gate.look() == frozenset()
    listeners[0](EpochChange(table=_ANCHOR, token="i:1", keys_unknown=True))
    assert not gate.stirred, "an anchor is no load"
    listeners[0](EpochChange(table=_TABLE, token="i:2", keys_unknown=True))
    assert gate.stirred, "a write is"
    gate.close()


async def test_a_log_whose_opening_failed_holds_its_anchor_refuses_writes_and_the_next_pass_opens_it() -> None:
    """Flips if a declaration whose opening failed leaves a log a writer can append to before it is opened, loses its
    anchor, or stays unopened after the keeper's next pass (no timer: the pass declares it again)."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, restored_from_l3=True)
    keeper = _keeper(_Pool("none", datetime.now(UTC), []), source)
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    log.refuse_open = KvError("the opening refused, as the real log raises it")

    with pytest.raises(GenerationUnavailableError):
        await keeper.run_pass()
    first = await log.at(1)
    assert first is not None and first.key == _ANCHOR_KEY, first
    with pytest.raises(GenerationUnavailableError):
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["held"])])

    log.refuse_open = None
    done = await keeper.run_pass()
    assert done.adopted is not None, done
    token = await source.advance_with_change(_TABLE, [ChangedRow(ids=["after"])])
    held = await log.records_after(f"_all.{_TABLE}.e", 0, int(token.rpartition(":")[2]))
    assert [f"{done.adopted}:{entry.seq}" for entry in held] == [token], "only the write after the opening"


async def test_a_write_waiting_for_a_log_open_only_to_its_anchor_lands_once_the_keeper_opens_it() -> None:
    """Flips if a writer waiting for the keeper takes a log that holds only its anchor as put back: the log is present
    but still refuses every key but the anchor's, so such a write must keep waiting until the keeper's next pass opens
    it, then land in the opened log."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, restored_from_l3=True, restore_wait=timedelta(seconds=5))
    keeper = _keeper(_Pool("none", datetime.now(UTC), []), source)
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    log.refuse_open = KvError("the opening refused, as the real log raises it")
    with pytest.raises(GenerationUnavailableError):
        await keeper.run_pass()
    state = await log.state()
    assert state is not None and not state.open_to_writers, "the log is present, open only to its anchor"

    async def open_it() -> str | None:
        # the write is already waiting when the keeper's next pass opens the log
        await asyncio.sleep(0.3)
        log.refuse_open = None
        return (await keeper.run_pass()).adopted

    token, adopted = await asyncio.gather(source.advance_with_change(_TABLE, [ChangedRow(ids=["waited"])]), open_it())
    assert adopted is not None
    assert token.rpartition(":")[0] == adopted, "the write landed in the opened log"
    held = await log.records_after(f"_all.{_TABLE}.e", 0, int(token.rpartition(":")[2]))
    assert [f"{adopted}:{entry.seq}" for entry in held] == [token]
