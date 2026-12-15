"""A committed write's keys settle the collection cache a batch at a time: no Python call a row, for any writer.

Measured (reports evidence-2026-12-01-lsf-load, a 12-run LSF load of 722,000 rows, cProfile of the serving process):
1.44 M ``BaseCollection._fence_key`` calls (11.0 s; a key's fence text made twice a row, by the save's eviction and the
settle's, whether or not any read was in flight) and 707,699 ``CollectionRegistry._apply_row_message`` calls (9.4 s; the
writer's own registry applying each key its commits' delta files name, one row message a key). Pace, 2026-12-01: batch
at a time, for every caller.

Each test writes or applies 100,000 keys and counts the per-row work through public seams: a key value's text
(``key_text``, which a fence text makes a value at a time), a table's scan drop (which a row message makes a row), an L2
probe, an L1 delete. None, or one a batch, never one a row. The semantics each pins hold on the old code too: every row
leaves L1, a read in flight is still overtaken by the eviction, the copy is told the keys once, the advance is counted
once for its rows.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Column as SaColumn
from sqlalchemy import DateTime, MetaData, String, Table

from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections.base import BaseCollection
from threetears.core.collections.epoch_change import EpochChange, key_text as real_key_text
from threetears.core.collections.invalidation_rows import invalidation_batches
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.scan_cache import ScanCache
from threetears.core.collections.schema_backed import STRING_TYPE, Column, TableSchema, collection_for_schema
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

pa = pytest.importorskip("pyarrow")

# imported after the skip: the delta files are Arrow's
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402

#: the write: a commit of this many rows
_ROWS = 100_000

#: the table, keyed as an LSF table is: a state, then a row id
_TABLE = "votes"


def _keys(count: int = _ROWS) -> list[tuple[str, str]]:
    return [(f"S{n % 50:02d}", f"{n:08d}") for n in range(count)]


def _schema() -> TableSchema:
    return TableSchema(
        name=_TABLE,
        primary_key=("state", "geo_id"),
        columns=[Column("state", STRING_TYPE), Column("geo_id", STRING_TYPE), Column("payload", STRING_TYPE)],
        l1_eviction=TEST_L1_TABLE,
    )


class _Vote(BaseEntity):
    primary_key_field = "geo_id"


def _l1() -> SQLiteBackend:
    metadata = MetaData()
    _schema().to_sqlalchemy_table(metadata)
    l1 = SQLiteBackend(db_name=f"batch_apply_{uuid.uuid4().hex[:8]}")
    l1.initialize(metadata)
    return l1


def _collection(registry: CollectionRegistry, nats_client: Any = None) -> Any:
    return collection_for_schema(_schema(), entity_class=_Vote)(registry, DefaultCoreConfig(), nats_client)


def _cache(l1: SQLiteBackend, keys: list[tuple[str, str]]) -> None:
    l1.upsert_many(
        _TABLE, [{"state": state, "geo_id": geo_id, "payload": "x"} for state, geo_id in keys], ("state", "geo_id")
    )


def _held(l1: SQLiteBackend) -> int:
    return int(l1.get_connection().execute(f"SELECT count(*) FROM {_TABLE}").fetchone()[0])


class _Counts:
    """how many times each per-row step ran: a key value's text made by the collection (a fence text makes one a key
    value), a table's scans dropped (a row message drops them a row), an L2 probe, an L1 delete of the table."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.value_texts = 0
        self.scan_drops = 0
        self.l2_deletes = 0
        self.l1_deletes = 0
        real_drop = ScanCache.drop_for_table
        real_l2 = BaseCollection.delete_l2_entry
        real_delete = SQLiteBackend.delete_many_by_id

        def key_text(value: Any, *, instant: bool = False) -> str:
            self.value_texts += 1
            return real_key_text(value, instant=instant)

        def drop_for_table(cache: ScanCache, table: str) -> int:
            if table == _TABLE:
                self.scan_drops += 1
            return real_drop(cache, table)

        async def l2_delete(collection: Any, entity_id: Any) -> bool:
            self.l2_deletes += 1
            return await real_l2(collection, entity_id)

        def delete_many_by_id(backend: SQLiteBackend, table: str, *args: Any, **kwargs: Any) -> None:
            if table == _TABLE:
                self.l1_deletes += 1
            real_delete(backend, table, *args, **kwargs)

        # the name every fence text of the collection makes its values by
        monkeypatch.setattr("threetears.core.collections.base.key_text", key_text)
        monkeypatch.setattr(ScanCache, "drop_for_table", drop_for_table)
        monkeypatch.setattr(BaseCollection, "delete_l2_entry", l2_delete)
        monkeypatch.setattr(SQLiteBackend, "delete_many_by_id", delete_many_by_id)


# --- the writer's own settle: a commit's keys leave L1 with no fence text a row -------------------------------------


async def test_settling_a_100k_row_commit_makes_no_fence_text_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a commit's settle (``invalidate_cache_many``, what ``CallerTransaction`` calls for every write it
    joined, AP's and LSF's alike, and the eviction ``save_arrow`` makes before its write) makes a key's fence text a
    row while no read is in flight: 100,000 ``_fence_key`` calls (200,000 value texts) on the old code, none now.
    Every row still leaves L1, in one delete."""
    registry = CollectionRegistry()
    l1 = _l1()
    registry.configure(l1_backend=l1, kv_key_scope="test-principal")
    collection = _collection(registry)
    keys = _keys()
    await asyncio.to_thread(_cache, l1, keys)
    counts = _Counts(monkeypatch)

    await collection.invalidate_cache_many(keys)

    assert counts.value_texts == 0, f"{counts.value_texts} key value texts made, a fence text a row"
    assert counts.l1_deletes == 1, f"{counts.l1_deletes} L1 deletes"
    assert _held(l1) == 0, "a row of the commit was left in L1"


class _Row(BaseEntity):
    primary_key_field = "id"


class _HeldReadCollection(BaseCollection[_Row]):
    """a collection whose store read waits until told: a read in flight across an eviction."""

    def __init__(self, registry: CollectionRegistry) -> None:
        self.release = asyncio.Event()
        self.reading = asyncio.Event()
        super().__init__(registry, DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables=""), None)

    @property
    def table_name(self) -> str:
        return "held_rows"

    @property
    def entity_class(self) -> type[_Row]:
        return _Row

    async def fetch_from_store(self, entity_id: Any) -> dict[str, Any] | None:
        self.reading.set()
        await self.release.wait()
        return {"id": str(entity_id), "payload": "read before the eviction"}

    async def save_to_store(self, data: dict[str, Any], original_timestamp: Any = None, *, conn: Any = None) -> int:
        del data, original_timestamp, conn
        return 1

    async def delete_from_store(self, entity_id: Any) -> None:
        del entity_id

    def serialize(self, data: dict[str, Any]) -> bytes:
        return json.dumps(data, default=str).encode()

    def deserialize(self, data: bytes) -> dict[str, Any]:
        row: dict[str, Any] = json.loads(data)
        return row


def _held_rows_l1() -> SQLiteBackend:
    metadata = MetaData()
    Table(
        "held_rows",
        metadata,
        SaColumn("id", String(64), primary_key=True),
        SaColumn("payload", String(255)),
        SaColumn("date_created", DateTime),
        SaColumn("date_updated", DateTime),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    l1 = SQLiteBackend(db_name=f"held_read_{uuid.uuid4().hex[:8]}")
    l1.initialize(metadata)
    return l1


async def test_a_read_in_flight_is_overtaken_by_a_100k_key_eviction_with_no_fence_text_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a read that began before a commit's eviction of 100,000 keys may cache what it read (the fence must
    still name the read's key), or if naming them made a key's fence text a row: 100,000 ``_fence_key`` calls on the
    old code; now the batch is made in Arrow, and no key's text is made in Python."""
    registry = CollectionRegistry()
    l1 = _held_rows_l1()
    registry.configure(l1_backend=l1, kv_key_scope="test-principal")
    collection = _HeldReadCollection(registry)
    keys = [f"k{n:07d}" for n in range(_ROWS)]
    counts = _Counts(monkeypatch)

    read = asyncio.create_task(collection.get(keys[_ROWS // 2]))
    await collection.reading.wait()
    before = counts.value_texts
    await collection.invalidate_cache_many(keys)
    made = counts.value_texts - before
    collection.release.set()
    await read

    assert made == 0, f"{made} key value texts made for the eviction, a fence text a row"
    assert not collection.exists_in_cache_sync(keys[_ROWS // 2]), "the read cached a row the eviction overtook"


# --- a commit applied by a follower of its table: one eviction, never a row message a row --------------------------


async def test_a_100k_key_broadcast_is_applied_as_one_eviction_with_no_row_message_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a registry holding the table as a collection, with a copy as its only derived cache, applies a peer's
    broadcast of 100,000 rows one row message at a time (100,000 ``_apply_row_message`` calls on the old code: a scan
    drop and an L1 delete a row), leaves a row of it in L1, or counts the advance otherwise than once for every row.
    The broadcast is a few messages (the wire's byte budget): one scan drop and one L1 delete a message."""
    bus = FakeNatsClient()
    sender = CollectionRegistry()
    receiver = CollectionRegistry()
    l1 = _l1()
    receiver.configure(l1_backend=l1, kv_key_scope="test-principal")
    _collection(receiver)
    receiver.follow_generation(_TABLE)
    told: list[int] = []
    receiver.register_derived_cache(
        _TABLE,
        on_row=lambda _message: None,
        on_table_dropped=lambda: None,
        on_partition=lambda _prefix: None,
        on_keys=lambda keys, _epoch: told.append(keys.num_rows),
    )
    counted: list[int] = []
    marks = receiver.generation_marks
    real_hear = type(marks).hear

    def hear(owner: Any, table: str, generation: str, bump_rows: int, *, rows: int = 1) -> None:
        if owner is marks:
            counted.append(rows)
        real_hear(owner, table, generation, bump_rows, rows=rows)

    monkeypatch.setattr(type(marks), "hear", hear)
    keys = _keys()
    await asyncio.to_thread(_cache, l1, keys)
    counts = _Counts(monkeypatch)
    await receiver.start_invalidation_listener(bus)
    try:
        batches = await asyncio.to_thread(invalidation_batches, keys)
        await sender.publish_invalidations(bus, _TABLE, batches, generation="inc:9", bump_rows=_ROWS)
    finally:
        await receiver.stop_invalidation_listener()

    assert counts.scan_drops <= len(batches), f"{counts.scan_drops} scan drops for {len(batches)} messages"
    assert counts.l1_deletes <= len(batches), f"{counts.l1_deletes} L1 deletes for {len(batches)} messages"
    assert counts.value_texts == 0, f"{counts.value_texts} key value texts made, a fence text a row"
    assert sum(told) == _ROWS, "the copy was not told every key once"
    assert sum(counted) == _ROWS, "the advance was not counted once for every row"
    assert _held(l1) == 0, "a row of the broadcast was left in L1"


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the delta files are saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


async def test_a_100k_key_delta_file_is_applied_with_no_call_a_row_where_no_tier_holds_the_table(
    volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the writer's own registry, applying its commit's delta file of 100,000 keys to a table it holds as a
    collection that no L1 or L2 of it holds (an LSF table on a reports pod: the copy is its cache), makes a row
    message, an L2 probe or a fence text a key: 100,000 ``_apply_row_message`` calls on the old code (a scan drop and
    an L2 probe a key; 707,699 of each over the measured load), none now. The copy is still told every key once."""
    registry = CollectionRegistry()
    registry.configure(kv_key_scope="test-principal")
    _collection(registry, FakeNatsClient())
    told: list[int] = []
    registry.register_derived_cache(
        _TABLE,
        on_row=lambda _message: None,
        on_table_dropped=lambda: None,
        on_partition=lambda _prefix: None,
        on_keys=lambda keys, _epoch: told.append(keys.num_rows),
    )
    keys = _keys()
    rows = pa.table(
        {
            "state": pa.array([state for state, _ in keys], pa.string()),
            "geo_id": pa.array([geo_id for _, geo_id in keys], pa.string()),
            "payload": pa.array(["x"] * _ROWS, pa.string()),
        }
    )
    delta = TableDelta(
        name=_TABLE,
        types={"state": pa.string(), "geo_id": pa.string(), "payload": pa.string()},
        key=("state", "geo_id"),
    )
    delta.arrow(rows, ["state", "geo_id", "payload"])
    name = await asyncio.to_thread(write_delta_file, volume, delta, "w1")
    prefixes = [{"state": f"S{n:02d}"} for n in range(50)]
    counts = _Counts(monkeypatch)

    await registry.apply_epoch_change(
        EpochChange(table=_TABLE, token="inc:9", whole_table=True, prefixes=prefixes, delta_file=name)
    )

    # the load's reach drops the table's scans once, and applying its keys once more
    assert counts.scan_drops <= 2, f"{counts.scan_drops} scan drops, one a key"
    assert counts.l2_deletes == 0, f"{counts.l2_deletes} L2 probes made, one a key"
    assert counts.value_texts == 0, f"{counts.value_texts} key value texts made, one a key"
    assert sum(told) == _ROWS, "the copy was not told every key once"
