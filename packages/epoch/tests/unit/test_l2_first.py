"""an L2-first collection commits in NATS, and a saver makes L3 match it.

Pods on one in-process bus and bucket, all of one principal (one L2 scope), stand in for a writer pod,
a follower pod and the one claimed worker that runs the saver and the refiller. L3 is a dict the test
can make refuse a row, as a unique constraint would. The contract this pins:

- the commit is the row in L2 plus its epoch record in the change log; a writer that dies after it
  loses nothing, because the saver carries the commit to L3 later, and saving twice is harmless;
- a caller that waits for L3 is told when L3 refuses the row, and L2 no longer holds it;
- a collection that does not wait has an L3 refusal counted and logged at ERROR, and the saver moves on;
- when NATS loses everything, the change log is put back from the L3 change notes (what the keeper
  does; here the notes are the keys each L3 write named, as the trigger writes them) and the refiller
  puts the rows back; until then a pod serves what it holds and is behind, and afterwards it catches up
  through the normal epoch path without reading L3;
- without L2 the same write goes straight to L3.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timedelta
from typing import Any, ClassVar

import pytest
from sqlalchemy import Column, DateTime, MetaData, String, Table

from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections import NO_L2, WRITE_GENERATION, BaseCollection, CollectionRegistry
from threetears.core.collections.change_notes import NotedChange
from threetears.core.collections.epoch_change import ChangedRow
from threetears.core.collections.l2_first import (
    L2_FIRST,
    L2First,
    L2Refiller,
    L3Saver,
    l2_first_status,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.exceptions import (
    CommittedEpochHeldError,
    GenerationUnavailableError,
    L2LostError,
    SchemaTenantUnknownError,
)
from threetears.core.tenancy import TENANT_BY_SCHEMA, schema_tenant, tenant_column, value_tenant
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.utils.write_ledger import process_write_ledger
from threetears.epoch import (
    EPOCH_CHANGES_BUCKET,
    EPOCH_CHANGES_FILL_WARN_RATIO,
    EpochChangeRetention,
    EpochGenerationReader,
    EpochGenerationSource,
    generation_catchup_tick,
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


_TABLE = "results"
_FEED = "results_feed"
_SCOPE = "fleet"


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("l2first")


def _metadata(table: str) -> MetaData:
    metadata = MetaData()
    Table(
        table,
        metadata,
        Column("id", String(255), primary_key=True),
        Column("votes", String(255)),
        Column("date_created", DateTime(timezone=True)),
        Column("date_updated", DateTime(timezone=True)),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    return metadata


class _UniqueViolation(Exception):
    """what L3 raises for a row its constraint refuses, with the SQLSTATE a driver reports."""

    sqlstate = "23505"


class _Crash(Exception):
    """a process dying part-way through a write, as the saver sees it."""


class _L3:
    """one table's L3: its rows, the rows it refuses, and how often it was read."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.refused: set[str] = set()
        self.crash_on: set[str] = set()
        self.lands_then_drops: set[str] = set()
        self.writes = 0
        #: the key of each row an L3 write changed, as the table's change-note trigger notes it with the row
        self.notes: list[str] = []


class _Row(BaseEntity):
    primary_key_field = "id"


class _Results(BaseCollection[_Row]):
    """an L2-first collection over an L3 dict every pod of the test shares."""

    datetime_columns: ClassVar[frozenset[str]] = frozenset({"date_created", "date_updated"})
    write_generation = WRITE_GENERATION
    l2_first: ClassVar[L2First | None] = L2_FIRST
    _table: ClassVar[str] = _TABLE

    def __init__(self, registry: CollectionRegistry, l3: _L3, **kwargs: Any) -> None:
        self._l3 = l3
        self.l3_reads = 0
        #: how often the refiller read this table whole from L3 (_l3_pages)
        self.whole_reads = 0
        super().__init__(registry, DefaultCoreConfig(), **kwargs)

    @property
    def table_name(self) -> str:
        return self._table

    @property
    def entity_class(self) -> type[_Row]:
        return _Row

    async def fetch_from_store(self, entity_id: Any) -> dict[str, Any] | None:
        self.l3_reads += 1
        row = self._l3.rows.get(str(entity_id))
        return dict(row) if row is not None else None

    async def save_to_store(
        self, data: dict[str, Any], original_timestamp: datetime | None = None, *, conn: Any = None
    ) -> int:
        key = str(data["id"])
        if key in self._l3.crash_on:
            self._l3.crash_on.discard(key)
            raise _Crash(key)
        if key in self._l3.refused:
            raise _UniqueViolation(f"duplicate key value violates unique constraint ({key})")
        self._l3.rows[key] = dict(data)
        self._l3.notes.append(key)
        self._l3.writes += 1
        if key in self._l3.lands_then_drops:
            self._l3.lands_then_drops.discard(key)
            raise ConnectionResetError("the connection dropped before the commit was acknowledged")
        return 1

    async def delete_from_store(self, entity_id: Any) -> None:
        self._l3.rows.pop(str(entity_id), None)
        self._l3.notes.append(str(entity_id))

    def _l3_pages(self, *, page_size: int) -> AsyncIterator[list[dict[str, Any]]]:
        self.whole_reads += 1
        rows = [dict(row) for row in self._l3.rows.values()]

        async def pages() -> AsyncIterator[list[dict[str, Any]]]:
            for start in range(0, len(rows), page_size):
                yield rows[start : start + page_size]

        return pages()

    def serialize(self, data: dict[str, Any]) -> bytes:
        return json.dumps(data, default=str).encode("utf-8")

    def deserialize(self, data: bytes) -> dict[str, Any]:
        row: dict[str, Any] = json.loads(data)
        return row


class _Feed(_Results):
    """an L2-first collection whose loader can send its rows again, so its writes do not wait for L3."""

    l2_first = L2First(wait_for_l3=False, refetchable_from="the loader reads every row again from its source")
    _table: ClassVar[str] = _FEED


class _Pod:
    """one registry of the principal, with its own L1, generation source and reader."""

    def __init__(self, bus: FakeNatsClient, *, retention: EpochChangeRetention | None = None) -> None:
        l1 = SQLiteBackend(db_name=f"l2_first_{uuid.uuid4().hex[:8]}")
        l1.initialize(_metadata(_TABLE))
        l1.initialize(_metadata(_FEED))
        self.bus = bus
        self.registry = CollectionRegistry()
        self.registry.configure(l1_backend=l1, l2_client=bus, l3_pool=NoL3(), kv_key_scope=_SCOPE)
        # every process of a deployment running the change-note keeper: the keeper alone starts a lost log
        self.source = EpochGenerationSource(
            bus,
            change_retention=retention or EpochChangeRetention(),
            restored_from_l3=True,
            restore_wait=timedelta(0),
        )
        self.registry.set_generation_source(self.source)
        self.reader = EpochGenerationReader(bus)

    async def tick(self) -> int:
        return await generation_catchup_tick(self.registry, self.reader)


class _Fleet:
    """a writer, a follower and the claimed worker, over one L3 and the change log."""

    def __init__(self, bus: FakeNatsClient) -> None:
        self.bus = bus
        self.l3 = _L3()
        self.feed_l3 = _L3()
        self.lost: str | None = None
        self.writer, self.follower, self.worker = _Pod(bus), _Pod(bus), _Pod(bus)
        self.writing = _Results(self.writer.registry, self.l3)
        self.reading = _Results(self.follower.registry, self.l3)
        self.feeding = _Feed(self.writer.registry, self.feed_l3)
        self.feed_read = _Feed(self.follower.registry, self.feed_l3)
        self.working = _Results(self.worker.registry, self.l3)
        self.feed_work = _Feed(self.worker.registry, self.feed_l3)
        self.saver = L3Saver(self.worker.registry, epochs=self.worker.source)
        self.refiller = L2Refiller(self.worker.registry, epochs=self.worker.source)

    async def start(self) -> None:
        """start the log (the keeper's first sight), seed L2 from the empty L3 and start the follower following."""
        await self.worker.source.start_log()
        await self.refiller.run_pass()
        await self.follower.registry.start_invalidation_listener(self.bus)
        self.follower.registry.follow_generation(_TABLE)
        self.follower.registry.follow_generation(_FEED)
        await self.follower.tick()

    async def lose_nats(self) -> None:
        """every memory bucket loses every entry, as a full broker restart does."""
        state = await self.worker.source.log_state()
        self.lost = None if state is None else state.incarnation
        (await self.bus.kv_bucket(name="collections")).wipe()
        self.bus.change_log(EPOCH_CHANGES_BUCKET).vanish()

    async def restore(self) -> str | None:
        """put the lost change log back from the change notes, as the keeper does, covering it from its start."""
        assert self.lost is not None
        notes = [
            NotedChange(table=table, rows=tuple(ChangedRow(ids=[key]) for key in dict.fromkeys(l3.notes)))
            for table, l3 in ((_TABLE, self.l3), (_FEED, self.feed_l3))
            if l3.notes
        ]
        return await _restore(self.worker.source, notes, lost=self.lost, covered_from=0)


async def _save(collection: _Results, entity_id: str, votes: str) -> None:
    await collection.save_entity(collection.create({"id": entity_id, "votes": votes}))


async def _votes(collection: _Results, entity_id: str) -> str | None:
    row = await collection.ensure(entity_id)
    return None if row is None else str(row["votes"])


@pytest.fixture
async def fleet() -> _Fleet:
    started = _Fleet(FakeNatsClient())
    await started.start()
    return started


class TestTheCommitIsInNats:
    async def test_a_waiting_save_is_in_l2_l3_and_noted_when_it_returns(self, fleet: _Fleet) -> None:
        await _save(fleet.writing, "precinct-1", "10")

        assert fleet.l3.rows["precinct-1"]["votes"] == "10"
        assert fleet.l3.notes == ["precinct-1"], "the L3 write left its change note"
        token = await fleet.writer.reader.read(_TABLE)
        assert token is not None
        record = await fleet.writer.reader.change(_TABLE, token)
        assert record is not None
        assert [row.ids for row in record.rows] == [["precinct-1"]]
        assert record.rows[0].l3_pending

    async def test_the_follower_reads_the_row_from_l2_never_from_l3(self, fleet: _Fleet) -> None:
        await _save(fleet.writing, "precinct-1", "10")
        assert await _votes(fleet.reading, "precinct-1") == "10"
        assert await _votes(fleet.reading, "precinct-404") is None, "L2 is complete, so a miss is an absence"
        assert fleet.reading.l3_reads == 0

    async def test_the_saver_does_not_save_a_settled_commit_again(self, fleet: _Fleet) -> None:
        await _save(fleet.writing, "precinct-1", "10")
        writes = fleet.l3.writes
        result = await fleet.saver.run_pass()
        assert result.settled == 1
        assert result.saved == 0
        assert fleet.l3.writes == writes


class TestACrashBetweenTheCommitAndTheL3Save:
    async def test_the_saver_carries_a_commit_nobody_saved(self, fleet: _Fleet) -> None:
        await _save(fleet.feeding, "precinct-1", "10")
        await _save(fleet.feeding, "precinct-2", "20")
        assert fleet.feed_l3.rows == {}, "a no-wait write returns at the commit, before L3 has it"

        result = await fleet.saver.run_pass()

        assert result.saved == 2
        assert fleet.feed_l3.rows["precinct-1"]["votes"] == "10"
        assert fleet.feed_l3.rows["precinct-2"]["votes"] == "20"
        assert sorted(fleet.feed_l3.notes) == ["precinct-1", "precinct-2"], "the saver's L3 writes are noted too"

    async def test_a_writer_that_dies_between_its_commit_and_its_l2_apply_loses_nothing(
        self, fleet: _Fleet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _save(fleet.feeding, "precinct-1", "10")
        bucket = await fleet.bus.kv_bucket(name="collections")
        real_update = bucket.update

        async def dies(**kwargs: Any) -> int | None:
            raise _Crash("the writer died after its commit, before applying its row")

        monkeypatch.setattr(bucket, "update", dies)
        with pytest.raises(_Crash):
            await _save(fleet.feeding, "precinct-1", "11")
        monkeypatch.setattr(bucket, "update", real_update)
        fleet.feed_work.evict_from_cache_sync("precinct-1")
        assert await _votes(fleet.feed_work, "precinct-1") == "10", "the commit is in the log, not yet in L2"

        await fleet.saver.run_pass()

        fleet.feed_work.evict_from_cache_sync("precinct-1")
        assert await _votes(fleet.feed_work, "precinct-1") == "11", "the saver applied the committed row to L2"
        await fleet.follower.tick()
        assert await _votes(fleet.feed_read, "precinct-1") == "11", "a follower catches up to it from the log"
        assert fleet.feed_l3.rows["precinct-1"]["votes"] == "11"

    async def test_a_saver_that_dies_mid_pass_is_resumed_and_saving_twice_is_harmless(self, fleet: _Fleet) -> None:
        await _save(fleet.feeding, "precinct-1", "10")
        await _save(fleet.feeding, "precinct-2", "20")
        fleet.feed_l3.crash_on.add("precinct-2")
        with pytest.raises(_Crash):
            await fleet.saver.run_pass()
        assert fleet.feed_l3.rows["precinct-1"]["votes"] == "10"
        assert "precinct-2" not in fleet.feed_l3.rows

        restarted = L3Saver(fleet.worker.registry, epochs=fleet.worker.source)
        result = await restarted.run_pass()

        assert result.saved == 1, "the saver resumed after the last epoch it finished"
        assert fleet.feed_l3.rows["precinct-2"]["votes"] == "20"
        again = L3Saver(fleet.worker.registry, epochs=fleet.worker.source)
        before = dict(fleet.feed_l3.rows)
        await again.run_pass()
        assert fleet.feed_l3.rows == before

    async def test_the_newest_value_wins_whatever_epoch_the_saver_reaches_first(self, fleet: _Fleet) -> None:
        await _save(fleet.feeding, "precinct-1", "10")
        await _save(fleet.feeding, "precinct-1", "11")
        await fleet.saver.run_pass()
        assert fleet.feed_l3.rows["precinct-1"]["votes"] == "11"

    async def test_a_delete_reaches_l3(self, fleet: _Fleet) -> None:
        await _save(fleet.feeding, "precinct-1", "10")
        await fleet.saver.run_pass()
        await fleet.feeding.delete("precinct-1")
        assert "precinct-1" in fleet.feed_l3.rows
        await fleet.saver.run_pass()
        assert "precinct-1" not in fleet.feed_l3.rows
        assert await _votes(fleet.feed_read, "precinct-1") is None
        assert fleet.feed_read.l3_reads == 0


class TestAWaitingCallerSeesAnL3Refusal:
    async def test_the_error_reaches_the_caller_and_l2_is_withdrawn(self, fleet: _Fleet) -> None:
        await _save(fleet.writing, "precinct-1", "10")
        assert await _votes(fleet.reading, "precinct-1") == "10"
        fleet.l3.refused.add("precinct-1")

        with pytest.raises(_UniqueViolation):
            await _save(fleet.writing, "precinct-1", "99")

        assert fleet.l3.rows["precinct-1"]["votes"] == "10"
        assert await _votes(fleet.reading, "precinct-1") == "10", "the follower never serves the refused value"
        assert await _votes(fleet.working, "precinct-1") == "10", "L2 holds the value L3 has"

    async def test_a_save_whose_outcome_is_unknown_converges_on_l2(self, fleet: _Fleet) -> None:
        await _save(fleet.writing, "precinct-1", "10")
        fleet.l3.lands_then_drops.add("precinct-1")
        with pytest.raises(ConnectionResetError):
            await _save(fleet.writing, "precinct-1", "99")
        assert fleet.l3.rows["precinct-1"]["votes"] == "99", "L3 took it, though the caller was told it failed"
        assert await _votes(fleet.reading, "precinct-1") == "10"
        await fleet.saver.run_pass()
        assert fleet.l3.rows["precinct-1"]["votes"] == "10", "the saver made L3 hold what L2 holds"

    async def test_a_refused_new_row_leaves_no_row(self, fleet: _Fleet) -> None:
        fleet.l3.refused.add("precinct-9")
        with pytest.raises(_UniqueViolation):
            await _save(fleet.writing, "precinct-9", "1")
        assert await _votes(fleet.reading, "precinct-9") is None
        result = await fleet.saver.run_pass()
        assert result.rejected == 0, "the writer settled its own refusal; the saver has nothing to alarm on"


class TestANoWaitRefusalIsLoud:
    async def test_counted_logged_and_never_wedging_the_saver(
        self, fleet: _Fleet, caplog: pytest.LogCaptureFixture
    ) -> None:
        fleet.feed_l3.refused.add("precinct-1")
        await _save(fleet.feeding, "precinct-1", "10")
        await _save(fleet.feeding, "precinct-2", "20")
        with caplog.at_level(logging.ERROR):
            result = await fleet.saver.run_pass()
        assert result.rejected == 1
        assert result.saved == 1
        assert fleet.feed_l3.rows["precinct-2"]["votes"] == "20"
        assert any("L3 refused" in record.getMessage() for record in caplog.records if record.levelno == logging.ERROR)
        assert (await fleet.saver.run_pass()).rejected == 0, "the saver moved past it"


class TestL2Lost:
    async def test_the_refill_reads_l3_only_while_l2_holds_no_data(self, fleet: _Fleet) -> None:
        """L2Refiller.run_pass -> L2Refiller.refill -> L2FirstSupport.refill_from_l3 -> _l3_pages: the one whole read
        of L3, reached only while L2 holds nothing for the table (its first fill, or after NATS lost the memory bucket
        and the complete mark with it); never for a write, a pass with L2 complete, or before the log is back."""
        assert (fleet.working.whole_reads, fleet.feed_work.whole_reads) == (1, 1), "the first fill: L2 held nothing"
        await _save(fleet.writing, "precinct-1", "10")
        await _save(fleet.feeding, "precinct-2", "20")
        await fleet.saver.run_pass()
        for _ in range(3):
            assert await fleet.refiller.run_pass() == 0, "L2 holds the table complete: nothing to refill"
        assert (fleet.working.whole_reads, fleet.feed_work.whole_reads) == (1, 1), "a write never reads L3 whole"

        await fleet.lose_nats()
        assert await fleet.refiller.run_pass() == 0, "the refiller waits for the keeper to put the log back"
        assert (fleet.working.whole_reads, fleet.feed_work.whole_reads) == (1, 1)
        assert await fleet.restore()
        assert await fleet.refiller.run_pass() == 2, "NATS lost every row and the mark: both tables refill once"
        assert (fleet.working.whole_reads, fleet.feed_work.whole_reads) == (2, 2)
        assert await fleet.refiller.run_pass() == 0
        assert (fleet.working.whole_reads, fleet.feed_work.whole_reads) == (2, 2), "complete again: never read again"

    async def test_the_restore_and_refill_bring_the_pod_back_without_it_reading_l3(self, fleet: _Fleet) -> None:
        await _save(fleet.writing, "precinct-1", "10")
        await _save(fleet.writing, "precinct-2", "20")
        assert await _votes(fleet.reading, "precinct-1") == "10"
        assert await _votes(fleet.reading, "precinct-2") == "20"
        await _save(fleet.writing, "precinct-3", "30")

        await fleet.lose_nats()

        assert await _votes(fleet.reading, "precinct-1") == "10", "a pod serves what it holds"
        with pytest.raises(L2LostError):
            await fleet.reading.ensure("precinct-3")
        await fleet.follower.tick()
        assert fleet.follower.registry.behind_on(_TABLE), "and reports itself behind"
        with pytest.raises(L2LostError):
            await _save(fleet.writing, "precinct-4", "40")
        assert await fleet.refiller.run_pass() == 0, "the refiller waits for the keeper to put the log back"

        assert await fleet.restore()
        assert await fleet.refiller.run_pass() >= 1

        await fleet.follower.tick()
        assert not fleet.follower.registry.behind_on(_TABLE)
        assert await _votes(fleet.reading, "precinct-3") == "30"
        assert await _votes(fleet.reading, "precinct-2") == "20"
        assert fleet.reading.l3_reads == 0, "no pod read L3"
        await _save(fleet.writing, "precinct-4", "40")
        assert await _votes(fleet.reading, "precinct-4") == "40"

    async def test_an_ordinary_write_after_the_loss_does_not_shut_out_the_restore(self, fleet: _Fleet) -> None:
        await _save(fleet.writing, "precinct-1", "10")
        assert await _votes(fleet.reading, "precinct-1") == "10"
        await fleet.follower.registry.stop_invalidation_listener()
        await _save(fleet.writing, "precinct-1", "11")
        incarnation = (await fleet.writer.source.read(_TABLE) or "").rpartition(":")[0]
        await fleet.lose_nats()

        # a table that is not L2-first writes before the keeper's restore: it waits, and starts no log
        with pytest.raises(GenerationUnavailableError, match="restore"):
            await fleet.writer.source.advance_with_change("other_table", [ChangedRow(ids=["o1"])])
        assert await fleet.bus.change_log(EPOCH_CHANGES_BUCKET).state() is None

        await fleet.restore()
        await fleet.refiller.run_pass()
        head = await fleet.writer.source.read(_TABLE)
        assert head is not None
        restored = head.rpartition(":")[0]
        lineage = await fleet.writer.source.continues(restored)
        assert isinstance(lineage, tuple) and lineage[0] == incarnation, "the restored log continues the lost one"
        await fleet.follower.tick()
        assert not fleet.follower.registry.behind_on(_TABLE)
        assert await _votes(fleet.reading, "precinct-1") == "11"
        written = await fleet.writer.source.advance_with_change("other_table", [ChangedRow(ids=["o1"])])
        assert written.rpartition(":")[0] == restored

    async def test_a_missed_epoch_is_restored_and_applied_through_the_normal_path(self, fleet: _Fleet) -> None:
        await _save(fleet.writing, "precinct-1", "10")
        assert await _votes(fleet.reading, "precinct-1") == "10"
        await fleet.follower.registry.stop_invalidation_listener()
        await _save(fleet.writing, "precinct-1", "11")
        await fleet.lose_nats()

        await fleet.restore()
        await fleet.refiller.run_pass()
        await fleet.follower.tick()

        assert not fleet.follower.registry.behind_on(_TABLE), "the notes cover the mark: nothing is lost"
        assert await _votes(fleet.reading, "precinct-1") == "11"
        assert fleet.reading.l3_reads == 0


class TestWithoutL2:
    async def test_the_same_api_writes_straight_to_l3(self) -> None:
        l1 = SQLiteBackend(db_name=f"l2_first_{uuid.uuid4().hex[:8]}")
        l1.initialize(_metadata(_TABLE))
        registry = CollectionRegistry()
        registry.configure(l1_backend=l1, l3_pool=NoL3())
        l3 = _L3()
        collection = _Results(registry, l3, nats_client=NO_L2)
        await _save(collection, "precinct-1", "10")
        assert l3.rows["precinct-1"]["votes"] == "10"
        assert await _votes(collection, "precinct-1") == "10"


class TestTheDeclaration:
    def test_a_collection_that_does_not_wait_says_where_its_data_comes_from(self) -> None:
        with pytest.raises(ValueError, match="refetchable_from"):
            L2First(wait_for_l3=False)

    def test_waiting_is_the_default(self) -> None:
        assert L2_FIRST.wait_for_l3


class TestTheChangeLogWarnsBeforeItFills:
    async def test_the_fill_ratio_is_measured_and_warned_on(self, caplog: pytest.LogCaptureFixture) -> None:
        bus = FakeNatsClient()
        source = EpochGenerationSource(bus, change_retention=EpochChangeRetention(max_bytes=3000))
        for each in range(17):
            await source.advance_with_change(_TABLE, [ChangedRow(ids=[f"row-{each:04d}"])])
        with caplog.at_level(logging.WARNING):
            ratio = await source.observe_change_log_fill()
        assert ratio is not None
        assert ratio > EPOCH_CHANGES_FILL_WARN_RATIO
        assert any("epoch change log" in record.getMessage() for record in caplog.records)


class TestTheOperatorSeesWhereEachTableStands:
    async def test_lost_then_refilled_then_saved(self, fleet: _Fleet) -> None:
        await _save(fleet.feeding, "precinct-1", "10")
        statuses = {s.table: s for s in await l2_first_status(fleet.worker.registry, epochs=fleet.worker.source)}
        assert statuses[_FEED].complete
        assert statuses[_FEED].unsaved_epochs == 1, "the no-wait write waits for the saver"
        await fleet.saver.run_pass()
        statuses = {s.table: s for s in await l2_first_status(fleet.worker.registry, epochs=fleet.worker.source)}
        assert statuses[_FEED].unsaved_epochs == 0
        await fleet.lose_nats()
        statuses = {s.table: s for s in await l2_first_status(fleet.worker.registry, epochs=fleet.worker.source)}
        assert statuses[_FEED].generation is None
        assert not statuses[_FEED].complete
        restored = await fleet.restore()
        await fleet.refiller.run_pass()
        statuses = {s.table: s for s in await l2_first_status(fleet.worker.registry, epochs=fleet.worker.source)}
        assert statuses[_FEED].complete
        generation = statuses[_FEED].generation
        assert generation is not None and generation.rpartition(":")[0] == restored, "under the restored log"


class TestEveryReadAndWritePathStaysOnL2:
    async def test_a_reload_reads_l2_never_l3(self, fleet: _Fleet) -> None:
        await _save(fleet.writing, "precinct-1", "10")
        entity = await fleet.reading.get("precinct-1")
        assert entity is not None
        await _save(fleet.writing, "precinct-1", "12")
        await fleet.reading.reload_entity(entity)
        assert entity.to_dict()["votes"] == "12"
        assert fleet.reading.l3_reads == 0

    async def test_a_write_straight_to_l3_is_refused(self, fleet: _Fleet) -> None:
        with pytest.raises(ValueError, match="L2-first"):
            async with fleet.writing.bypassing_write("precinct-1"):
                pass

    async def test_a_save_cannot_join_a_callers_transaction(self, fleet: _Fleet) -> None:
        with pytest.raises(ValueError, match="L2-first"):
            await fleet.writing.save_entity(fleet.writing.create({"id": "precinct-1", "votes": "1"}), conn=object())


_BY_VOTES = "results_by_votes"
_OWNED = "results_owned"
_OWNED_PLAIN = "results_owned_plain"


class _ByVotes(_Results):
    """an L2-first table keyed for tenancy by a column: each commit's record goes under that row's tenant."""

    tenancy = tenant_column("votes")
    _table: ClassVar[str] = _BY_VOTES


class _Owned(_Results):
    """an L2-first agent-schema table: each commit's record goes under the schema the registry names."""

    tenancy = TENANT_BY_SCHEMA
    _table: ClassVar[str] = _OWNED


class _OwnedPlain(_Results):
    """an agent-schema table written L3-first, in-process, through a source that records its changes."""

    tenancy = TENANT_BY_SCHEMA
    l2_first = None
    _table: ClassVar[str] = _OWNED_PLAIN


def _tenant_pod(bus: FakeNatsClient, *, schema: str | None) -> _Pod:
    pod = _Pod(bus)
    for table in (_BY_VOTES, _OWNED, _OWNED_PLAIN):
        l1 = SQLiteBackend(db_name=f"l2_first_{uuid.uuid4().hex[:8]}")
        l1.initialize(_metadata(table))
        pod.registry.bind_table(table, l1_backend=l1)
    pod.registry.set_l3_schema(schema)
    return pod


async def _keys(bus: FakeNatsClient, table: str) -> list[str]:
    return [entry.key for entry in await bus.change_log(EPOCH_CHANGES_BUCKET).records_after(f"*.{table}.e", 0, 100)]


class TestEveryOwnWriteNamesItsTenant:
    """the writes a process records itself (L2-first commits, in-process L3 writes) key their records by tenancy."""

    async def test_an_l2_first_commit_goes_under_its_rows_tenant(self) -> None:
        bus = FakeNatsClient()
        pod = _tenant_pod(bus, schema=None)
        await pod.source.start_log()
        await _save(_ByVotes(pod.registry, _L3()), "p1", "customer-a")
        assert await _keys(bus, _BY_VOTES) == [f"{value_tenant('customer-a')}.{_BY_VOTES}.e"]

    async def test_an_l2_first_commit_of_a_schema_table_goes_under_the_registrys_schema(self) -> None:
        bus = FakeNatsClient()
        pod = _tenant_pod(bus, schema="agent_a")
        await pod.source.start_log()
        await _save(_Owned(pod.registry, _L3()), "p1", "1")
        assert await _keys(bus, _OWNED) == [f"{schema_tenant('agent_a')}.{_OWNED}.e"]

    async def test_an_in_process_write_of_a_schema_table_goes_under_the_registrys_schema(self) -> None:
        bus = FakeNatsClient()
        pod = _tenant_pod(bus, schema="agent_a")
        await pod.source.start_log()
        await _save(_OwnedPlain(pod.registry, _L3()), "p1", "1")
        assert await _keys(bus, _OWNED_PLAIN) == [f"{schema_tenant('agent_a')}.{_OWNED_PLAIN}.e"]

    @pytest.mark.parametrize("cls", [_Owned, _OwnedPlain])
    def test_a_schema_table_whose_registry_names_no_schema_is_refused(self, cls: type[_Results]) -> None:
        pod = _tenant_pod(FakeNatsClient(), schema=None)
        with pytest.raises(ValueError, match=f"'{cls._table}' is declared TENANT_BY_SCHEMA"):
            cls(pod.registry, _L3())

    async def test_an_advance_with_no_schema_is_refused_never_put_on_all(self) -> None:
        bus = FakeNatsClient()
        pod = _tenant_pod(bus, schema="agent_a")
        await pod.source.start_log()
        collection = _OwnedPlain(pod.registry, _L3())
        pod.registry.set_l3_schema(None)
        with pytest.raises(SchemaTenantUnknownError):
            await _save(collection, "p1", "1")
        assert await _keys(bus, _OWNED_PLAIN) == [], "nothing went on _all"


class _ManyAtOnce(_Feed):
    """the feed, with a many-row L3 save as a schema-backed collection has: each call recorded."""

    calls: ClassVar[list[list[str]]] = []

    saves_many_to_store = True
    #: when set, the many-row save fails as a unique violation would
    refusing: ClassVar[bool] = False

    async def save_many_to_store(self, rows: list[dict[str, Any]]) -> int:
        if type(self).refusing:
            raise _UniqueViolation("duplicate key value violates unique constraint")
        type(self).calls.append(sorted(str(row["id"]) for row in rows))
        for row in rows:
            self._l3.rows[str(row["id"])] = dict(row)
            self._l3.writes += 1
        return len(rows)


class TestABacklogIsSavedManyRowsAtOnce:
    async def _fleet(self) -> _Fleet:
        fleet = _Fleet(FakeNatsClient())
        fleet.feeding = _ManyAtOnce(fleet.writer.registry, fleet.feed_l3)
        fleet.feed_work = _ManyAtOnce(fleet.worker.registry, fleet.feed_l3)
        _ManyAtOnce.calls = []
        await fleet.start()
        return fleet

    async def test_a_backlog_of_epochs_goes_to_l3_in_one_save_holding_l2s_newest_rows(self) -> None:
        """Flips if a backlog is saved a row a statement where the collection saves many at once, or saves other
        than L2's newest value of each key."""
        fleet = await self._fleet()
        for n in range(40):
            await _save(fleet.feeding, f"precinct-{n % 10}", str(n))

        result = await fleet.saver.run_pass()

        assert _ManyAtOnce.calls == [sorted(f"precinct-{n}" for n in range(10))]
        assert result.saved == 40
        assert {key: row["votes"] for key, row in fleet.feed_l3.rows.items()} == {
            f"precinct-{n}": str(30 + n) for n in range(10)
        }
        assert (await fleet.saver.run_pass()).saved == 0, "the position moved past every epoch saved"

    async def test_a_window_the_many_row_save_refuses_is_saved_an_epoch_at_a_time(self) -> None:
        """Flips if a failure of the many-row save loses the window, rather than saving it as an epoch at a time."""
        fleet = await self._fleet()
        for n in range(5):
            await _save(fleet.feeding, f"precinct-{n}", str(n))

        _ManyAtOnce.refusing = True
        try:
            result = await fleet.saver.run_pass()
        finally:
            _ManyAtOnce.refusing = False

        assert result.saved == 5
        assert sorted(fleet.feed_l3.rows) == [f"precinct-{n}" for n in range(5)]


async def _held_landed() -> None:
    return None


class TestAnL2FirstWriteTheFullLogRefusedNeverSaysItsEpochIsHeld:
    async def test_a_refused_l2_first_save_raises_plain_with_an_older_held_entry_of_the_table(self) -> None:
        """Flips if an L2-first save the full change log refused reads as committed with its epoch held: its append
        IS its commit, so nothing was written, and a caller taking it as saved loses the row. An older entry of the
        same table held in the ledger must not change that."""
        bus = FakeNatsClient()
        pod = _Pod(bus, retention=EpochChangeRetention(max_bytes=3000))
        await pod.source.start_log()
        l3 = _L3()
        results = _Results(pod.registry, l3)
        ledger = process_write_ledger()
        older = ledger.lost_advance(_TABLE, _held_landed, error="an older write's advance")
        try:
            refused: GenerationUnavailableError | None = None
            for n in range(200):
                try:
                    await _save(results, f"precinct-{n:03d}", str(n))
                except GenerationUnavailableError as exc:
                    refused = exc
                    break
            assert refused is not None, "the change log never filled"
            assert "maximum bytes" in str(refused)
            assert not isinstance(refused, CommittedEpochHeldError)
            assert f"precinct-{n:03d}" not in l3.rows
            assert ledger.lost[-1] is older
        finally:
            # the process's ledger is left as found: the older entry's retry does nothing, so the repair lands it
            await ledger.repair_pending()
            assert older not in ledger.lost
