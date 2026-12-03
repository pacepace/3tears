"""A restored whole-table record keeps the reach its change notes name: a load's key prefixes, an operator's reset.

The keeper folds a table's whole-table notes into one :class:`NotedChange`; the restore appends it as the table's
record. Before the notes named their reach, every such record came back plain whole, and a follower of the restored
log read the whole table for a load that reached one state. These pin what the restore appends for each kind.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from threetears.core.collections.change_notes import NotedChange
from threetears.core.collections.epoch_change import RESET_REASON, ChangedRow, EpochChange, epoch_change_body
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationSource
from threetears.nats import set_default_namespace

_TABLE = "lsf_rows"


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("restoredreach")


async def _restored(change: NotedChange, owed: Callable[[str], bool] | None = None) -> list[EpochChange]:
    """what a restore of ``change`` appends to the new log, record by record."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, owners_write_owed=owed)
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


class TestARestoreOfAnOwnerThatWritesOwedFilesNamesOne:
    """a restore of a table whose owner declared it writes owed files: every record names a file of its own the owner
    writes by key, so a follower of the restored log never meets keys unknown or reloads; with no declaration, today's
    records."""

    @pytest.mark.parametrize("owed", [None, lambda table: False])
    async def test_an_owner_that_declared_nothing_gets_today_s_records(
        self, owed: Callable[[str], bool] | None
    ) -> None:
        """Flips if a restore names an owed file for a table whose owner never writes one (its readers would wait on
        it for ever)."""
        for change in (
            NotedChange(table=_TABLE, whole_table=True, reason=RESET_REASON),
            NotedChange(table=_TABLE, rows=(ChangedRow(ids=["r1", "1"]),)),
            NotedChange(table=_TABLE, bodies=(epoch_change_body(_TABLE, [ChangedRow(ids=["r1", "1"])]),)),
        ):
            [record] = await _restored(change, owed)
            assert record.delta_file is None and record.delta_file_owed is None

    async def test_a_reset_owes_the_clear_alone(self) -> None:
        """Flips if a restored reset, its marker saying reset, owes anything but the clear alone."""
        [record] = await _restored(NotedChange(table=_TABLE, whole_table=True, reason=RESET_REASON), lambda t: True)
        assert record.reason == RESET_REASON and record.delta_file_owed == "cleared" and record.delta_file_unconfirmed
        assert str(record.delta_file).startswith(f"{_TABLE}/owed-")

    async def test_a_whole_note_naming_no_reach_owes_nothing(self) -> None:
        """Flips if the plain whole table (notes naming no reach) is given an owed file no kind describes."""
        [record] = await _restored(NotedChange(table=_TABLE, whole_table=True), lambda t: True)
        assert record.delta_file is None and record.delta_file_owed is None

    async def test_a_load_s_prefixes_and_rows_owe_keys_files_one_a_record(self) -> None:
        """Flips if a restored load's prefixes, or a record of rows (built here or by the keeper's worker), owes no
        ``keys`` file, or two records share one (a restored record is a change of its own: its file holds its keys)."""
        prefixes = ({"race": "r1"},)
        [load] = await _restored(NotedChange(table=_TABLE, whole_table=True, prefixes=prefixes), lambda t: True)
        assert load.prefixes == [{"race": "r1"}] and load.delta_file_owed == "keys"
        rows = tuple(ChangedRow(ids=[f"r{i}" + "x" * 300, str(i)]) for i in range(2_000))
        records = await _restored(NotedChange(table=_TABLE, rows=rows), lambda t: True)
        assert len(records) > 1 and all(record.delta_file_owed == "keys" for record in records)
        assert len({record.delta_file for record in records}) == len(records), "one file a record"
        body = epoch_change_body(_TABLE, [ChangedRow(ids=["r1", "1"])])
        folded = await _restored(NotedChange(table=_TABLE, bodies=(body, body)), lambda t: True)
        assert len(folded) == 2 and all(record.delta_file_owed == "keys" for record in folded)
        assert folded[0].rows == [ChangedRow(ids=["r1", "1"])] and folded[0].delta_file != folded[1].delta_file
