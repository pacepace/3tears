"""A writer's own record of key prefixes too many for one record is several records, each within the bound (H-9).

A change record is at most 256 KiB in the log. The restore and lost-writes recovery split a whole-table change's
prefixes into runs that each fit (``changed_prefix_runs``); the writer's own commit did not: a ``delete_prefixes`` of a
whole load's 3,734 runs in one transaction made one record of about 390 KB, which the log refuses. These pin that the
writer's record is split by the same helper, as a commit of too many rows is (``changed_row_runs``): one record a run,
in order, each a whole-table record naming only its run's prefixes; the commit's file, bracket and delete epochs on
every record as for a split commit of rows; and a small write still one record.
"""

from __future__ import annotations

from typing import Any, Final

import pytest

from threetears.core.collections import WRITE_GENERATION, CollectionRegistry
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.epoch_change import EpochChange, advance_recording, epoch_change_body
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationReader, EpochGenerationSource
from threetears.nats import set_default_namespace

from packages.core.tests.durable_support import ConnOnlyPool

#: the record bound (``epoch_change._EPOCH_CHANGE_MAX_RECORD_BYTES``), spelled here so a bound that moves fails on
#: behaviour, not on an import
_RECORD_BOUND: Final = 256 * 1024

PROJECTIONS = TableSchema(
    name="lsf_county_projections",
    primary_key=("state_code", "race_id", "model_run_id", "geo"),
    columns=[
        Column("state_code", STRING_TYPE),
        Column("race_id", STRING_TYPE),
        Column("model_run_id", STRING_TYPE),
        Column("geo", STRING_TYPE),
        Column("date_created", DATETIMETZ_TYPE, immutable=True),
        Column("date_updated", DATETIMETZ_TYPE),
    ],
    l1_eviction=TEST_L1_TABLE,
)
_TABLE: Final = PROJECTIONS.name
_FILE: Final = f"{_TABLE}/0123456789abcdef0123456789abcdef.arrow"


class _Projection(BaseEntity):
    primary_key_field = "geo"


class _Projections(collection_for_schema(PROJECTIONS, entity_class=_Projection)):  # type: ignore[misc]
    write_generation = WRITE_GENERATION


class _Conn:
    """a caller's connection that answers every prefix DELETE with no rows and reads nothing."""

    def transaction(self, **options: Any) -> Any:
        return _NoTransaction()

    async def fetchrow(self, sql: str, *params: Any) -> dict[str, Any]:
        raise AssertionError(f"a prefix delete reads no row: {sql!r}")

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        raise AssertionError(f"a prefix delete reads no row: {sql!r}")

    async def execute(self, sql: str, *params: Any) -> str:
        return "DELETE 0" if sql.startswith("DELETE") else "SELECT 1"


class _NoTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: Any) -> bool:
        return False


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("writerprefixruns")


def _whole_load(runs: int) -> list[dict[str, str]]:
    """``runs`` run prefixes shaped like a whole load's (a state, a race, a model run's id), as the 2026-12-05 load
    named them: 3,734 of them made one record of 392,639 bytes."""
    states = ("PA", "GA", "AZ", "MI", "WI", "NV", "NC")
    return [
        {
            "state_code": states[run % len(states)],
            "race_id": f"2026-11-03-G-{states[run % len(states)]}-{run % 40:02d}",
            "model_run_id": f"{run:08x}-5d1c-7a4e-9b2f-{run * 7919:012x}",
        }
        for run in range(runs)
    ]


async def _source() -> tuple[FakeNatsClient, EpochGenerationSource, str]:
    """a started log, its writer's source, and the table's epoch before any write."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    start = await source.read(_TABLE) or f"{(await source.log_state()).incarnation}:0"  # type: ignore[union-attr]
    return bus, source, start


async def _records(bus: FakeNatsClient, start: str, head: str) -> tuple[list[EpochChange], list[bytes]]:
    """the table's records after ``start`` up to ``head``, as a follower's walk reads them, and their stored bodies."""
    walk = await EpochGenerationReader(bus).changes_after(_TABLE, start, head)
    assert walk.complete, walk
    log = bus.change_log(EPOCH_CHANGES_BUCKET)
    stored: list[bytes] = []
    for change in walk.changes:
        entry = await log.at(int(change.token.rpartition(":")[2]))
        assert entry is not None
        stored.append(entry.value)
    return list(walk.changes), stored


def _collection(source: EpochGenerationSource) -> _Projections:
    registry = CollectionRegistry()
    registry.set_generation_source(source)
    collection = _Projections(registry, DefaultCoreConfig(), None)
    collection.l3_pool = ConnOnlyPool()
    return collection


async def test_a_delete_of_3734_prefixes_in_one_transaction_lands_as_several_records_each_within_the_bound() -> None:
    """Flips if the writer's own record of a ``delete_prefixes`` past the bound is one record (the log refuses it,
    so the commit's epoch is never appended), or its records drop a prefix, name one twice, reorder them, pass the
    bound, or stop being whole-table records of their prefixes."""
    prefixes = _whole_load(3734)
    with pytest.raises(GenerationUnavailableError, match="past the"):
        # the one record the writer used to append: past the bound, so the test is at the size that failed
        epoch_change_body(_TABLE, None, prefixes=prefixes)
    bus, source, start = await _source()
    collection = _collection(source)
    conn = _Conn()

    async with CallerTransaction(conn):
        await collection.delete_prefixes(prefixes, conn=conn)

    head = await source.read(_TABLE)
    assert head is not None
    records, stored = await _records(bus, start, head)
    assert len(records) > 1, "the prefixes are split across records"
    assert all(len(body) <= _RECORD_BOUND for body in stored), [len(body) for body in stored]
    for record in records:
        assert record.whole_table and record.prefixes and record.reason is None, "each a whole record of prefixes"
        assert not record.rows and not record.keys_unknown
        assert record.partition is None or [record.partition] == record.prefixes
    assert [prefix for record in records for prefix in record.prefixes or []] == prefixes, (
        "every prefix exactly once, in order"
    )
    assert records[-1].token == head, "the write's epoch is its last record's"


async def test_a_small_delete_is_still_exactly_one_record() -> None:
    """Flips if a delete of prefixes that fit one record is split, or is appended other than as before."""
    bus, source, start = await _source()
    collection = _collection(source)
    conn = _Conn()
    prefixes = _whole_load(3)

    async with CallerTransaction(conn):
        await collection.delete_prefixes(prefixes, conn=conn)

    head = await source.read(_TABLE)
    assert head is not None
    [record], _ = await _records(bus, start, head)
    assert record.whole_table and record.prefixes == prefixes and record.token == head
    assert (record.part, record.part_from) == (None, None)


async def test_a_split_commit_naming_its_file_names_it_on_every_record_with_its_place_and_bracket() -> None:
    """Flips if a split record of prefixes stops naming the commit's file, its place among the commit's records
    (``part``, and where the first went) or its bracket (``s_min``, ``s_max``): the writer rebuilding a lost file
    gathers the commit's every prefix by its parts, as for a commit of rows."""
    prefixes = _whole_load(3734)
    bus, source, start = await _source()

    head = await advance_recording(
        source, _TABLE, None, prefixes=prefixes, delta_file=_FILE, s_min=17, s_max=40, repair=False
    )

    assert head is not None
    records, stored = await _records(bus, start, head)
    assert len(records) > 1
    assert all(len(body) <= _RECORD_BOUND for body in stored), [len(body) for body in stored]
    first = int(records[0].token.rpartition(":")[2])
    assert [record.part for record in records] == [(index, len(records)) for index in range(len(records))]
    assert [record.part_from for record in records] == [None] + [first] * (len(records) - 1)
    assert {(record.delta_file, record.s_min, record.s_max) for record in records} == {(_FILE, 17, 40)}
    assert [prefix for record in records for prefix in record.prefixes or []] == prefixes


async def test_a_split_run_deleted_names_each_record_s_own_delete_epochs_in_order() -> None:
    """Flips if a split record of a run deleted loses its prefixes' delete epochs (``run_deleted_at``, one a prefix)
    or pairs them with another record's prefixes: a copy then cannot tell it from an older writer's load."""
    prefixes = _whole_load(3734)
    deleted_at = [7_400_000_000_000_000_000 + run for run in range(len(prefixes))]
    bus, source, start = await _source()

    head = await advance_recording(source, _TABLE, None, prefixes=prefixes, run_deleted_at=deleted_at, repair=False)

    assert head is not None
    records, stored = await _records(bus, start, head)
    assert len(records) > 1
    assert all(len(body) <= _RECORD_BOUND for body in stored), [len(body) for body in stored]
    assert [prefix for record in records for prefix in record.prefixes or []] == prefixes
    assert [epoch for record in records for epoch in record.run_deleted_at or []] == deleted_at
    for record in records:
        assert record.run_deleted_at is not None and len(record.run_deleted_at) == len(record.prefixes or [])
