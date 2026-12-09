"""A restored whole-table record keeps the reach its change notes name: a load's key prefixes, an operator's reset.

The keeper folds a table's whole-table notes into one :class:`NotedChange`; the restore appends it as the table's
record. Before the notes named their reach, every such record came back plain whole, and a follower of the restored
log read the whole table for a load that reached one state. These pin what the restore appends for each kind.
"""

from __future__ import annotations

import pytest

from threetears.core.collections.change_notes import NotedChange
from threetears.core.collections.epoch_change import (
    RESET_REASON,
    EpochChange,
    changed_prefix_runs,
    epoch_change_body,
)
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationSource
from threetears.nats import set_default_namespace

_TABLE = "lsf_rows"

#: the record bound (``epoch_change._EPOCH_CHANGE_MAX_RECORD_BYTES``), spelled here so a bound that moves fails on
#: behaviour, not on an import
_RECORD_BOUND = 256 * 1024


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("restoredreach")


async def _restored(change: NotedChange, *, bus: FakeNatsClient | None = None) -> list[EpochChange]:
    """what a restore of ``change`` appends to the new log, record by record."""
    bus = bus if bus is not None else FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    lost = (await source.log_state()).incarnation  # type: ignore[union-attr]
    bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
    restored = await source.begin_restore(lost)
    assert restored is not None
    await source.finish_restore([change], incarnation=restored, lost=lost, covered_from=0)
    state = await source.log_state()
    assert state is not None
    records = [await source.epoch_at(seq) for seq in range(1, state.last_seq + 1)]
    return [record for record in records if record is not None and record.table == _TABLE]


async def _stored(bus: FakeNatsClient) -> list[bytes]:
    """the stored bodies of the table's records in the restored log, as NATS holds them."""
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    state = await log.state()
    assert state is not None
    found = [await log.at(seq) for seq in range(state.first_seq, state.last_seq + 1)]
    return [entry.value for entry in found if entry is not None and f".{_TABLE}." in entry.key]


class TestARestoredWholeRecordKeepsItsReach:
    async def test_a_load_s_prefixes_come_back_as_its_prefixes(self) -> None:
        prefixes = ({"race": "r1"}, {"race": "r2"})
        [record] = await _restored(NotedChange(table=_TABLE, whole_table=True, prefixes=prefixes))
        assert record.whole_table
        assert record.prefixes == [{"race": "r1"}, {"race": "r2"}], "the load's prefixes, never the plain whole table"
        assert record.reason is None

    async def test_one_prefix_is_also_named_as_the_older_partition_as_the_writer_names_it(self) -> None:
        [record] = await _restored(NotedChange(table=_TABLE, whole_table=True, prefixes=({"race": "r1"},)))
        assert record.prefixes == [{"race": "r1"}]
        assert record.partition == {"race": "r1"}

    async def test_a_reset_comes_back_as_a_reset(self) -> None:
        [record] = await _restored(NotedChange(table=_TABLE, whole_table=True, reason=RESET_REASON))
        assert record.whole_table
        assert record.reason == RESET_REASON, "a reset, never a plain whole record"
        assert not record.prefixes

    async def test_a_whole_note_naming_no_reach_comes_back_plain_whole(self) -> None:
        [record] = await _restored(NotedChange(table=_TABLE, whole_table=True))
        assert record.whole_table and not record.prefixes and record.reason is None


def _deleted_runs(runs: int) -> tuple[tuple[dict[str, str], ...], tuple[int, ...]]:
    """``runs`` run-deleted prefixes shaped like a whole load's (a state, a race, a model run's id), each with its
    delete epoch, as ``table_restore.run_marker_changes`` names them."""
    states = ("PA", "GA", "AZ", "MI", "WI", "NV", "NC")
    prefixes = tuple(
        {
            "state_code": states[run % len(states)],
            "race_id": f"2026-11-03-G-{states[run % len(states)]}-{run % 40:02d}",
            "model_run_id": f"{run:08x}-5d1c-7a4e-9b2f-{run * 7919:012x}",
        }
        for run in range(runs)
    )
    return prefixes, tuple(7_400_000_000_000_000_000 + run for run in range(runs))


class TestARestoreOfManyRunsDeletedFitsTheRecordBound:
    async def test_3734_runs_deleted_come_back_as_several_records_each_within_the_bound_naming_every_prefix_once(
        self,
    ) -> None:
        """Flips if a restore names a table's runs deleted in one record past the bound (2026-12-05: 392,639 bytes for
        ``lsf_county_projections`` after a 3,734-run load, and the restore raised on every pass), drops any prefix or
        names one twice, reorders them, loses their delete epochs, or turns them into a plain whole-table drop."""
        prefixes, epochs = _deleted_runs(3734)
        with pytest.raises(GenerationUnavailableError, match="past the"):
            # the one record the restore used to write: past the bound, so the test is at the size that failed
            epoch_change_body(_TABLE, None, prefixes=prefixes, run_deleted_at=epochs)

        bus = FakeNatsClient()
        records = await _restored(
            NotedChange(table=_TABLE, whole_table=True, prefixes=prefixes, prefix_epochs=epochs, s_min=17), bus=bus
        )

        assert len(records) > 1, "the prefixes are split across records"
        for record in records:
            assert record.whole_table and record.reason is None and record.prefixes, "each a whole record of prefixes"
            assert record.partition is None or len(record.prefixes) == 1
            assert record.s_min == 17
            assert record.run_deleted_at is not None and len(record.run_deleted_at) == len(record.prefixes)
        assert [prefix for record in records for prefix in record.prefixes or []] == list(prefixes), (
            "every prefix exactly once, in order"
        )
        assert [epoch for record in records for epoch in record.run_deleted_at or []] == list(epochs), (
            "each prefix's own delete epoch, in order"
        )
        stored = await _stored(bus)
        assert len(stored) == len(records)
        assert all(len(body) <= _RECORD_BOUND for body in stored), [len(body) for body in stored]
        # the keeper sizes a restore by the same runs (log_keeper._bytes): one a record appended, each run's size
        # covering its record but the record's own few fields, so the part it chose to fit is the one appended
        runs = changed_prefix_runs(_TABLE, prefixes, epochs)
        assert len(runs) == len(stored)
        assert all(len(body) - 1024 <= run.size for run, body in zip(runs, stored, strict=True))

    async def test_one_prefix_alone_past_the_bound_is_refused_as_one_row_is(self) -> None:
        huge = ({"race_id": "r" * _RECORD_BOUND},)
        with pytest.raises(GenerationUnavailableError, match="key prefix"):
            await _restored(NotedChange(table=_TABLE, whole_table=True, prefixes=huge))


class TestANotedChangeNamesReachOnlyAsAWholeTable:
    def test_prefixes_or_a_reason_without_the_whole_table_are_refused(self) -> None:
        with pytest.raises(ValueError, match="whole-table"):
            NotedChange(table=_TABLE, prefixes=({"race": "r1"},))
        with pytest.raises(ValueError, match="whole-table"):
            NotedChange(table=_TABLE, reason=RESET_REASON)

    def test_a_reset_names_no_prefixes_and_a_reason_is_reset_only(self) -> None:
        with pytest.raises(ValueError, match="never key prefixes"):
            NotedChange(table=_TABLE, whole_table=True, prefixes=({"race": "r1"},), reason=RESET_REASON)
        with pytest.raises(ValueError, match="reason"):
            NotedChange(table=_TABLE, whole_table=True, reason="tidy")
