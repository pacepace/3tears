"""A restored change log holds one keys-unknown record a table changed, never its keys; and only its newest reset.

Design: ``docs/design-change-log-stays-under-its-bound.md``, "How the log stays under its bound". A restore that named
every version's key put 37.09 MiB of a 64 MiB log back at real size and the log later filled and froze a load. Now the
keeper writes, per table, its newest reset since X (if any), its runs deleted since then, and ONE record of keys unknown
whose ``noted_between`` brackets what was written since then: from the instant of X (or of that reset) to the restore's
read. No ``scopes``, no file, no row key. Whether anything was written comes from the scope epochs table
(``changed_scopes``), never from reading the versions, so the restore's L3 work is the same whatever the rows changed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from threetears.core.collections.epoch_change import RESET_REASON, ChangedRow, EpochChange
from threetears.core.collections.generation import GenerationMarks
from threetears.core.collections.log_keeper import LogKeeper
from threetears.core.collections.table_restore import RestoredTable
from threetears.core.ddl.row_epoch import epoch_wall_ms, restore_floor
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE, TABLE_RESET_SCOPE
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochChangeRetention, EpochGenerationSource
from threetears.nats import set_default_namespace

from packages.core.tests.unit.collections.restore_pool import (
    RestorePool,
    RING as _RING,
    TABLE as _TABLE,
    lost_log as _lost_log,
    restored_records as _restored_records,
)

#: the anchors' table, spelled here so a keeper that writes none fails on behaviour, not on an import
_ANCHOR = "threetears_log_anchor"


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("restoreonerecord")


class _Pool(RestorePool):
    """the shared stand-in, answering a table's reset markers in the order asked, and counting the rows it hands back
    (what each read touched)."""

    def __init__(self, lost: str, now: datetime, marks: list[dict[str, Any]]) -> None:
        super().__init__(lost, now, marks)
        #: the versioned table's reset markers' epochs
        self.resets: list[int] = []
        #: rows handed back across every read
        self.touched = 0

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        if RUN_MARKERS_TABLE in query and TABLE_RESET_SCOPE in args:
            self.sent.append((query, args))
            floor = self._floor(args)
            found = sorted((epoch for epoch in self.resets if epoch >= floor), reverse="DESC" in query)
            self.touched += len(found[:2])
            return [{"prefix": "", "epoch": epoch} for epoch in found[:2]]
        rows = await super().fetch(query, *args)
        self.touched += len(rows)
        return rows

    async def copy_from_query(self, query: str, *args: Any, output: Any, **kwargs: Any) -> str:
        async def counted(line: bytes) -> None:
            self.touched += 1
            await output(line)

        return await super().copy_from_query(query, *args, output=counted, **kwargs)


def _marked(lost: str, now: datetime) -> tuple[_Pool, int]:
    mark_at = now - timedelta(minutes=1)
    pool = _Pool(lost, now, [{"log_incarnation": lost, "seq": 0, "at": mark_at, "id": 1}])
    return pool, restore_floor(int(mark_at.timestamp() * 1000))


async def _restore(pool: _Pool, source: EpochGenerationSource) -> list[EpochChange]:
    done = await LogKeeper(pool, schema=_RING, log=source).run_pass()
    assert done.restored is not None, done
    return await _restored_records(source)


async def _stored(bus: FakeNatsClient, table: str) -> list[bytes]:
    """the stored bodies of ``table``'s records in the restored log, as NATS holds them."""
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    state = await log.state()
    assert state is not None
    found = [await log.at(seq) for seq in range(state.first_seq, state.last_seq + 1)]
    return [entry.value for entry in found if entry is not None and f".{table}." in entry.key]


def _versions(keys: int, floor: int) -> list[tuple[str, str, str, int, bool]]:
    """``keys`` distinct keys over two states, each written twice since X (a write, then a later one)."""
    return [
        (state, f"r{key % 7}", f"c{key}", floor + 1 + version * 1000 + key % 500, False)
        for key in range(keys)
        for state in (("CA",) if key % 2 else ("TX",))
        for version in (0, 1)
    ]


async def test_a_table_with_100k_changed_keys_comes_back_as_one_keys_unknown_record_under_1_kib() -> None:
    """Flips if a restore names a changed key of a versioned table, writes it more than one record, gives that record a
    ``scopes`` field, a file or no bracket, or lets it pass 1 KiB."""
    bus, source, lost = await _lost_log()
    now = datetime.now(UTC)
    pool, floor = _marked(lost, now)
    pool.scopes = [("state:CA", floor + 2000), ("state:TX", floor + 2000)]
    pool.versions = _versions(100_000, floor)

    records = [record for record in await _restore(pool, source) if record.table == _TABLE]

    assert len(records) == 1, f"one record for the table, not {len(records)}"
    [record] = records
    assert record.keys_unknown and not record.rows and not record.whole_table, record
    assert record.restored, "the restore's record says it is a restored log's: no follower pages its bracket from L3"
    assert record.scopes is None and record.delta_file is None, record
    assert record.s_min == floor, "the record names the restore's floor"
    assert record.noted_between is not None
    since, until = record.noted_between
    assert since == datetime.fromtimestamp(epoch_wall_ms(floor) / 1000, UTC), "the bracket starts at X's instant"
    assert until >= now, "the bracket ends at the restore's read, or later"
    [body] = await _stored(bus, _TABLE)
    assert len(body) < 1024, len(body)


async def test_the_restored_record_names_no_owed_file_for_an_owner_that_writes_owed_files() -> None:
    """Flips if the restore's one keys-unknown record of a table is offered to an owner that declared it writes owed
    files (owner's ruling 2026-12-08): the record is restored, names no file at all, and no owner is asked of it; that
    owner's copies take the writer's full once after the log loss (``EpochChange.restored``)."""
    asked: list[RestoredTable] = []

    async def every_owner_writes_owed(relation: RestoredTable) -> bool:
        asked.append(relation)
        return True

    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, owners_write_owed=every_owner_writes_owed)
    lost = await source.start_log()
    bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
    now = datetime.now(UTC)
    pool, floor = _marked(lost, now)
    pool.scopes = [("state:CA", floor + 2000)]
    pool.versions = _versions(10, floor)

    [record] = [record for record in await _restore(pool, source) if record.table == _TABLE]

    assert record.restored and record.keys_unknown, record
    assert record.delta_file is None and record.delta_file_owed is None and not record.delta_file_unconfirmed, record
    assert asked == [], "no owner is asked of the restored record"


async def test_a_table_with_no_change_since_x_gets_no_record() -> None:
    """Flips if a restore appends a record of a table none of whose scopes was written since X."""
    _bus, source, lost = await _lost_log()
    now = datetime.now(UTC)
    pool, floor = _marked(lost, now)
    pool.scopes = [("state:CA", floor - 10), ("race:ca-gov", floor + 30)]
    pool.versions = [("CA", "r1", "ann", floor - 20, False)]

    records = await _restore(pool, source)

    assert [record.table for record in records] == [_ANCHOR], records


async def _touched(keys: int) -> tuple[int, int]:
    _bus, source, lost = await _lost_log()
    pool, floor = _marked(lost, datetime.now(UTC))
    pool.scopes = [("state:CA", floor + 2000), ("state:TX", floor + 2000)]
    pool.versions = _versions(keys, floor)
    await _restore(pool, source)
    return len(pool.sent), pool.touched


async def test_the_restore_s_l3_reads_do_not_grow_with_the_versions_or_keys_changed() -> None:
    """Flips if a restore's statements or the rows they touch grow with the versions written since X (a restore that
    reads each scope's versions touches every one)."""
    small = await _touched(10)
    large = await _touched(5_000)

    assert small == large, f"statements and rows touched at 10 keys {small}, at 5,000 keys {large}"


async def test_only_the_newest_reset_since_x_is_restored_and_the_table_is_read_from_it() -> None:
    """Flips if a restore reads a table from an older reset than its newest (or from X past a reset), restores more
    than one reset of it, or appends a keys-unknown record when nothing was written since that newest reset."""
    _bus, source, lost = await _lost_log()
    now = datetime.now(UTC)
    pool, floor = _marked(lost, now)
    newest = floor + (30_000 << 15)
    pool.resets = [floor + 10, newest]
    # written after the older reset, before the newest: the newest reset voids it
    pool.scopes = [("state:CA", floor + 500)]
    pool.versions = [("CA", "r1", "ann", floor + 500, False)]

    records = [record for record in await _restore(pool, source) if record.table == _TABLE]

    assert len(records) == 1, records
    [reset] = records
    assert reset.whole_table and reset.reason == RESET_REASON, reset
    assert not reset.restored, "a reset is its plain form: the field is valid only on a keys-unknown bracket"

    # now a write after the newest reset: its bracket starts at that reset, not at X or the older one
    _bus, source, lost = await _lost_log()
    pool, floor = _marked(lost, now)
    newest = floor + (30_000 << 15)
    pool.resets = [floor + 10, newest]
    pool.scopes = [("state:CA", newest + 5)]
    pool.versions = [("CA", "r1", "ann", newest + 5, False)]

    records = [record for record in await _restore(pool, source) if record.table == _TABLE]

    assert [(record.whole_table, record.keys_unknown) for record in records] == [(True, False), (False, True)], records
    assert records[1].noted_between is not None
    assert records[1].noted_between[0] == datetime.fromtimestamp(epoch_wall_ms(newest) / 1000, UTC)


async def test_the_anchor_is_still_the_restored_log_s_first_record() -> None:
    """Flips if a restore appends its reset or its keys-unknown record before the restored log's anchor."""
    _bus, source, lost = await _lost_log()
    now = datetime.now(UTC)
    pool, floor = _marked(lost, now)
    pool.resets = [floor + 10]
    pool.scopes = [("state:CA", floor + 50)]
    pool.versions = [("CA", "r1", "ann", floor + 50, False)]

    records = await _restore(pool, source)

    assert [(record.table, record.whole_table, record.keys_unknown, record.restored) for record in records] == [
        (_ANCHOR, False, True, False),
        (_TABLE, True, False, False),
        (_TABLE, False, True, True),
    ], records


#: a small log, so a test fills a share of it with a few records
_SMALL_LOG = 256 * 1024


class _Busy(EpochGenerationSource):
    """a source whose restoring log takes writes from other pods as soon as it is declared: 30 % of the log before the
    keeper sizes its restore."""

    async def begin_restore(self, lost: str, *, anchor_s_min: int | None = None) -> str | None:
        declared = await super().begin_restore(lost, anchor_s_min=anchor_s_min)
        state = await self.log_state()
        while state is not None and state.bytes < 0.3 * _SMALL_LOG:
            await self.advance_with_change(_TABLE, [ChangedRow(ids=[f"k{state.bytes}", "x" * 4000])])
            state = await self.log_state()
        return declared


async def test_a_small_restore_into_a_log_already_30_percent_full_is_restored_not_refused() -> None:
    """Flips if a restore of a few records is refused because writes that landed meanwhile already fill part of the log
    (every follower of the lost log would then be behind): the budget judges the restore's own bytes."""
    bus = FakeNatsClient()
    source = _Busy(bus, change_retention=EpochChangeRetention(max_bytes=_SMALL_LOG))
    lost = await source.start_log()
    bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
    now = datetime.now(UTC)
    pool, floor = _marked(lost, now)
    pool.scopes = [("state:CA", floor + 50)]

    records = await _restore(pool, source)

    state = await source.log_state()
    assert state is not None and state.continues == lost and state.covered_from == 0, state
    assert state.bytes >= 0.3 * _SMALL_LOG, state
    assert len([record for record in records if record.table == _TABLE and record.keys_unknown]) == 1, records


#: a log so small that one table's record of the restore passes its budget: the log is genuinely too full for any part
_TOO_SMALL_LOG = 600


async def test_a_refused_restore_labels_the_log_as_over_and_vouching_for_nothing() -> None:
    """Flips if a restore refused because not even the newest mark's part fits the log leaves the log saying
    ``restoring`` (a restore still under way, for the log's whole life), or labels it as vouching for anything, so a
    follower of the lost log could be carried over to a log that holds none of the tables' changes."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, change_retention=EpochChangeRetention(max_bytes=_TOO_SMALL_LOG))
    lost = await source.start_log()
    bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
    now = datetime.now(UTC)
    pool, floor = _marked(lost, now)
    pool.scopes = [("state:CA", floor + 50)]
    keeper = LogKeeper(pool, schema=_RING, log=source)

    done = await keeper.run_pass()

    assert done.restored is None, "the restore was refused"
    state = await source.log_state()
    assert state is not None and state.incarnation != lost, state
    assert state.restoring is None, f"the refused restore still reads as under way: {state}"
    assert state.continues == lost and state.covered_from is None, state
    assert [record.table for record in await _restored_records(source)] == [_ANCHOR], "nothing of the tables appended"
    assert await source.continues(state.incarnation) == (lost, None)
    # a follower whose mark is under the lost log is never carried over to it: behind, never told it is current
    follower = GenerationMarks()
    follower.follow(_TABLE)
    follower.adopt_generation(_TABLE, f"{lost}:0")
    assert not follower.continue_under(_TABLE, lost, state.incarnation, state.covered_from)
    assert follower.recorded(_TABLE) == f"{lost}:0"
    carried = GenerationMarks()
    carried.follow(_TABLE)
    carried.adopt_generation(_TABLE, f"{lost}:0")
    assert carried.continue_under(_TABLE, lost, state.incarnation, 0), "the same mark under a vouching label carries"
    assert pool.marks[-1]["log_incarnation"] == state.incarnation, "the keeper took the new log as its own"
    after = await keeper.run_pass()
    assert after.restored is None and after.adopted is None and after.started is None, after
    again = await source.log_state()
    assert again is not None and again.restoring is None and again.continues == lost, again
