"""an epoch is its change set: a pod that misses a broadcast corrects exactly the rows it missed.

Two registries on one in-process bus and bucket stand in for a writer pod and a follower pod, with
the real generation source, the real reader and the real pass. The contract this pins:

- a lost invalidation is caught by one pass, and only the stale key is corrected: every other row
  the follower holds stays cached;
- an epoch whose change record L2 does not hold leaves the follower behind -- serving what it has,
  counted, untrusted by derived caches -- and the next pass that can read the record catches up;
- a write whose reach is the whole table invalidates the table, because that is the change; a large
  commit is several keyed records, never a whole-table one;
- a log put back from the change notes carries a follower whose mark the notes cover to its start, where
  it walks every restored record and catches up; an older follower is behind (``record_lost``); and a
  lost log waits for its restore rather than starting under a new incarnation;
- an epoch whose writer named too many rows to record is named by its change notes, a page at a time, and
  applied exactly; notes that cannot name it leave the follower behind with why, until a restore of the log;
- a follower's first sight of a generation takes it as its mark and drops nothing;
- the change log refuses a record past its cap, loudly, rather than evicting one;
- a follower's quiet pass, reading only the change log, keeps a quiet table's mark inside retention and
  walks any table it holds an unapplied epoch of.
"""

from __future__ import annotations

from collections.abc import Sequence

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel
from prometheus_client import REGISTRY
from sqlalchemy import Column, DateTime, MetaData, String, Table

from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections import (
    WRITE_GENERATION,
    BaseCollection,
    CollectionRegistry,
    announce_unheard_writes,
)
from threetears.core.collections.change_notes import NotedChange, NotedKeysCursor, NotedKeysPage
from threetears.core.collections.epoch_change import (
    EPOCH_CHANGE_MAX_AGE,
    RESET_REASON,
    ChangedRow,
    EpochChange,
    EpochWalk,
    LogRestoring,
    advance_recording,
    changed_row_runs,
    walk_by_count,
)
from threetears.core.collections.generation import L2_WRITE_GENERATION, WriteGenerationDeclaration
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.epoch import (
    EPOCH_CHANGES_BUCKET,
    EpochChangeRetention,
    EpochGenerationReader,
    EpochGenerationSource,
    TableFollower,
    generation_catchup_tick,
    quiet_marks_tick,
    quiet_pass_interval,
)
from threetears.nats import set_default_namespace
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE
from packages.core.tests.durable_support import NoL3


async def _restore(
    source: EpochGenerationSource, changes: Sequence[NotedChange], *, lost: str, covered_from: int | None
) -> str | None:
    """put a lost log back as the keeper does: declare it, then append the changes and label it."""
    restored = await source.begin_restore(lost)
    if restored is None:
        return None
    await source.finish_restore(changes, incarnation=restored, lost=lost, covered_from=covered_from)
    return restored


_TABLE = "group_members"
_KEPT = "precincts"

#: the quiet pass runs this many times per retention window, as quiet_pass_interval documents
_PASSES_PER_RETENTION = 4


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("epochchanges")


def _metadata() -> MetaData:
    metadata = MetaData()
    Table(
        _TABLE,
        metadata,
        Column("id", String(255), primary_key=True),
        Column("member_id", String(255)),
        Column("date_created", DateTime(timezone=True)),
        Column("date_updated", DateTime(timezone=True)),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    return metadata


class _Row(BaseEntity):
    primary_key_field = "id"


class _Members(BaseCollection[_Row]):
    """a switched-on three-tier collection over an L3 dict every pod of the test shares."""

    datetime_columns: ClassVar[frozenset[str]] = frozenset({"date_created", "date_updated"})
    write_generation: ClassVar[WriteGenerationDeclaration] = WRITE_GENERATION
    invalidation_columns: ClassVar[tuple[str, ...]] = ("member_id",)

    def __init__(self, registry: CollectionRegistry, rows: dict[str, dict[str, Any]]) -> None:
        self._rows = rows
        #: the L3 rows every pod of the test shares, for a test that writes L3 behind the collection's back
        self.l3_rows = rows
        super().__init__(registry, DefaultCoreConfig())

    @property
    def table_name(self) -> str:
        return _TABLE

    @property
    def entity_class(self) -> type[_Row]:
        return _Row

    async def fetch_from_store(self, entity_id: Any) -> dict[str, Any] | None:
        row = self._rows.get(str(entity_id))
        return dict(row) if row is not None else None

    async def save_to_store(
        self, data: dict[str, Any], original_timestamp: datetime | None = None, *, conn: Any = None
    ) -> int:
        self._rows[str(data["id"])] = dict(data)
        return 1

    async def delete_from_store(self, entity_id: Any) -> None:
        self._rows.pop(str(entity_id), None)

    def serialize(self, data: dict[str, Any]) -> bytes:
        return json.dumps(data, default=str).encode("utf-8")

    def deserialize(self, data: bytes) -> dict[str, Any]:
        row: dict[str, Any] = json.loads(data)
        return row


class _L2Members(_Members):
    """the same table, its generation and each epoch's record kept in L2 beside its rows."""

    write_generation = L2_WRITE_GENERATION


@dataclass
class _L2Kept:
    """an L2-kept table's records, read through its collection."""

    collection: _L2Members

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return await self.collection.l2_epoch_change(table_name, token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Lossy(FakeNatsClient):
    """a bus that loses every row message published while it is deaf."""

    def __init__(self) -> None:
        super().__init__()
        self.deaf = False

    async def publish(
        self, *args: Any, subject: Any = None, message: BaseModel | None = None, reply_to: Any = None
    ) -> None:
        if self.deaf:
            return
        await super().publish(*args, subject=subject, message=message, reply_to=reply_to)


class _Pod:
    """one registry with its own L1, listener, generation source and reader."""

    def __init__(self, bus: _Lossy, *, scope: str, retention: EpochChangeRetention | None = None) -> None:
        l1 = SQLiteBackend(db_name=f"epoch_changes_{uuid.uuid4().hex[:8]}")
        l1.initialize(_metadata())
        self.bus = bus
        self.registry = CollectionRegistry()
        self.registry.configure(l1_backend=l1, l2_client=bus, l3_pool=NoL3(), kv_key_scope=scope)
        self.source = (
            EpochGenerationSource(bus) if retention is None else EpochGenerationSource(bus, change_retention=retention)
        )
        self.registry.set_generation_source(self.source)
        self.reader = EpochGenerationReader(bus)

    async def tick(self) -> int:
        return await generation_catchup_tick(self.registry, self.reader)


@pytest.fixture
def bus() -> _Lossy:
    return _Lossy()


async def _save(collection: _Members, entity_id: str, member_id: str) -> None:
    await collection.save_entity(collection.create({"id": entity_id, "member_id": member_id}))


async def _member_id(collection: _Members, entity_id: str) -> str | None:
    row = await collection.ensure(entity_id)
    return None if row is None else str(row["member_id"])


def _log(bus: FakeNatsClient) -> FakeChangeLog:
    return bus.change_log(EPOCH_CHANGES_BUCKET)


def _seq(token: str) -> int:
    return int(token.rpartition(":")[2])


async def _two_pods(bus: _Lossy) -> tuple[_Members, _Pod, _Members]:
    """a writer and a follower of the table, the follower listening and following, two rows cached."""
    rows: dict[str, dict[str, Any]] = {}
    writer, follower = _Pod(bus, scope="writer"), _Pod(bus, scope="follower")
    writing, reading = _Members(writer.registry, rows), _Members(follower.registry, rows)
    await follower.registry.start_invalidation_listener(follower.bus)
    await _save(writing, "seed", "nobody")
    follower.registry.follow_generation(_TABLE)
    await follower.tick()
    await _save(writing, "m1", "ada")
    await _save(writing, "m2", "grace")
    assert await _member_id(reading, "m1") == "ada"
    assert await _member_id(reading, "m2") == "grace"
    return writing, follower, reading


class TestALostInvalidationCorrectsOnlyTheStaleKey:
    async def test_one_pass_corrects_the_missed_row_and_keeps_every_other_row(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)

        bus.deaf = True
        await _save(writing, "m1", "edsger")
        bus.deaf = False
        assert await _member_id(reading, "m1") == "ada", "nothing told the follower, so it serves what it cached"

        assert await follower.tick() == 1

        assert not reading.exists_in_cache_sync("m1"), "the missed row was evicted"
        assert reading.exists_in_cache_sync("m2"), "the row no epoch changed stays cached: no table drop"
        assert await _member_id(reading, "m1") == "edsger"
        assert not follower.registry.behind_on(_TABLE)
        assert await follower.tick() == 0

    async def test_the_record_names_exactly_the_rows_of_its_commit(self, bus: _Lossy) -> None:
        writing, _, _ = await _two_pods(bus)
        await _save(writing, "m1", "edsger")
        token = await EpochGenerationReader(bus).read(_TABLE)
        assert token is not None
        record = await EpochGenerationReader(bus).change(_TABLE, token)
        assert record is not None
        assert not record.whole_table
        assert record.rows == [ChangedRow(ids=["m1"], columns={"member_id": "edsger"})]

    async def test_several_missed_epochs_are_applied_in_turn(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        bus.deaf = True
        await _save(writing, "m1", "edsger")
        await _save(writing, "m2", "barbara")
        bus.deaf = False
        assert await follower.tick() == 1
        assert await _member_id(reading, "m1") == "edsger"
        assert await _member_id(reading, "m2") == "barbara"


class TestAMissingRecordLeavesThePodBehindAndServing:
    async def test_behind_while_aged_out_then_caught_up_once_the_log_is_restored(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        reader = EpochGenerationReader(bus)
        bus.deaf = True
        await _save(writing, "m1", "edsger")
        first = await reader.read(_TABLE)
        await _save(writing, "m2", "barbara")
        second = await reader.read(_TABLE)
        bus.deaf = False
        assert first is not None and second is not None
        records = [await reader.change(_TABLE, first), await reader.change(_TABLE, second)]
        assert all(record is not None for record in records)
        # retention takes the oldest records first; a follower whose mark is older cannot vouch for them
        _log(bus).age_out(_seq(first))

        assert await follower.tick() == 0
        assert follower.registry.behind_on(_TABLE)
        assert reading.exists_in_cache_sync("m1"), "behind is never a drop: the pod serves what it holds"
        assert await _member_id(reading, "m1") == "ada"
        assert await _member_id(reading, "m2") == "barbara", "the epoch the log still holds was applied"
        follower.registry.watched_by(_TABLE, lambda: True)
        assert follower.registry.tables_trusted([_TABLE]), "behind is said, never a cache withdrawn"

        # the broker loses the log, and the change-note keeper puts it back from the notes, which reach back
        # to the follower's mark
        mark = follower.registry.generation_marks.recorded(_TABLE)
        assert mark is not None
        _log(bus).vanish()
        notes = [_noted(_TABLE, "m1", "m2")]
        assert await _restore(EpochGenerationSource(bus), notes, lost=mark.rpartition(":")[0], covered_from=_seq(mark))
        assert await follower.tick() == 1
        assert not follower.registry.behind_on(_TABLE)
        assert await _member_id(reading, "m1") == "edsger"

    async def test_a_replaced_generation_is_behind_not_a_drop(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        _log(bus).vanish()
        await _save(writing, "m1", "edsger")
        await follower.tick()
        assert follower.registry.behind_on(_TABLE)
        assert reading.exists_in_cache_sync("m2")


class TestAnEpochWhoseKeysAreUnknown:
    async def test_it_leaves_the_pod_behind_said_apart_from_a_lost_record(
        self, bus: _Lossy, caplog: pytest.LogCaptureFixture
    ) -> None:
        writing, follower, reading = await _two_pods(bus)
        bus.deaf = True
        await _save(writing, "m1", "edsger")
        bus.deaf = False
        # and what a broker records for a commit that named no rows
        await EpochGenerationSource(bus).advance(_TABLE)
        with caplog.at_level(logging.ERROR):
            await follower.tick()
        assert follower.registry.behind_on(_TABLE)
        assert reading.exists_in_cache_sync("m2"), "behind is never a drop"
        (said,) = [r.__dict__["extra_data"] for r in caplog.records if r.getMessage().startswith("behind on a table")]
        assert said["reason"] == "keys_unknown"

    async def test_a_writer_records_it_and_may_not_name_rows_with_it(self, bus: _Lossy) -> None:
        source = EpochGenerationSource(bus)
        token = await source.advance_with_change(_TABLE, None, keys_unknown=True)
        record = await EpochGenerationReader(bus).change(_TABLE, token)
        assert record is not None
        assert (record.keys_unknown, record.whole_table, record.rows) == (True, False, [])
        with pytest.raises(ValueError, match="rows=None"):
            await source.advance_with_change(_TABLE, [ChangedRow(ids=["m1"])], keys_unknown=True)
        assert await EpochGenerationReader(bus).read(_TABLE) == token, "a refused call advanced nothing"
        with pytest.raises(ValueError, match="rows=None"):
            await advance_recording(source, _TABLE, [ChangedRow(ids=["m1"])], keys_unknown=True)

    def test_a_record_is_exactly_one_of_its_three_forms(self) -> None:
        with pytest.raises(ValueError, match="exactly one"):
            EpochChange(table=_TABLE, token="inc:1", whole_table=True, keys_unknown=True)
        with pytest.raises(ValueError, match="exactly one"):
            EpochChange(table=_TABLE, token="inc:1")


class TestAWholeTableChangeIsTheChange:
    async def test_an_announced_migration_invalidates_the_table(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        await announce_unheard_writes(follower.source, [_TABLE])
        assert await follower.tick() == 1
        assert not reading.exists_in_cache_sync("m1")
        assert not reading.exists_in_cache_sync("m2")
        assert not follower.registry.behind_on(_TABLE)

    async def test_an_announced_migration_is_recorded_as_a_reset(self, bus: _Lossy) -> None:
        """Flips if a migration's announcement records the whole-table form naming no reach (a writer older than
        0.95.0's), whose read path (legacy_whole_record) is deleted after the roll: it is a reset, which every follower
        of 0.95.0 on reads as the table's cold start (Pace, 2026-12-02)."""
        _, follower, reading = await _two_pods(bus)
        labels = {"table": _TABLE, "why": "reset"}
        drops = REGISTRY.get_sample_value("collection_whole_table_drops_total", labels) or 0.0
        tokens = await announce_unheard_writes(follower.source, [_TABLE])
        record = await EpochGenerationReader(bus).change(_TABLE, tokens[_TABLE])
        assert record is not None
        assert (record.whole_table, record.reason) == (True, RESET_REASON)
        assert not record.prefixes and not record.partition, "a reset names the whole table"
        assert await follower.tick() == 1
        assert not reading.exists_in_cache_sync("m1")
        assert REGISTRY.get_sample_value("collection_whole_table_drops_total", labels) == drops + 1, (
            "the follower dropped the table as a reset"
        )


class TestFirstSight:
    async def test_the_head_is_the_mark_and_nothing_is_re_read(self, bus: _Lossy) -> None:
        rows: dict[str, dict[str, Any]] = {}
        writer, follower = _Pod(bus, scope="writer"), _Pod(bus, scope="follower")
        writing, reading = _Members(writer.registry, rows), _Members(follower.registry, rows)
        await _save(writing, "m1", "ada")
        assert await _member_id(reading, "m1") == "ada"
        head = await EpochGenerationReader(bus).read(_TABLE)
        follower.registry.follow_generation(_TABLE)
        await follower.tick()
        assert follower.registry.generation_marks.recorded(_TABLE) == head
        assert not follower.registry.behind_on(_TABLE)
        assert reading.exists_in_cache_sync("m1"), "a first sight drops and re-reads nothing"

    async def test_a_table_first_seen_with_no_generation_follows_its_first_incarnation(self, bus: _Lossy) -> None:
        rows: dict[str, dict[str, Any]] = {}
        writer, follower = _Pod(bus, scope="writer"), _Pod(bus, scope="follower")
        writing, reading = _Members(writer.registry, rows), _Members(follower.registry, rows)
        await bus.kv_bucket(name="epochs")  # the hub declared the bucket; nothing has written the table
        follower.registry.follow_generation(_TABLE)
        await follower.tick()
        await follower.registry.start_invalidation_listener(follower.bus)
        await _save(writing, "m1", "ada")
        assert await _member_id(reading, "m1") == "ada"
        await follower.tick()
        assert not follower.registry.behind_on(_TABLE), "the first incarnation is the mark's own, not a replaced store"
        bus.deaf = True
        await _save(writing, "m1", "grace")
        bus.deaf = False
        assert await follower.tick() == 1
        assert await _member_id(reading, "m1") == "grace"


class TestAHoleHoldsOnlyTheMark:
    async def test_the_epochs_after_a_missing_record_are_still_applied(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        bus.deaf = True
        await _save(writing, "m1", "edsger")
        first = await EpochGenerationReader(bus).read(_TABLE)
        await _save(writing, "m2", "barbara")
        bus.deaf = False
        assert first is not None
        _log(bus).age_out(_seq(first))
        await follower.tick()
        assert follower.registry.behind_on(_TABLE)
        assert await _member_id(reading, "m2") == "barbara", "the epoch after the hole was applied"
        assert await _member_id(reading, "m1") == "ada", "the hole's own row waits for its record"


class TestARecordStaysWithinItsBound:
    async def test_a_commit_too_large_for_one_record_is_recorded_as_keyed_records_only(self, bus: _Lossy) -> None:
        source = EpochGenerationSource(bus)
        rows = [ChangedRow(ids=[f"row-{each:06d}"], columns={"member_id": "x" * 64}) for each in range(5000)]
        before = await source.current(_TABLE)
        token = await source.advance_with_change(_TABLE, rows)
        walk = await EpochGenerationReader(bus).changes_after(_TABLE, before, token)
        assert walk.complete
        assert len(walk.changes) > 1, "one record could not hold them all"
        assert not any(change.whole_table or change.keys_unknown for change in walk.changes)
        assert [row for change in walk.changes for row in change.rows] == rows, "every row, in order, by key"
        assert walk.changes[-1].token == token, "the write's epoch is its last record"

    async def test_a_pod_that_missed_it_applies_the_keys_and_drops_nothing(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        rows = [ChangedRow(ids=[f"row-{each:06d}"], columns={"member_id": "x" * 64}) for each in range(5000)]
        rows.append(ChangedRow(ids=["m1"], columns={"member_id": "edsger"}))
        writing.l3_rows["m1"]["member_id"] = "edsger"  # the shared L3 the commit changed
        await advance_recording(EpochGenerationSource(bus), _TABLE, rows)
        assert await _member_id(reading, "m1") == "ada", "nothing told the follower"

        await follower.tick()

        assert not follower.registry.behind_on(_TABLE)
        assert not reading.exists_in_cache_sync("m1"), "the row the commit named was evicted"
        assert reading.exists_in_cache_sync("m2"), "the row it did not name stays: no table drop"
        assert await _member_id(reading, "m1") == "edsger"

    async def test_a_table_kept_in_l2_records_a_large_commit_as_keyed_records_too(self, bus: _Lossy) -> None:
        rows: dict[str, dict[str, Any]] = {}
        writer, follower = _Pod(bus, scope="shared"), _Pod(bus, scope="shared")
        writing, reading = _L2Members(writer.registry, rows), _L2Members(follower.registry, rows)
        await _save(writing, "m1", "ada")
        await _save(writing, "m2", "grace")
        follower.registry.follow_generation(_TABLE)
        await follower.registry.catch_up_l2_generations()
        assert await _member_id(reading, "m1") == "ada"
        assert await _member_id(reading, "m2") == "grace"
        before = await writing.l2_write_generation()
        assert before is not None

        bus.deaf = True
        ids = [f"row-{each:06d}" for each in range(5000)] + ["m1"]
        async with writing.bypassing_write(*ids):
            rows["m1"]["member_id"] = "edsger"
        bus.deaf = False

        head = await writing.l2_write_generation()
        assert head is not None
        walk = await walk_by_count(_L2Kept(writing), _TABLE, before, head)
        assert walk.complete and len(walk.changes) > 1
        assert not any(change.whole_table for change in walk.changes), "keyed records only"
        await follower.registry.catch_up_l2_generations()
        assert not follower.registry.behind_on(_TABLE)
        assert reading.exists_in_cache_sync("m2"), "the row it did not name stays: no table drop"
        assert await _member_id(reading, "m1") == "edsger"

    def test_one_row_past_the_bound_is_refused_loudly(self) -> None:
        with pytest.raises(GenerationUnavailableError, match="record bound"):
            changed_row_runs(_TABLE, [ChangedRow(ids=["x" * (300 * 1024)])])


class TestAGapPastRetention:
    async def test_a_quiet_tables_follower_that_judges_keeps_its_mark_inside_retention(self, bus: _Lossy) -> None:
        _, follower, _ = await _two_pods(bus)
        source = EpochGenerationSource(bus)
        await follower.tick()
        for each in range(3):
            await source.advance_with_change(_KEPT, [ChangedRow(ids=[f"k{each}"])])
            await follower.tick()
        state = await _log(bus).state()
        assert state is not None
        _log(bus).age_out(state.last_seq - 1)  # every record of the quiet table is gone

        await follower.tick()
        assert not follower.registry.behind_on(_TABLE), "its mark moved with the log while nothing was written"

    async def test_a_follower_away_past_retention_is_behind_never_current(
        self, bus: _Lossy, caplog: pytest.LogCaptureFixture
    ) -> None:
        _, follower, reading = await _two_pods(bus)
        source = EpochGenerationSource(bus)
        for each in range(3):  # the follower is away: it judges nothing meanwhile
            await source.advance_with_change(_KEPT, [ChangedRow(ids=[f"k{each}"])])
        state = await _log(bus).state()
        assert state is not None
        _log(bus).age_out(state.last_seq - 1)  # the table's whole history aged out
        assert await EpochGenerationReader(bus).read(_TABLE) == f"{state.incarnation}:0"

        with caplog.at_level(logging.ERROR):
            await follower.tick()
        assert follower.registry.behind_on(_TABLE), "a gap past retention is behind, never current"
        said = [r.__dict__["extra_data"] for r in caplog.records if r.getMessage().startswith("behind on a table")]
        assert [each["reason"] for each in said] == ["aged_out"]
        assert reading.exists_in_cache_sync("m1"), "behind serves what it holds and drops nothing"


async def _aged_out_once_written(bus: FakeNatsClient) -> EpochGenerationSource:
    """``_TABLE`` written once, other tables after it, then retention takes every record but the newest: ``_TABLE``'s
    one epoch is gone from the log, which still holds the others' newest."""
    source = EpochGenerationSource(bus)
    await source.advance_with_change(_TABLE, [ChangedRow(ids=["m1"])])
    for each in range(3):
        await source.advance_with_change(_KEPT, [ChangedRow(ids=[f"k{each}"])])
    state = await _log(bus).state()
    assert state is not None
    _log(bus).age_out(state.last_seq - 1)
    return source


def _following(*tables: str) -> CollectionRegistry:
    registry = CollectionRegistry()
    for table in tables:
        registry.follow_generation(table)
    return registry


class TestAVouchedGeneration:
    """what a full, or a copy's cold-start mark, is stamped at (2026-11-28): a table whose every epoch aged out of
    the log read ``:0``, a mark before the log's oldest record, so every copy loading a full stamped there was
    judged aged_out and waited for ever."""

    async def test_a_table_whose_epochs_aged_out_vouches_the_logs_newest_sequence_and_compares_at_zero(
        self, bus: _Lossy
    ) -> None:
        """Flips if the vouched read answers the compare-only ``:0`` for an aged-out table, or if ``read`` stops
        answering ``:0`` (another table's writes would then move this table's token)."""
        source = await _aged_out_once_written(bus)
        state = await _log(bus).state()
        assert state is not None
        reader = EpochGenerationReader(bus)
        assert await reader.read(_TABLE) == f"{state.incarnation}:0", "compare-only, unchanged"
        assert await reader.read_vouched(_TABLE) == f"{state.incarnation}:{state.last_seq}"
        assert await source.current_vouched(_TABLE) == f"{state.incarnation}:{state.last_seq}"
        assert await reader.read_vouched(_KEPT) == await reader.read(_KEPT), "a table the log holds: its newest"

    async def test_a_mark_at_the_vouched_position_is_current_then_applies_the_next_write(self, bus: _Lossy) -> None:
        """Flips if a copy whose mark is the vouched position falls behind (aged_out) with nothing written, or skips
        the table's next write."""
        source = await _aged_out_once_written(bus)
        reader = EpochGenerationReader(bus)
        registry = _following(_TABLE)
        vouched = await reader.read_vouched(_TABLE)
        registry.generation_marks.adopt_generation(_TABLE, vouched)
        await registry.catch_up_generation(_TABLE, await reader.read(_TABLE), changes=reader)
        assert not registry.behind_on(_TABLE), "the log vouches for the mark: never aged_out"
        written = await source.advance_with_change(_TABLE, [ChangedRow(ids=["m2"])])
        await registry.catch_up_generation(_TABLE, await reader.read(_TABLE), changes=reader)
        assert not registry.behind_on(_TABLE)
        assert registry.generation_marks.recorded(_TABLE) == written, "the next write walked and applied"

    async def test_the_empty_log_and_a_new_incarnation_vouch_their_own_newest(self, bus: _Lossy) -> None:
        """Flips if a log that holds nothing vouches other than ``:0`` of its incarnation, or a log declared again
        answers a position of the lost one."""
        source = EpochGenerationSource(bus)
        first = await source.current_vouched(_TABLE)
        state = await _log(bus).state()
        assert state is not None and state.last_seq == 0
        assert first == f"{state.incarnation}:0"
        registry = _following(_TABLE)
        registry.generation_marks.adopt_generation(_TABLE, first)
        await registry.catch_up_generation(_TABLE, await source.read(_TABLE), changes=source)
        assert not registry.behind_on(_TABLE), "an empty log ages nothing out"
        await source.advance_with_change(_KEPT, [ChangedRow(ids=["k0"])])
        _log(bus).vanish()
        again = EpochGenerationSource(bus)
        token = await again.current_vouched(_TABLE)
        now = await _log(bus).state()
        assert now is not None and now.incarnation != state.incarnation
        assert token == f"{now.incarnation}:{now.last_seq}"

    async def test_a_write_between_the_logs_two_reads_is_the_answer(
        self, bus: _Lossy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if the vouched read reads the table's newest before the log's state: a write of the table landing
        between them would sit at or below the answer while the rows read after may predate it."""
        source = await _aged_out_once_written(bus)
        reader = EpochGenerationReader(bus)
        changes = _log(bus)
        last = changes.last
        landed: list[str] = []

        async def write_first(key: str) -> Any:
            # the table's newest is read by key after the state: the write lands between the two
            if not landed:
                # held before the write, whose own read of the key's last record (plan 2 T7b) passes straight through
                landed.append("")
                landed[0] = await source.advance_with_change(_TABLE, [ChangedRow(ids=["m3"])])
            return await last(key)

        monkeypatch.setattr(changes, "last", write_first)
        assert await reader.read_vouched(_TABLE) == landed[0], "the write landed after the state: it is the answer"

    async def test_a_write_after_the_vouched_read_before_the_rows_is_walked_never_lost(self, bus: _Lossy) -> None:
        """Flips if a write landing after the stamp is read and before the rows are read is neither in the rows nor
        walked by the copy marked at the stamp: it lies past the stamp, so the walk from it applies it."""
        source = await _aged_out_once_written(bus)
        reader = EpochGenerationReader(bus)
        stamp = await reader.read_vouched(_TABLE)
        assert stamp is not None
        written = await source.advance_with_change(_TABLE, [ChangedRow(ids=["m4"])])
        walk = await reader.changes_after(_TABLE, stamp, written)
        assert walk.complete and [change.token for change in walk.changes] == [written]
        registry = _following(_TABLE)
        registry.generation_marks.adopt_generation(_TABLE, stamp)
        await registry.catch_up_generation(_TABLE, await reader.read(_TABLE), changes=reader)
        assert not registry.behind_on(_TABLE)
        assert registry.generation_marks.recorded(_TABLE) == written


def _noted(table: str, *ids: str, columns: dict[str, str | None] | None = None) -> NotedChange:
    """what the change notes of ``table`` say changed: these rows."""
    return NotedChange(table=table, rows=tuple(ChangedRow(ids=[each], columns=columns) for each in ids))


class TestARestoreFromNotesCarriesACoveredFollowerOver:
    async def test_a_follower_at_or_past_the_floor_walks_the_restored_log_and_catches_up(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        reader = EpochGenerationReader(bus)
        floor = follower.registry.generation_marks.recorded(_TABLE)
        assert floor is not None
        lost = floor.rpartition(":")[0]
        bus.deaf = True
        await _save(writing, "m1", "edsger")  # missed by the follower; its note is in L3 with the row
        bus.deaf = False

        _log(bus).vanish()
        restored = await _restore(
            EpochGenerationSource(bus),
            [_noted(_TABLE, "m1", columns={"member_id": "edsger"})],
            lost=lost,
            covered_from=_seq(floor),
        )
        assert restored is not None and restored != lost
        assert await reader.continues(restored) == (lost, _seq(floor))

        await follower.tick()
        assert not follower.registry.behind_on(_TABLE), "covered: nothing is lost, so nothing is said lost"
        assert (follower.registry.generation_marks.recorded(_TABLE) or "").startswith(f"{restored}:")
        assert await _member_id(reading, "m1") == "edsger", "the missed epoch was applied from the restored log"
        assert reading.exists_in_cache_sync("m2"), "a row no note names stays cached: no table drop"

    async def test_a_non_l2_first_tables_records_come_back_beside_others(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        floor = follower.registry.generation_marks.recorded(_TABLE)
        assert floor is not None
        source = EpochGenerationSource(bus)
        await source.advance_with_change(_KEPT, [ChangedRow(ids=["k0"])])
        bus.deaf = True
        await _save(writing, "m1", "edsger")
        bus.deaf = False
        await source.advance_with_change(_KEPT, [ChangedRow(ids=["k1"])])

        _log(bus).vanish()
        notes = [_noted(_KEPT, "k0", "k1"), _noted(_TABLE, "m1", columns={"member_id": "edsger"})]
        assert await _restore(source, notes, lost=floor.rpartition(":")[0], covered_from=_seq(floor))
        await follower.tick()
        assert not follower.registry.behind_on(_TABLE)
        assert await _member_id(reading, "m1") == "edsger"

    async def test_a_follower_older_than_the_floor_is_behind_as_lost_and_drops_nothing(
        self, bus: _Lossy, caplog: pytest.LogCaptureFixture
    ) -> None:
        writing, follower, reading = await _two_pods(bus)
        floor = follower.registry.generation_marks.recorded(_TABLE)
        assert floor is not None
        await EpochGenerationSource(bus).advance_with_change(_KEPT, [ChangedRow(ids=["k0"])])
        bus.deaf = True
        await _save(writing, "m1", "edsger")
        bus.deaf = False
        head = await EpochGenerationReader(bus).read(_TABLE)
        assert head is not None

        _log(bus).vanish()
        # the notes reach back only to an epoch after the follower's mark
        assert await _restore(
            EpochGenerationSource(bus), [_noted(_TABLE, "m1")], lost=floor.rpartition(":")[0], covered_from=_seq(head)
        )
        with caplog.at_level(logging.ERROR):
            await follower.tick()
            await follower.tick()
        assert follower.registry.behind_on(_TABLE), "older than the notes reach: said, never read as current"
        said = [r.__dict__["extra_data"] for r in caplog.records if r.getMessage().startswith("behind on a table")]
        assert [each["reason"] for each in said] == ["record_lost"], "said once, as lost"
        assert await _member_id(reading, "m1") == "ada", "behind serves what it holds"
        assert reading.exists_in_cache_sync("m2"), "and drops nothing"

    async def test_a_restore_whose_notes_cover_nothing_leaves_every_follower_behind(self, bus: _Lossy) -> None:
        _, follower, reading = await _two_pods(bus)
        floor = follower.registry.generation_marks.recorded(_TABLE)
        assert floor is not None
        _log(bus).vanish()
        assert await _restore(EpochGenerationSource(bus), [], lost=floor.rpartition(":")[0], covered_from=None)
        await follower.tick()
        assert follower.registry.behind_on(_TABLE)
        assert reading.exists_in_cache_sync("m2")


class TestALostLogWaitsForItsRestore:
    async def test_a_write_after_the_loss_never_starts_a_log_ahead_of_the_restore(self, bus: _Lossy) -> None:
        source = EpochGenerationSource(bus, restored_from_l3=True, restore_wait=timedelta(0))
        incarnation = await source.start_log()
        written = await source.advance_with_change(_TABLE, [ChangedRow(ids=["m1"])])

        _log(bus).vanish()
        with pytest.raises(GenerationUnavailableError, match="restore"):
            await source.advance_with_change(_TABLE, [ChangedRow(ids=["m2"])])
        with pytest.raises(GenerationUnavailableError, match="restore"):
            await source.current(_TABLE)
        assert await _log(bus).state() is None, "no log was started under a new incarnation"

        assert await _restore(source, [_noted(_TABLE, "m1")], lost=incarnation, covered_from=0)
        after = await source.advance_with_change(_TABLE, [ChangedRow(ids=["m3"])])
        assert await source.continues(after.rpartition(":")[0]) == (incarnation, 0), (
            "the restored log continues the lost one"
        )
        assert after.rpartition(":")[0] != written.rpartition(":")[0]

    async def test_a_write_waits_for_the_restore_and_lands_in_the_restored_log(self, bus: _Lossy) -> None:
        source = EpochGenerationSource(bus, restored_from_l3=True, restore_wait=timedelta(seconds=5))
        incarnation = await source.start_log()
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["m1"])])
        _log(bus).vanish()

        async def restore() -> str | None:
            await asyncio.sleep(0.2)
            return await _restore(EpochGenerationSource(bus), [_noted(_TABLE, "m1")], lost=incarnation, covered_from=0)

        written, restored = await asyncio.gather(
            source.advance_with_change(_TABLE, [ChangedRow(ids=["m2"])]), restore()
        )
        assert restored is not None, "the restore ran first: the waiting write started no log"
        assert written.rpartition(":")[0] == restored
        assert await source.continues(restored) == (incarnation, 0)

    async def test_a_log_still_being_restored_answers_restoring_never_none(self, bus: _Lossy) -> None:
        """Flips if a log declared for a restore and not yet labelled answers ``continues`` as a log that continues
        nothing (``None``): a reader of the lost log could not tell a wait from a log that will never bridge it (study of
        unknown keys 2026-12-02, cause 5). Typed, never a sentinel string; the label then answers the lineage, and a
        log never restored, or not the one asked about, still answers ``None``."""
        source = EpochGenerationSource(bus)
        incarnation = await source.start_log()
        reader = EpochGenerationReader(bus)
        assert await reader.continues(incarnation) is None, "a log never restored continues nothing"
        _log(bus).vanish()
        restoring = await source.begin_restore(incarnation)
        assert restoring is not None
        assert await reader.continues(restoring) == LogRestoring(lost=incarnation)
        assert await source.continues(restoring) == LogRestoring(lost=incarnation)
        assert await reader.continues(incarnation) is None, "the lost log is not the log any more"
        await source.finish_restore((), incarnation=restoring, lost=incarnation, covered_from=3)
        assert await reader.continues(restoring) == (incarnation, 3), "labelled: the lineage"


class TestTheQuietPass:
    async def test_a_quiet_table_stays_current_across_more_than_one_retention_window(self, bus: _Lossy) -> None:
        _, follower, reading = await _two_pods(bus)
        source = EpochGenerationSource(bus)
        held_from = (await _log(bus).state()).first_seq  # type: ignore[union-attr]
        # three retention windows, each a pass interval at a time: other tables are written, the follower's
        # quiet pass runs, and retention takes what the window has passed -- the quiet table's history first
        for each in range(3 * _PASSES_PER_RETENTION):
            await source.advance_with_change(_KEPT, [ChangedRow(ids=[f"k{each}"])])
            done = await quiet_marks_tick(follower.registry, follower.reader)
            assert done.moved == (_TABLE,) and done.walked == ()
            state = await _log(bus).state()
            assert state is not None
            _log(bus).age_out(state.last_seq - 1)
        state = await _log(bus).state()
        assert state is not None and state.first_seq > held_from, "the quiet table's every record aged out"

        await follower.tick()
        assert not follower.registry.behind_on(_TABLE), "never judged aged_out for a stretch nothing happened in"
        assert reading.exists_in_cache_sync("m1"), "and nothing was dropped"

    async def test_a_table_with_a_pending_record_is_never_skipped(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        bus.deaf = True
        await _save(writing, "m1", "edsger")
        bus.deaf = False
        await EpochGenerationSource(bus).advance_with_change(_KEPT, [ChangedRow(ids=["k0"])])
        missed = await EpochGenerationReader(bus).read(_TABLE)

        done = await quiet_marks_tick(follower.registry, follower.reader)
        assert done.walked == (_TABLE,) and done.moved == ()
        assert not follower.registry.behind_on(_TABLE)
        assert not reading.exists_in_cache_sync("m1"), "the unapplied epoch was walked and applied"
        assert await _member_id(reading, "m1") == "edsger"
        state = await _log(bus).state()
        assert state is not None
        assert follower.registry.generation_marks.recorded(_TABLE) == missed, "the mark is the applied epoch"

    async def test_the_pass_reads_only_the_change_log_never_l3(
        self, bus: _Lossy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writing, follower, reading = await _two_pods(bus)
        bus.deaf = True
        await _save(writing, "m2", "barbara")
        bus.deaf = False
        await EpochGenerationSource(bus).advance_with_change(_KEPT, [ChangedRow(ids=["k0"])])

        async def no_l3(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the quiet pass read L3")

        monkeypatch.setattr(reading, "fetch_from_store", no_l3)
        monkeypatch.setattr(reading, "save_to_store", no_l3)
        monkeypatch.setattr(reading, "delete_from_store", no_l3)
        done = await quiet_marks_tick(follower.registry, follower.reader)
        assert done.walked == (_TABLE,)

    async def test_the_interval_is_a_fraction_of_the_logs_own_retention(self, bus: _Lossy) -> None:
        await EpochGenerationSource(bus, change_retention=EpochChangeRetention(max_age=timedelta(hours=1))).start_log()
        state, _ = await EpochGenerationReader(bus).newest_epochs(())
        assert quiet_pass_interval(state) == timedelta(hours=1) / _PASSES_PER_RETENTION
        assert quiet_pass_interval(None) == EPOCH_CHANGE_MAX_AGE / _PASSES_PER_RETENTION

    async def test_a_table_follower_runs_the_pass_for_its_tables(self, bus: _Lossy) -> None:
        retention = EpochChangeRetention(max_age=timedelta(milliseconds=400))
        await EpochGenerationSource(bus, change_retention=retention).start_log()
        _, follower, _ = await _two_pods(bus)
        watcher = TableFollower(follower.registry, follower.reader, [_TABLE])
        watcher.start()
        try:
            head = await EpochGenerationSource(bus).advance_with_change(_KEPT, [ChangedRow(ids=["k0"])])
            for _ in range(100):
                if follower.registry.generation_marks.recorded(_TABLE) == head:
                    break
                await asyncio.sleep(0.02)
            assert follower.registry.generation_marks.recorded(_TABLE) == head, (
                "the pass moved the quiet table's mark to the log's head"
            )
        finally:
            await watcher.stop()

    @pytest.mark.parametrize("history", ["never_written", "aged_out"])
    async def test_a_table_the_log_holds_no_epoch_of_is_sighted_at_start_not_an_interval_later(
        self, bus: _Lossy, history: str
    ) -> None:
        """owner's ruling 2026-12-16 (cobalt dev: a fresh hub answered the access-shape prewarm 503 for about six
        hours after every start): a table with no epoch in the log is pushed nothing by its watch, so only the quiet
        pass sights it; the follower runs its first pass at start, not a whole interval (six hours here) later."""
        if history == "never_written":
            await EpochGenerationSource(bus).advance_with_change(_KEPT, [ChangedRow(ids=["k0"])])
        else:
            await _aged_out_once_written(bus)
        state = await _log(bus).state()
        assert state is not None
        assert await EpochGenerationReader(bus).read(_TABLE) == f"{state.incarnation}:0", "the log holds no epoch of it"
        pod = _Pod(bus, scope="fresh")
        await pod.registry.start_invalidation_listener(pod.bus)
        follower = TableFollower(pod.registry, pod.reader, [_TABLE])
        assert quiet_pass_interval(state) == timedelta(hours=6)
        follower.start()
        try:
            marks = pod.registry.generation_marks
            for _ in range(100):
                if marks.recorded(_TABLE) is not None:
                    break
                await asyncio.sleep(0.01)
            assert marks.recorded(_TABLE) == f"{state.incarnation}:{state.last_seq}", (
                "sighted at start with no write, and vouched to the log's head"
            )
            assert not pod.registry.behind_on(_TABLE)
        finally:
            await follower.stop()

    async def test_a_first_pass_that_fails_is_logged_loudly_and_not_retried_before_the_interval(
        self, bus: _Lossy, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """owner's ruling 2026-12-16: the pass at start that fails is an error in the log, and the next pass waits its
        whole interval: no tight retry against a log that cannot be read."""
        await EpochGenerationSource(bus).advance_with_change(_KEPT, [ChangedRow(ids=["k0"])])
        pod = _Pod(bus, scope="fresh")
        await pod.registry.start_invalidation_listener(pod.bus)
        reads: list[Sequence[str]] = []

        async def unreadable(tables: Sequence[str]) -> Any:
            reads.append(tables)
            raise GenerationUnavailableError("the epoch change log could not be read: down")

        monkeypatch.setattr(pod.reader, "newest_epochs", unreadable)
        follower = TableFollower(pod.registry, pod.reader, [_TABLE])
        with caplog.at_level(logging.ERROR):
            follower.start()
            try:
                for _ in range(100):
                    if reads:
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.2)
            finally:
                await follower.stop()
        assert len(reads) == 1, "one pass at start, the next only an interval later"
        assert any("a quiet pass failed" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)
        assert pod.registry.generation_marks.recorded(_TABLE) is None

    async def test_two_followers_passing_at_different_heads_hold_the_same_mark_at_their_data(self, bus: _Lossy) -> None:
        """owner's ruling 2026-12-15 (cobalt dev: two replicas at the same data held 951388 and 951416): the quiet pass
        moves each follower's walk to the head it read, and the mark at the data stays the table's newest record."""
        writing, first, _ = await _two_pods(bus)
        second = _Pod(bus, scope="second")
        _Members(second.registry, writing.l3_rows)
        await second.registry.start_invalidation_listener(second.bus)
        second.registry.follow_generation(_TABLE)
        await second.tick()
        reader, source = EpochGenerationReader(bus), EpochGenerationSource(bus)
        newest = await reader.read(_TABLE)

        await source.advance_with_change(_KEPT, [ChangedRow(ids=["k0"])])
        await quiet_marks_tick(first.registry, first.reader)
        for each in range(1, 4):
            await source.advance_with_change(_KEPT, [ChangedRow(ids=[f"k{each}"])])
        await quiet_marks_tick(second.registry, second.reader)
        ones, twos = first.registry.generation_marks, second.registry.generation_marks
        assert ones.recorded(_TABLE) != twos.recorded(_TABLE), "each walk stands at the head its pass read"
        assert ones.held(_TABLE) == twos.held(_TABLE) == newest

        await _save(writing, "m3", "hopper")
        written = await reader.read(_TABLE)
        assert written != newest
        await first.tick()
        await second.tick()
        assert ones.held(_TABLE) == twos.held(_TABLE) == written, "a record of the table moves each follower's mark"
        await source.advance_with_change(_KEPT, [ChangedRow(ids=["k9"])])
        await quiet_marks_tick(second.registry, second.reader)
        assert ones.recorded(_TABLE) != twos.recorded(_TABLE)
        assert ones.held(_TABLE) == twos.held(_TABLE) == written


class TestBehindIsSaidOnce:
    async def test_a_table_that_stays_behind_is_logged_once(
        self, bus: _Lossy, caplog: pytest.LogCaptureFixture
    ) -> None:
        writing, follower, _ = await _two_pods(bus)
        bus.deaf = True
        await _save(writing, "m1", "edsger")
        token = await EpochGenerationReader(bus).read(_TABLE)
        await _save(writing, "m2", "barbara")
        bus.deaf = False
        assert token is not None
        _log(bus).age_out(_seq(token))
        with caplog.at_level(logging.ERROR):
            for _ in range(3):
                await follower.tick()
        said = [r for r in caplog.records if r.getMessage().startswith("behind on a table")]
        assert len(said) == 1
        assert follower.registry.behind_on(_TABLE)


class _Untenanted(_Members):
    """the same switched-on table under its own name, its class declaring no tenancy."""

    @property
    def table_name(self) -> str:
        return "untenanted_members"


class TestAnUndeclaredTenancyIsSaid:
    async def test_its_records_go_on_all_with_one_warning_and_every_record_counted(
        self, bus: _Lossy, caplog: pytest.LogCaptureFixture
    ) -> None:
        pod = _Pod(bus, scope="writer")
        collection = _Untenanted(pod.registry, {})
        metric = "threetears_collection_tenancy_undeclared_records_total"
        before = REGISTRY.get_sample_value(metric, {"table": "untenanted_members"}) or 0.0
        with caplog.at_level(logging.WARNING):
            for n in range(3):
                await _save(collection, f"m{n}", "ada")
        said = [r for r in caplog.records if r.getMessage().startswith("collection class declares no tenancy")]
        assert len(said) == 1, "one WARNING per table, not one per write"
        assert REGISTRY.get_sample_value(metric, {"table": "untenanted_members"}) == before + 3
        keys = {entry.key for entry in await _log(bus).records_after("*.untenanted_members.e", 0, 100)}
        assert keys == {"_all.untenanted_members.e"}, "nothing is lost: an undeclared table keeps _all"


class TestTheLogRefusesPastItsCap:
    async def test_a_full_log_refuses_the_record_loudly(self, bus: _Lossy) -> None:
        source = EpochGenerationSource(bus, change_retention=EpochChangeRetention(max_bytes=600))
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["m1"])])
        with pytest.raises(GenerationUnavailableError, match="could not be appended"):
            for each in range(20):
                await source.advance_with_change(_TABLE, [ChangedRow(ids=[f"row-{each}" * 8])])
        assert _log(bus).max_bytes == 600
        state = await _log(bus).state()
        assert state is not None and state.first_seq == 1, "the records already written were kept, not evicted"


class TestAWriterFollowsALogAnotherProcessPutBack:
    async def test_its_next_token_names_the_restored_incarnation_not_the_one_it_cached(self) -> None:
        bus = FakeNatsClient()
        writer = EpochGenerationSource(bus, restored_from_l3=True, restore_wait=timedelta(seconds=1))
        await writer.start_log()
        first = await writer.advance_with_change(_TABLE, [ChangedRow(ids=["a"])])
        lost = first.rpartition(":")[0]

        # NATS loses the log and another process -- the keeper, with its own source -- puts it back, while this
        # writer writes nothing
        _log(bus).vanish()
        restored = await _restore(EpochGenerationSource(bus), [_noted(_TABLE, "a")], lost=lost, covered_from=0)
        assert restored is not None and restored != lost

        after = await writer.advance_with_change(_TABLE, [ChangedRow(ids=["b"])])
        assert after.rpartition(":")[0] == restored, "the token names the log the append landed in"
        record = await EpochGenerationReader(bus).change(_TABLE, after)
        assert record is not None and [row.ids for row in record.rows] == [["b"]]


@dataclass
class _Notes:
    """one tenant's change notes of the table as the broker's l3.noted_keys door pages them: in time order,
    continued by the last time read, a page never splitting an instant."""

    notes: list[tuple[datetime, tuple[str, ...]]]
    answer: str | None = None
    pages: list[NotedKeysCursor | None] = field(default_factory=list)
    #: the most notes a page holds, below what the registry asks (a door's bytes end a page early too)
    page_rows: int | None = None

    async def noted_keys(
        self,
        table: str,
        *,
        noted_between: tuple[datetime, datetime],
        cursor: NotedKeysCursor | None,
        limit: int,
        max_bytes: int,
    ) -> NotedKeysPage | str:
        self.pages.append(cursor)
        if self.answer is not None:
            return self.answer
        since, until = noted_between
        after = (
            datetime.fromisoformat(cursor.after)
            if cursor is not None and cursor.after is not None
            else since - timedelta(microseconds=1)
        )
        found = [note for note in self.notes if after < note[0] <= until]
        limit = min(limit, self.page_rows or limit)
        taken, more = found[:limit], len(found) > limit
        if more:
            taken = [note for note in taken if note[0] < found[limit][0]]
        return NotedKeysPage(
            keys=tuple(keys for _, keys in taken),
            whole_table=False,
            next=NotedKeysCursor(slot=0, after=taken[-1][0].isoformat()) if more else None,
        )


async def _too_large(bus: _Lossy, writing: _Members, ids: Sequence[str]) -> tuple[datetime, datetime]:
    """a commit of ``ids`` too large to record, as the broker records it: L3 written, its notes in its bracket."""
    since = datetime.now(UTC)
    for each in ids:
        writing.l3_rows[each] = {"id": each, "member_id": f"new-{each}"}
    until = since + timedelta(seconds=1)
    await EpochGenerationSource(bus).advance_with_change(_TABLE, None, keys_unknown=True, noted_between=(since, until))
    return since, until


def _behind_count(reason: str) -> float:
    return REGISTRY.get_sample_value("collection_epoch_behind_total", {"table": _TABLE, "reason": reason}) or 0.0


class TestAnEpochTooLargeToRecordIsNamedByItsNotes:
    async def test_every_row_of_the_commit_is_applied_page_by_page_and_no_other(self, bus: _Lossy) -> None:
        writing, follower, reading = await _two_pods(bus)
        ids = [f"r{index}" for index in range(40)] + ["m1"]
        for each in ids:
            await _save(writing, each, "old")
        assert await _member_id(reading, "r7") == "old"
        bus.deaf = True
        since, _ = await _too_large(bus, writing, ids)
        bus.deaf = False
        # a note a row, three to an instant, and one note of the bracket's neighbour outside it
        notes = _Notes(
            [(since + timedelta(microseconds=index // 3), (each,)) for index, each in enumerate(ids)], page_rows=7
        )
        notes.notes.append((since - timedelta(seconds=1), ("m2",)))
        follower.registry.set_noted_keys_reader(notes)

        assert await follower.tick() == 1

        assert not follower.registry.behind_on(_TABLE)
        assert len(notes.pages) >= len(ids) // 7, "read a page at a time"
        assert [await _member_id(reading, each) for each in ids] == [f"new-{each}" for each in ids]
        assert reading.exists_in_cache_sync("m2"), "a row the bracket does not name stays cached"
        assert await follower.tick() == 0, "applied once: the next pass reads no notes"

    async def test_notes_that_no_longer_cover_it_leave_the_follower_behind_until_the_log_is_restored(
        self, bus: _Lossy, caplog: pytest.LogCaptureFixture
    ) -> None:
        writing, follower, reading = await _two_pods(bus)
        mark = follower.registry.generation_marks.recorded(_TABLE)
        assert mark is not None
        bus.deaf = True
        await _too_large(bus, writing, ["m1"])
        bus.deaf = False
        notes = _Notes([], answer="not_covered")
        follower.registry.set_noted_keys_reader(notes)
        counted = _behind_count("notes_not_covered")

        with caplog.at_level(logging.ERROR):
            await follower.tick()
            await follower.tick()

        assert follower.registry.behind_reason(_TABLE) == "notes_not_covered"
        assert _behind_count("notes_not_covered") == counted + 1, "counted once, however many passes ask"
        assert len(notes.pages) == 2, "every pass asks again"
        (said,) = [r.__dict__["extra_data"] for r in caplog.records if r.getMessage().startswith("behind on a table")]
        assert said["reason"] == "notes_not_covered"
        assert await _member_id(reading, "m1") == "ada", "behind serves what it holds: never a drop or a rebuild"
        assert reading.exists_in_cache_sync("m2")

        # the log is lost, and the change-note keeper puts it back from the notes that reach the follower's mark
        _log(bus).vanish()
        restored = await _restore(
            EpochGenerationSource(bus), [_noted(_TABLE, "m1")], lost=mark.rpartition(":")[0], covered_from=_seq(mark)
        )
        assert restored is not None
        await follower.tick()
        assert follower.registry.behind_reason(_TABLE) is None
        assert await _member_id(reading, "m1") == "new-m1"
        assert reading.exists_in_cache_sync("m2"), "the restore named m1 alone: nothing else was dropped"

    @pytest.mark.parametrize(
        ("answer", "reason"), [("notes_unavailable", "notes_unavailable"), ("not_covered", "notes_not_covered")]
    )
    async def test_why_the_notes_cannot_say_is_the_reason_it_is_behind(
        self, bus: _Lossy, answer: str, reason: str
    ) -> None:
        writing, follower, _ = await _two_pods(bus)
        await _too_large(bus, writing, ["m1"])
        follower.registry.set_noted_keys_reader(_Notes([], answer=answer))
        await follower.tick()
        assert follower.registry.behind_reason(_TABLE) == reason

    async def test_a_registry_with_no_reader_is_behind_as_keys_unknown(self, bus: _Lossy) -> None:
        writing, follower, _ = await _two_pods(bus)
        await _too_large(bus, writing, ["m1"])
        await follower.tick()
        assert follower.registry.behind_reason(_TABLE) == "keys_unknown"
