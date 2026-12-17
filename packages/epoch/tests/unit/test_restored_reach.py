"""A restored whole-table record keeps the reach its change notes name: a load's key prefixes, an operator's reset.

The keeper folds a table's whole-table notes into one :class:`NotedChange`; the restore appends it as the table's
record. Before the notes named their reach, every such record came back plain whole, and a follower of the restored
log read the whole table for a load that reached one state. These pin what the restore appends for each kind.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, Final

import pytest

from threetears.core.collections.change_notes import NotedChange
from threetears.core.collections.epoch_change import (
    OWED_CLEARED,
    RESET_REASON,
    ChangedRow,
    EpochChange,
    changed_prefix_runs,
    epoch_change_body,
    owed_delta_file_name,
)
from threetears.core.collections.table_restore import RestoredTable, VersionedTable
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.tenancy import TENANT_BY_SCHEMA, epoch_change_key, schema_tenant, tenant_column, value_tenant
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationSource
from threetears.nats import set_default_namespace

_TABLE = "lsf_rows"

#: two owners, each keeping the table in a schema of its own under the one name; A declared it writes owed files
_OWNER_A: Final = "owner_a"
_OWNER_B: Final = "owner_b"


def _relation(schema: str) -> RestoredTable:
    """the table as its restore declaration names it in ``schema``."""
    return VersionedTable(
        schema=schema,
        table=_TABLE,
        scope="race",
        keys=("race", "id"),
        instants=frozenset(),
        epochs="lsf_epochs",
        scope_prefix="race:",
        tenancy=TENANT_BY_SCHEMA,
        run_markers=True,
    )


_A: Final = _relation(_OWNER_A)
_B: Final = _relation(_OWNER_B)

#: owner A's key: a by-schema table's records go under its schema's tenant, the one key its owner reads
_A_KEY: Final = schema_tenant(_OWNER_A)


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


#: the record bound (``epoch_change._EPOCH_CHANGE_MAX_RECORD_BYTES``), spelled here so a bound that moves fails on
#: behaviour, not on an import
_RECORD_BOUND = 256 * 1024


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("restoredreach")


async def _restored(
    change: NotedChange,
    owed: Callable[[RestoredTable], Awaitable[bool]] | None = None,
    *,
    bus: FakeNatsClient | None = None,
) -> list[EpochChange]:
    """what a restore of ``change`` appends to the new log, record by record."""
    bus = bus if bus is not None else FakeNatsClient()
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


class TestARestoreOfAnOwnerThatWritesOwedFilesNamesOne:
    """a restore of a table whose owner declared it writes owed files: every record names a file of its own the owner
    writes by key, so a follower of the restored log never meets keys unknown or reloads; with no declaration, today's
    records."""

    @pytest.mark.parametrize("answer", [None, "no"])
    async def test_an_owner_that_declared_nothing_gets_today_s_records(self, answer: str | None) -> None:
        """Flips if a restore names an owed file for a table whose owner never writes one (its readers would wait on
        it for ever)."""
        for change in (
            NotedChange(table=_TABLE, whole_table=True, reason=RESET_REASON, declared=_A),
            NotedChange(table=_TABLE, rows=(ChangedRow(ids=["r1", "1"]),), declared=_A),
            NotedChange(table=_TABLE, bodies=(epoch_change_body(_TABLE, [ChangedRow(ids=["r1", "1"])]),), declared=_A),
        ):
            owed = None if answer is None else _Gate(lambda relation: False)
            [record] = await _restored(change, owed)
            assert record.delta_file is None and record.delta_file_owed is None
            # under ``_all``, a key a schema table's owner never reads: no owner is asked
            assert owed is None or owed.asked == [], "no owner asked of a key it never reads"

    async def test_a_reset_owes_the_clear_alone(self) -> None:
        """Flips if a restored reset, its marker saying reset, owes anything but the clear alone."""
        [record] = await _restored(
            NotedChange(table=_TABLE, tenant=_A_KEY, whole_table=True, reason=RESET_REASON, declared=_A),
            _Gate(lambda relation: True),
        )
        assert record.reason == RESET_REASON and record.delta_file_owed == "cleared" and record.delta_file_unconfirmed
        assert str(record.delta_file).startswith(f"{_TABLE}/owed-")

    async def test_a_whole_note_naming_no_reach_owes_nothing(self) -> None:
        """Flips if the plain whole table (notes naming no reach) is given an owed file no kind describes."""
        [record] = await _restored(
            NotedChange(table=_TABLE, tenant=_A_KEY, whole_table=True, declared=_A), _Gate(lambda relation: True)
        )
        assert record.delta_file is None and record.delta_file_owed is None

    async def test_a_load_s_prefixes_and_rows_owe_keys_files_one_a_record(self) -> None:
        """Flips if a restored load's prefixes, or a record of rows (built here or by the keeper's worker), owes no
        ``keys`` file, or two records share one (a restored record is a change of its own: its file holds its keys)."""
        prefixes = ({"race": "r1"},)
        [load] = await _restored(
            NotedChange(table=_TABLE, tenant=_A_KEY, whole_table=True, prefixes=prefixes, declared=_A),
            _Gate(lambda relation: True),
        )
        assert load.prefixes == [{"race": "r1"}] and load.delta_file_owed == "keys"
        rows = tuple(ChangedRow(ids=[f"r{i}" + "x" * 300, str(i)]) for i in range(2_000))
        gate = _Gate(lambda relation: True)
        records = await _restored(NotedChange(table=_TABLE, tenant=_A_KEY, rows=rows, declared=_A), gate)
        assert len(records) > 1 and all(record.delta_file_owed == "keys" for record in records)
        assert gate.asked == [_A], "awaited once for the relation, never a record or a row"
        assert len({record.delta_file for record in records}) == len(records), "one file a record"
        body = epoch_change_body(_TABLE, [ChangedRow(ids=["r1", "1"])])
        folded = await _restored(
            NotedChange(table=_TABLE, tenant=_A_KEY, bodies=(body, body), declared=_A), _Gate(lambda relation: True)
        )
        assert len(folded) == 2 and all(record.delta_file_owed == "keys" for record in folded)
        assert folded[0].rows == [ChangedRow(ids=["r1", "1"])] and folded[0].delta_file != folded[1].delta_file

    async def test_a_restored_split_run_deleted_names_one_owed_file_and_its_own_dates_each_record(self) -> None:
        """Flips if a restore of an opted-in owner's runs deleted, split across records within the bound, shares one
        owed file across them (the owner writes each from its own record's prefixes alone), names a record with no
        owed file, or loses a record's own delete epochs beside it (owner's ruling 2026-12-08: both stand)."""
        prefixes, epochs = _deleted_runs(3734)
        records = await _restored(
            NotedChange(
                table=_TABLE, tenant=_A_KEY, whole_table=True, prefixes=prefixes, prefix_epochs=epochs, declared=_A
            ),
            _Gate(lambda relation: True),
        )
        assert len(records) > 1, "the prefixes are split across records"
        assert all(record.delta_file_owed == "keys" and record.delta_file_unconfirmed for record in records)
        assert len({record.delta_file for record in records}) == len(records), "one owed file a record"
        assert all(
            record.run_deleted_at is not None and len(record.run_deleted_at) == len(record.prefixes or [])
            for record in records
        )
        assert [epoch for record in records for epoch in record.run_deleted_at or []] == list(epochs), (
            "each prefix's own delete epoch, in order, beside its record's owed file"
        )

    async def test_a_change_naming_no_relation_is_asked_of_no_owner_and_owes_nothing(self) -> None:
        """Flips if a restored change naming no relation (a producer that names none) is given an owed file: no owner
        can be told by its bare name, so none is asked, and its record is today's."""
        asked: list[RestoredTable] = []

        async def owners(relation: RestoredTable) -> bool:
            asked.append(relation)
            return True

        [record] = await _restored(NotedChange(table=_TABLE, whole_table=True, reason=RESET_REASON), owners)
        assert record.delta_file is None and record.delta_file_owed is None and asked == []

    async def test_only_a_change_under_the_key_the_owner_reads_owes_a_file(self) -> None:
        """Flips if a restored change names an owed file under a key its owner's reader never reads
        (``PodTenants(schema=<its schema>).keys_for(<its tenancy>)``): the owner writes the file only from a record it
        finds, so that file is never written and every platform reader of ``*.<table>.e`` waits on it for ever. A
        by-schema table's change under ``_all``, or a column table's under a customer's, names none (as before owed
        files); a column table's under ``_all`` names one."""

        async def yes(relation: RestoredTable) -> bool:
            return True

        [stray] = await _restored(NotedChange(table=_TABLE, whole_table=True, reason=RESET_REASON, declared=_A), yes)
        assert stray.reason == RESET_REASON and stray.delta_file is None and stray.delta_file_owed is None
        column = replace(_A, tenancy=tenant_column("race"))
        rows = (ChangedRow(ids=["r1", "1"], tenant=value_tenant("r1")),)
        [customer] = await _restored(
            NotedChange(table=_TABLE, tenant=value_tenant("r1"), rows=rows, declared=column), yes
        )
        assert customer.rows and customer.delta_file is None and customer.delta_file_owed is None
        [everyone] = await _restored(
            NotedChange(table=_TABLE, rows=(ChangedRow(ids=["r1", "1"]),), declared=column), yes
        )
        assert everyone.rows and everyone.delta_file_owed == "keys"


async def _key_records(bus: FakeNatsClient, owner: str) -> list[dict[str, Any]]:
    """every record under the owner's own key of the table, read by that key, as stored."""
    entries = await bus.change_log(EPOCH_CHANGES_BUCKET).records_after(
        epoch_change_key(_TABLE, schema_tenant(owner)), 0, 1 << 40
    )
    return [json.loads(entry.value) for entry in entries]


class TestTwoOwnersOfOneTableNameAreToldApart:
    """two owners keep a table of one name, each in a schema of its own; only owner A declared it writes owed files.
    Each owner's records are read by its own key: A's name an owed file, B's none."""

    async def test_a_restore_asks_each_owner_by_its_relation(self) -> None:
        """Flips if a restore asks the owners' gate by the bare name the two schemas share: one owner's "yes" then
        makes the other's records name a file it never writes, and that table's readers wait on it for ever."""
        bus = FakeNatsClient()
        gate = _Gate(lambda relation: relation.schema == _OWNER_A)
        source = EpochGenerationSource(bus, owners_write_owed=gate)
        await source.start_log()
        lost = (await source.log_state()).incarnation  # type: ignore[union-attr]
        bus.change_log(EPOCH_CHANGES_BUCKET).vanish()
        restored = await source.begin_restore(lost)
        assert restored is not None
        changes = [
            change
            for owner, relation in ((_OWNER_A, _A), (_OWNER_B, _B))
            for change in (
                NotedChange(
                    table=_TABLE, tenant=schema_tenant(owner), whole_table=True, reason=RESET_REASON, declared=relation
                ),
                NotedChange(
                    table=_TABLE,
                    tenant=schema_tenant(owner),
                    rows=(ChangedRow(ids=["r1", "1"], tenant=schema_tenant(owner)),),
                    declared=relation,
                ),
            )
        ]
        await source.finish_restore(changes, incarnation=restored, lost=lost, covered_from=0)
        a, b = await _key_records(bus, _OWNER_A), await _key_records(bus, _OWNER_B)
        assert [record.get("owed_kind") for record in a] == ["cleared", "keys"], "the declaring owner's records owe"
        assert len(b) == 2 and not any("owed_delta_file" in record for record in b), "never the other owner's"
        assert gate.asked == [_A, _B], "each relation awaited once for the whole restore, never per change or record"

    async def test_a_direct_advance_names_an_owed_file_under_the_one_owner_s_key_alone(self) -> None:
        """Flips if a direct advance (a reset the platform makes of one owner's table, naming its owed file) reaches
        another owner's key of the same name: the change log keys every record by its tenant, the owner's schema."""
        bus = FakeNatsClient()
        source = EpochGenerationSource(bus)
        await source.start_log()
        await source.advance_with_change(
            _TABLE,
            None,
            tenant=schema_tenant(_OWNER_A),
            reason=RESET_REASON,
            owed_delta_file=owed_delta_file_name(_TABLE),
            owed_kind=OWED_CLEARED,
        )
        await source.advance_with_change(_TABLE, None, tenant=schema_tenant(_OWNER_B), reason=RESET_REASON)
        a, b = await _key_records(bus, _OWNER_A), await _key_records(bus, _OWNER_B)
        assert [record.get("owed_kind") for record in a] == ["cleared"]
        assert len(b) == 1 and "owed_delta_file" not in b[0]
