"""Tests for BaseCollection three-tier caching."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table

from threetears.core.backends.sql import SqlL3Backend
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections.base import BaseCollection
from threetears.core.collections.flush import WriteBuffer
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.core.exceptions import ConcurrentModificationError, L2WriteRefusedError
from threetears.nats.errors import KvError
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_KEEP

from packages.core.tests.optional_support import present


#: the principal scope every registry in this module wires. its VALUE is irrelevant here --
#: what matters is that one exists, since ``l2_key`` refuses to build a key without one.
_TEST_SCOPE = "test-principal"


def _make_metadata() -> MetaData:
    metadata = MetaData()
    Table(
        "test_entities",
        metadata,
        Column("id", String(255), primary_key=True),
        Column("name", String(255)),
        Column("score", Integer),
        Column("date_created", DateTime),
        Column("date_updated", DateTime),
        info={L1_EVICTION_INFO: TEST_L1_KEEP},
    )
    return metadata


class StubEntity(BaseEntity):
    primary_key_field = "id"


class StubCollection(BaseCollection[StubEntity]):
    """Concrete collection for testing."""

    def __init__(
        self,
        registry: CollectionRegistry,
        config: DefaultCoreConfig,
        nats_client: AsyncMock | None = None,
        write_buffer: WriteBuffer | None = None,
        l3_rows: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._l3_rows = l3_rows if l3_rows is not None else {}
        super().__init__(registry, config, nats_client, write_buffer)

    @property
    def table_name(self) -> str:
        return "test_entities"

    @property
    def entity_class(self) -> type[StubEntity]:
        return StubEntity

    async def fetch_from_store(self, entity_id: object) -> dict[str, Any] | None:
        return self._l3_rows.get(str(entity_id))

    async def save_to_store(
        self, data: dict[str, Any], original_timestamp: datetime | None = None, *, conn: Any = None
    ) -> int:
        pk = data.get("id")
        if original_timestamp is not None:
            existing = self._l3_rows.get(str(pk))
            if existing and existing.get("date_updated") != original_timestamp:
                return 0  # Optimistic lock failure
        self._l3_rows[str(pk)] = dict(data)
        return 1

    async def delete_from_store(self, entity_id: object) -> None:
        self._l3_rows.pop(str(entity_id), None)

    def serialize(self, data: dict[str, Any]) -> bytes:
        return json.dumps(data, default=str).encode()

    def deserialize(self, data: bytes) -> dict[str, Any]:
        decoded: dict[str, Any] = json.loads(data)
        return decoded


async def _propagated(check: Callable[[], bool], *, what: str) -> None:
    """wait for a setter's fire-and-forget propagation to show, looking every 5 ms for at most 5 s.

    :param check: whether the propagation has landed
    :ptype check: Callable[[], bool]
    :param what: the propagation, for the failure message
    :ptype what: str
    :return: None
    :rtype: None
    """
    deadline = asyncio.get_running_loop().time() + 5.0
    while not check():
        assert asyncio.get_running_loop().time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.005)


def _make_nats_mock() -> AsyncMock:
    """Create a typed-wrapper NATS client mock with in-memory KV bucket.

    matches :class:`threetears.nats.NatsClient` /
    :class:`threetears.nats.NatsKvBucket` shapes: ``kv_bucket`` is
    awaited and returns a bucket whose ``get`` / ``put`` / ``delete``
    are kw-only. ``store`` is hung off the client for assertion
    convenience.
    """
    store: dict[str, bytes] = {}
    # each key's latest revision, a deletion's included, so a seed fenced on it behaves as on the
    # real bucket: ``update`` lands only while the key's history is what the reader saw.
    latest: dict[str, int] = {}
    sequence = [0]

    def _advance(key: str) -> int:
        sequence[0] += 1
        latest[key] = sequence[0]
        return sequence[0]

    async def _get(*, key: str) -> bytes | None:
        return store.get(key)

    async def _get_latest(*, key: str) -> tuple[bytes | None, int]:
        return (store.get(key), latest.get(key, 0))

    async def _put(*, key: str, value: bytes) -> int:
        store[key] = value
        return _advance(key)

    async def _update(*, key: str, value: bytes, revision: int) -> int | None:
        if latest.get(key, 0) != revision:
            return None
        store[key] = value
        return _advance(key)

    async def _delete(*, key: str, revision: int | None = None) -> bool:  # noqa: ARG001
        existed = key in store
        store.pop(key, None)
        _advance(key)
        return existed or revision is None

    bucket = AsyncMock()
    bucket.get = AsyncMock(side_effect=_get)
    bucket.get_latest = AsyncMock(side_effect=_get_latest)
    bucket.put = AsyncMock(side_effect=_put)
    bucket.update = AsyncMock(side_effect=_update)
    bucket.delete = AsyncMock(side_effect=_delete)

    nats = AsyncMock()
    nats.kv_bucket = AsyncMock(return_value=bucket)
    nats.publish = AsyncMock()
    nats.subscribe_typed = AsyncMock()
    nats.store = store  # expose for assertions
    nats.bucket = bucket  # expose for assertions
    return nats


@pytest.fixture()
def l1_backend() -> Iterator[SQLiteBackend]:
    b = SQLiteBackend(db_name=f"test_coll_{uuid.uuid4().hex[:8]}")
    b.initialize(_make_metadata())
    yield b
    from threetears.core.testing.bridge import drain_and_shutdown_bridge

    drain_and_shutdown_bridge()
    b.reset()


@pytest.fixture()
def registry(l1_backend: SQLiteBackend) -> CollectionRegistry:
    reg = CollectionRegistry()
    # every L2 key is ``{scope}.{table}.{body}``; a registry with no scope refuses to key
    # anything at all, so even the L1-only fixtures carry one.
    reg.configure(l1_backend=l1_backend, kv_key_scope=_TEST_SCOPE)
    return reg


@pytest.fixture()
def config_always() -> DefaultCoreConfig:
    return DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")


@pytest.fixture()
def config_deferred() -> DefaultCoreConfig:
    return DefaultCoreConfig(
        collection_flush="ON_CHECKPOINT",
        collection_flush_tables="test_entities",
    )


class TestThreeTierGet:
    """Tests for BaseCollection.get() three-tier read."""

    @pytest.mark.asyncio
    async def test_l1_hit(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """L1 hit returns entity without touching L2/L3."""
        nats = _make_nats_mock()
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 100}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        # Pre-populate L1
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 100})

        entity = await coll.get("e1")

        assert entity is not None
        assert entity.name == "Alice"
        # L2 should NOT have been called (L1 hit)
        nats.bucket.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_l1_miss_l2_hit(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """L1 miss, L2 hit promotes to L1 and returns entity."""
        nats = _make_nats_mock()
        l2_data = {"id": "e2", "name": "Bob", "score": 50}
        coll = StubCollection(registry, config_always, nats_client=nats)
        nats.store[f"{_TEST_SCOPE}.test_entities.e2"] = coll.encode_l2_entry(l2_data)

        entity = await coll.get("e2")

        assert entity is not None
        assert entity.name == "Bob"
        # Should be promoted to L1
        l1_row = coll.get_row_sync("e2")
        assert l1_row is not None
        assert l1_row["name"] == "Bob"

    @pytest.mark.asyncio
    async def test_l1_l2_miss_l3_hit(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """L1+L2 miss, L3 hit promotes to both caches."""
        nats = _make_nats_mock()
        l3_rows = {"e3": {"id": "e3", "name": "Carol", "score": 75}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        entity = await coll.get("e3")

        assert entity is not None
        assert entity.name == "Carol"
        # Promoted to L1
        l1_row = coll.get_row_sync("e3")
        assert l1_row is not None
        # Promoted to L2
        assert f"{_TEST_SCOPE}.test_entities.e3" in nats.store

    @pytest.mark.asyncio
    async def test_all_miss_returns_none(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """All tiers miss returns None."""
        nats = _make_nats_mock()
        coll = StubCollection(registry, config_always, nats_client=nats)

        entity = await coll.get("nonexistent")

        assert entity is None


class TestSaveEntity:
    """Tests for BaseCollection.save_entity()."""

    @pytest.mark.asyncio
    async def test_immediate_save(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """Immediate save writes to L3 first, then caches."""
        nats = _make_nats_mock()
        l3_rows: dict[str, dict[str, Any]] = {}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        entity = coll.create({"id": "e1", "name": "Alice", "score": 10})
        await coll.save_entity(entity)

        # Written to postgres
        assert "e1" in l3_rows
        assert l3_rows["e1"]["name"] == "Alice"
        # Written to L1
        l1_row = coll.get_row_sync("e1")
        assert l1_row is not None
        # Written to L2
        assert f"{_TEST_SCOPE}.test_entities.e1" in nats.store
        # Entity is clean
        assert entity.is_dirty is False
        assert entity.is_new is False

    @pytest.mark.asyncio
    async def test_deferred_save(self, registry: CollectionRegistry, config_deferred: DefaultCoreConfig) -> None:
        """Deferred save writes L1+L2+buffer, skips L3."""
        nats = _make_nats_mock()
        buf = WriteBuffer()
        l3_rows: dict[str, dict[str, Any]] = {}
        coll = StubCollection(registry, config_deferred, nats_client=nats, write_buffer=buf, l3_rows=l3_rows)

        entity = coll.create({"id": "e1", "name": "Alice", "score": 10})
        await coll.save_entity(entity)

        # NOT written to postgres
        assert "e1" not in l3_rows
        # Written to L1
        l1_row = coll.get_row_sync("e1")
        assert l1_row is not None
        # Written to L2
        assert f"{_TEST_SCOPE}.test_entities.e1" in nats.store
        # In write buffer
        assert buf.pending_count() == 1
        # Entity is clean
        assert entity.is_dirty is False

    @pytest.mark.asyncio
    async def test_optimistic_lock_failure(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """Optimistic lock failure raises ConcurrentModificationError."""
        nats = _make_nats_mock()
        ts_old = datetime(2025, 1, 1, tzinfo=UTC)
        ts_new = datetime(2025, 6, 1, tzinfo=UTC)
        l3_rows = {
            "e1": {
                "id": "e1",
                "name": "Alice",
                "score": 10,
                "date_updated": ts_new,
            }
        }
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        # Load entity with old timestamp
        coll.write_to_cache_sync(
            {"id": "e1", "name": "Alice", "score": 10, "date_updated": ts_old},
        )
        entity = await coll.get("e1")
        assert entity is not None
        entity.original_date_updated = ts_old

        entity.name = "Alice Updated"

        with pytest.raises(ConcurrentModificationError):
            await coll.save_entity(entity)


class TestReloadEntity:
    """Tests for BaseCollection.reload_entity()."""

    @pytest.mark.asyncio
    async def test_reload_from_l3(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """Reload fetches from L3 and updates caches."""
        nats = _make_nats_mock()
        l3_rows = {"e1": {"id": "e1", "name": "Original", "score": 10}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        entity = coll.create({"id": "e1", "name": "Original", "score": 10})
        await coll.save_entity(entity)

        # Modify in postgres directly
        l3_rows["e1"]["name"] = "Updated"

        await coll.reload_entity(entity)

        assert entity.name == "Updated"
        # L1 should be updated
        l1_row = coll.get_row_sync("e1")
        assert l1_row is not None
        assert l1_row["name"] == "Updated"

    @pytest.mark.asyncio
    async def test_reload_entity_not_found(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """Reload raises ValueError if entity not in L3."""
        coll = StubCollection(registry, config_always)

        entity = coll.create({"id": "missing", "name": "Ghost", "score": 0})

        with pytest.raises(ValueError, match="not found in storage"):
            await coll.reload_entity(entity)


class TestDelete:
    """Tests for BaseCollection.delete()."""

    @pytest.mark.asyncio
    async def test_delete_from_all_tiers(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """Delete removes from all tiers."""
        nats = _make_nats_mock()
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 10}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        # Populate all tiers
        entity = await coll.get("e1")
        assert entity is not None

        result = await coll.delete("e1")

        assert result is True
        # Removed from L3
        assert "e1" not in l3_rows
        # Removed from L1
        assert coll.get_row_sync("e1") is None
        # Removed from L2
        assert f"{_TEST_SCOPE}.test_entities.e1" not in nats.store


class TestCreate:
    """Tests for BaseCollection.create()."""

    @pytest.mark.asyncio
    async def test_create_returns_new_entity(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """Create returns a new entity with is_new=True."""
        coll = StubCollection(registry, config_always)

        entity = coll.create({"id": "new1", "name": "New Entity", "score": 0})

        assert entity.is_new is True
        assert entity.is_dirty is True
        assert entity.id == "new1"
        assert entity.name == "New Entity"


class TestFieldAccessors:
    """Tests for sync field accessors."""

    def test_get_field_sync(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        coll = StubCollection(registry, config_always)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        result = coll.get_field_sync("e1", "name")

        assert result == "Alice"

    def test_get_field_sync_missing_entity(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        from threetears.core.cache import MISSING

        coll = StubCollection(registry, config_always)

        result = coll.get_field_sync("nonexistent", "name")

        assert result is MISSING

    def test_set_field_sync(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        coll = StubCollection(registry, config_always)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        result = coll.set_field_sync("e1", "name", "Bob")

        assert result is True
        row = present(coll.get_row_sync("e1"))
        assert row["name"] == "Bob"

    def test_set_field_sync_missing_entity(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        coll = StubCollection(registry, config_always)

        result = coll.set_field_sync("nonexistent", "name", "Bob")

        assert result is False

    def test_get_row_sync(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        coll = StubCollection(registry, config_always)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        row = coll.get_row_sync("e1")

        assert row is not None
        assert row["name"] == "Alice"
        assert row["score"] == 42

    def test_get_row_sync_missing(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        coll = StubCollection(registry, config_always)

        row = coll.get_row_sync("nonexistent")

        assert row is None

    def test_write_to_cache_sync(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        coll = StubCollection(registry, config_always)

        result = coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        assert result is True
        row = coll.get_row_sync("e1")
        assert row is not None
        assert row["name"] == "Alice"

    def test_exists_in_cache_sync(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        coll = StubCollection(registry, config_always)

        assert coll.exists_in_cache_sync("e1") is False

        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        assert coll.exists_in_cache_sync("e1") is True


class TestNoL1Backend:
    """Tests for collection without L1 backend configured."""

    @pytest.fixture()
    def no_l1_registry(self) -> CollectionRegistry:
        return CollectionRegistry()

    @pytest.mark.asyncio
    async def test_get_from_l3_without_l1(
        self, no_l1_registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """Can still read from L3 when L1 is None."""
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 10}}
        coll = StubCollection(no_l1_registry, config_always, l3_rows=l3_rows)

        entity = await coll.get("e1")

        assert entity is not None
        assert entity.name == "Alice"

    def test_field_accessors_return_missing_without_l1(
        self, no_l1_registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        from threetears.core.cache import MISSING

        coll = StubCollection(no_l1_registry, config_always)

        assert coll.get_field_sync("e1", "name") is MISSING
        assert coll.set_field_sync("e1", "name", "x") is False
        assert coll.get_row_sync("e1") is None
        assert coll.write_to_cache_sync({"id": "e1"}) is False
        assert coll.exists_in_cache_sync("e1") is False


class TestSubscriptGetterPullThrough:
    """Tests for __getitem__ transparent three-tier pull-through."""

    @pytest.mark.asyncio
    async def test_getitem_entity_l1_hit(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """collection[id] returns entity from L1 without touching L2/L3."""
        nats = _make_nats_mock()
        coll = StubCollection(registry, config_always, nats_client=nats)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        entity = coll["e1"]

        assert entity.name == "Alice"
        assert entity.score == 42
        nats.bucket.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_getitem_field_l1_hit(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """collection[id, field] returns field value from L1."""
        coll = StubCollection(registry, config_always)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        assert coll["e1", "name"] == "Alice"
        assert coll["e1", "score"] == 42

    def test_getitem_entity_pulls_through_l3(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """collection[id] transparently pulls through L3 on L1 miss."""
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 100}}
        coll = StubCollection(registry, config_always, l3_rows=l3_rows)

        entity = coll["e1"]

        assert entity.name == "Alice"
        # Should now be in L1
        l1_row = coll.get_row_sync("e1")
        assert l1_row is not None
        assert l1_row["name"] == "Alice"

    def test_getitem_field_pulls_through_l3(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """collection[id, field] transparently pulls through L3 on L1 miss."""
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 100}}
        coll = StubCollection(registry, config_always, l3_rows=l3_rows)

        assert coll["e1", "name"] == "Alice"

    def test_getitem_pulls_through_l2(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """collection[id] pulls through L2 on L1 miss."""
        nats = _make_nats_mock()
        l2_data = {"id": "e1", "name": "Bob", "score": 50}
        coll = StubCollection(registry, config_always, nats_client=nats)
        nats.store[f"{_TEST_SCOPE}.test_entities.e1"] = coll.encode_l2_entry(l2_data)

        entity = coll["e1"]

        assert entity.name == "Bob"
        # Promoted to L1
        l1_row = coll.get_row_sync("e1")
        assert l1_row is not None

    def test_getitem_raises_keyerror_for_missing(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """collection[id] raises KeyError if entity doesn't exist anywhere."""
        coll = StubCollection(registry, config_always)

        with pytest.raises(KeyError, match="entity not found"):
            _ = coll["nonexistent"]

    def test_getitem_field_raises_keyerror_for_missing_entity(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """collection[id, field] raises KeyError if entity doesn't exist."""
        coll = StubCollection(registry, config_always)

        with pytest.raises(KeyError, match="entity not found"):
            _ = coll["nonexistent", "name"]

    def test_getitem_field_raises_keyerror_for_missing_field(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """collection[id, field] raises KeyError if field doesn't exist on entity."""
        l3_rows = {"e1": {"id": "e1", "name": "Alice"}}
        coll = StubCollection(registry, config_always, l3_rows=l3_rows)

        with pytest.raises(KeyError, match="field not found"):
            _ = coll["e1", "nonexistent_field"]

    def test_contains_checks_l1_only(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """'in' operator checks L1 only, does not pull through."""
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 10}}
        coll = StubCollection(registry, config_always, l3_rows=l3_rows)

        # In L3 but not L1
        assert "e1" not in coll

        # After pull-through, it's in L1
        _ = coll["e1"]
        assert "e1" in coll


class TestSubscriptSetterPropagation:
    """Tests for __setitem__ three-tier write propagation."""

    @pytest.mark.asyncio
    async def test_field_setter_updates_l1(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """collection[id, field] = value updates L1 immediately."""
        coll = StubCollection(registry, config_always)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        coll["e1", "name"] = "Bob"

        row = present(coll.get_row_sync("e1"))
        assert row["name"] == "Bob"

    @pytest.mark.asyncio
    async def test_field_setter_propagates_to_l2(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """collection[id, field] = value propagates to L2 non-blocking."""
        nats = _make_nats_mock()
        coll = StubCollection(registry, config_always, nats_client=nats)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        coll["e1", "name"] = "Bob"

        # the fire-and-forget task writes L2 in the background
        await _propagated(
            lambda: (
                f"{_TEST_SCOPE}.test_entities.e1" in nats.store
                and present(coll.decode_l2_entry(nats.store[f"{_TEST_SCOPE}.test_entities.e1"]))["name"] == "Bob"
            ),
            what="the setter's L2 write",
        )

        assert f"{_TEST_SCOPE}.test_entities.e1" in nats.store
        l2_data = present(coll.decode_l2_entry(nats.store[f"{_TEST_SCOPE}.test_entities.e1"]))
        assert l2_data["name"] == "Bob"

    @pytest.mark.asyncio
    async def test_field_setter_immediate_l3_write(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """With ALWAYS strategy, setter propagates to L3 non-blocking."""
        nats = _make_nats_mock()
        l3_rows: dict[str, dict[str, Any]] = {}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        coll["e1", "name"] = "Bob"

        await _propagated(lambda: "e1" in l3_rows, what="the setter's L3 write")

        assert "e1" in l3_rows
        assert l3_rows["e1"]["name"] == "Bob"

    @pytest.mark.asyncio
    async def test_a_field_written_on_a_worker_that_never_read_the_row_reaches_l3(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """Production (metallm, 2026-12-02): a room's ``date_updated`` stayed four hours behind its last turn.
        Each turn ran on whichever of four workers held the socket, and a worker whose L1 lacked the row
        dropped the field write without a word. The row is fetched as a read fetches it, then written."""
        nats = _make_nats_mock()
        l3_rows: dict[str, dict[str, Any]] = {"e1": {"id": "e1", "name": "Alice", "score": 42}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)
        assert coll.get_row_sync("e1") is None, "this worker never read the row"

        coll["e1", "name"] = "Bob"

        await _propagated(lambda: l3_rows["e1"]["name"] == "Bob", what="the cold worker's L3 write")
        assert l3_rows["e1"]["score"] == 42, "the rest of the row is kept"
        assert coll["e1", "name"] == "Bob"

    def test_a_field_written_to_a_row_no_tier_holds_raises_as_a_read_does(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        coll = StubCollection(registry, config_always, nats_client=_make_nats_mock(), l3_rows={})

        with pytest.raises(KeyError):
            coll["nobody", "name"] = "Bob"

    @pytest.mark.asyncio
    async def test_field_setter_deferred_l3_write(
        self, registry: CollectionRegistry, config_deferred: DefaultCoreConfig
    ) -> None:
        """With deferred strategy, setter buffers for L3 instead of writing immediately."""
        nats = _make_nats_mock()
        buf = WriteBuffer()
        l3_rows: dict[str, dict[str, Any]] = {}
        coll = StubCollection(registry, config_deferred, nats_client=nats, write_buffer=buf, l3_rows=l3_rows)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        coll["e1", "name"] = "Bob"

        # the background task's work is done once L2 holds the value and the buffer holds the write
        await _propagated(
            lambda: (
                f"{_TEST_SCOPE}.test_entities.e1" in nats.store
                and present(coll.decode_l2_entry(nats.store[f"{_TEST_SCOPE}.test_entities.e1"]))["name"] == "Bob"
                and buf.pending_count() == 1
            ),
            what="the setter's L2 write and buffered L3 write",
        )

        # NOT in L3
        assert "e1" not in l3_rows
        # But IS in L2
        assert f"{_TEST_SCOPE}.test_entities.e1" in nats.store
        # And IS in write buffer
        assert buf.pending_count() == 1

    @pytest.mark.asyncio
    async def test_dict_setter_propagates(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """collection[id] = data_dict propagates to L1, L2, and L3."""
        nats = _make_nats_mock()
        l3_rows: dict[str, dict[str, Any]] = {}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        coll["e1"] = {"id": "e1", "name": "Alice", "score": 99}

        await _propagated(
            lambda: f"{_TEST_SCOPE}.test_entities.e1" in nats.store and "e1" in l3_rows,
            what="the setter's L2 and L3 writes",
        )

        # L1
        row = coll.get_row_sync("e1")
        assert row is not None
        assert row["name"] == "Alice"
        # L2
        assert f"{_TEST_SCOPE}.test_entities.e1" in nats.store
        # L3
        assert "e1" in l3_rows
        assert l3_rows["e1"]["name"] == "Alice"

    @pytest.mark.asyncio
    async def test_setter_updates_date_updated(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """Setter sets date_updated on the propagated data."""
        nats = _make_nats_mock()
        l3_rows: dict[str, dict[str, Any]] = {}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)
        coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 42})

        before = datetime.now(UTC)
        coll["e1", "name"] = "Bob"
        await _propagated(lambda: "e1" in l3_rows, what="the setter's L3 write")

        assert "e1" in l3_rows
        du = l3_rows["e1"].get("date_updated")
        assert du is not None
        # date_updated should be close to now
        assert du >= before

    def test_setter_rejects_non_dict(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """collection[id] = non_dict raises TypeError."""
        coll = StubCollection(registry, config_always)

        with pytest.raises(TypeError, match="requires a dict"):
            coll["e1"] = "not a dict"


class TestMultiPodSimulation:
    """Simulate two pods sharing L2 (NATS KV) + L3, with separate L1 caches."""

    def _make_pod(
        self,
        nats: AsyncMock,
        l3_rows: dict[str, dict[str, Any]],
        config: DefaultCoreConfig,
        write_buffer: WriteBuffer | None = None,
    ) -> StubCollection:
        """Create a collection representing one pod (own L1, shared L2+L3)."""
        l1 = SQLiteBackend(db_name=f"test_pod_{uuid.uuid4().hex[:8]}")
        l1.initialize(_make_metadata())
        reg = CollectionRegistry()
        # ONE scope across both pods: these are replicas of a single principal, which is
        # exactly the case where the shared L2 key is the point.
        reg.configure(l1_backend=l1, kv_key_scope=_TEST_SCOPE)
        return StubCollection(reg, config, nats_client=nats, write_buffer=write_buffer, l3_rows=l3_rows)

    @pytest.mark.asyncio
    async def test_write_on_pod_a_visible_on_pod_b_via_l2(self, config_always: DefaultCoreConfig) -> None:
        """Data written on pod A is visible on pod B through shared L2."""
        nats = _make_nats_mock()
        l3_rows: dict[str, dict[str, Any]] = {}
        pod_a = self._make_pod(nats, l3_rows, config_always)
        pod_b = self._make_pod(nats, l3_rows, config_always)

        # Pod A creates and saves entity
        entity = pod_a.create({"id": "e1", "name": "Alice", "score": 42})
        await pod_a.save_entity(entity)

        # Pod B reads — should hit L2 (shared NATS KV)
        entity_b = await pod_b.get("e1")
        assert entity_b is not None
        assert entity_b.name == "Alice"

    @pytest.mark.asyncio
    async def test_stale_l1_on_pod_b_after_pod_a_update(self, config_always: DefaultCoreConfig) -> None:
        """Pod B's L1 cache becomes stale after pod A updates via setter.

        This demonstrates the cache coherence gap that signaling will fix.
        """
        nats = _make_nats_mock()
        l3_rows: dict[str, dict[str, Any]] = {}
        pod_a = self._make_pod(nats, l3_rows, config_always)
        pod_b = self._make_pod(nats, l3_rows, config_always)

        # Both pods load the same entity
        l3_rows["e1"] = {"id": "e1", "name": "Alice", "score": 42}
        await pod_a.ensure("e1")
        await pod_b.ensure("e1")

        # Pod A updates via setter
        pod_a["e1", "name"] = "Bob"
        await _propagated(
            lambda: (
                f"{_TEST_SCOPE}.test_entities.e1" in nats.store
                and present(pod_a.decode_l2_entry(nats.store[f"{_TEST_SCOPE}.test_entities.e1"]))["name"] == "Bob"
            ),
            what="pod A's L2 write",
        )

        # Pod B's L1 is stale (still "Alice")
        stale_name = pod_b.get_field_sync("e1", "name")
        assert stale_name == "Alice"

        # But L2 has the update (shared NATS KV)
        l2_raw = nats.store.get(f"{_TEST_SCOPE}.test_entities.e1")
        assert l2_raw is not None
        l2_data = present(pod_a.decode_l2_entry(l2_raw))
        assert l2_data["name"] == "Bob"

        # Pod B invalidating its L1 and re-reading picks up the change
        await pod_b.invalidate_cache("e1")
        entity_b = await pod_b.get("e1")
        assert entity_b is not None
        assert entity_b.name == "Bob"

    @pytest.mark.asyncio
    async def test_setter_propagation_reaches_l3(self, config_always: DefaultCoreConfig) -> None:
        """Setter with ALWAYS strategy writes through to shared L3."""
        nats = _make_nats_mock()
        l3_rows: dict[str, dict[str, Any]] = {}
        pod_a = self._make_pod(nats, l3_rows, config_always)
        pod_b = self._make_pod(nats, l3_rows, config_always)

        # Seed data
        l3_rows["e1"] = {"id": "e1", "name": "Alice", "score": 42}
        await pod_a.ensure("e1")

        # Pod A updates via setter
        pod_a["e1", "name"] = "Updated"
        await _propagated(lambda: l3_rows["e1"]["name"] == "Updated", what="pod A's L3 write")

        # L3 (shared postgres) has the update
        assert l3_rows["e1"]["name"] == "Updated"

        # Pod B can see it via L3 even after its caches are cleared
        await pod_b.invalidate_cache("e1")
        entity_b = await pod_b.get("e1")
        assert entity_b is not None
        assert entity_b.name == "Updated"

    @pytest.mark.asyncio
    async def test_setter_deferred_does_not_reach_l3(self, config_deferred: DefaultCoreConfig) -> None:
        """Setter with deferred strategy buffers but doesn't write L3."""
        nats = _make_nats_mock()
        buf = WriteBuffer()
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 42}}
        pod_a = self._make_pod(nats, l3_rows, config_deferred, write_buffer=buf)
        await pod_a.ensure("e1")

        pod_a["e1", "name"] = "Deferred"
        # the background task's work is done once L2 holds the value and the buffer holds the write
        await _propagated(
            lambda: (
                f"{_TEST_SCOPE}.test_entities.e1" in nats.store
                and present(pod_a.decode_l2_entry(nats.store[f"{_TEST_SCOPE}.test_entities.e1"]))["name"] == "Deferred"
                and buf.pending_count() == 1
            ),
            what="pod A's L2 write and buffered L3 write",
        )

        # L3 still has old value
        assert l3_rows["e1"]["name"] == "Alice"
        # L2 has new value
        l2_data = present(pod_a.decode_l2_entry(nats.store[f"{_TEST_SCOPE}.test_entities.e1"]))
        assert l2_data["name"] == "Deferred"
        # Write buffer has pending entry
        assert buf.pending_count() == 1


class TestInvalidateCache:
    """Tests for BaseCollection.invalidate_cache()."""

    @pytest.mark.asyncio
    async def test_invalidate_removes_l1_and_l2(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        nats = _make_nats_mock()
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 10}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        # Populate caches
        await coll.get("e1")
        assert coll.get_row_sync("e1") is not None
        assert f"{_TEST_SCOPE}.test_entities.e1" in nats.store

        await coll.invalidate_cache("e1")

        assert coll.get_row_sync("e1") is None
        assert f"{_TEST_SCOPE}.test_entities.e1" not in nats.store


class _RawPool:
    """a raw asyncpg-shaped pool reduced to one attribute the wrapper does not define.

    :class:`SqlL3Backend` forwards every attribute it lacks to the pool it wraps -- the raw-SQL
    escape hatch -- so reading ``copy_records_to_table`` through the wrapper names the pool it wraps.
    """

    def __init__(self) -> None:
        self.copy_records_to_table = object()

    async def fetch(
        self, query: str, *params: Any, namespace: str | None = None, customer_scope: UUID | None = None
    ) -> list[dict[str, Any]]:
        raise AssertionError("the pool-identity tests run no SQL")

    async def fetchrow(
        self, query: str, *params: Any, namespace: str | None = None, customer_scope: UUID | None = None
    ) -> dict[str, Any] | None:
        raise AssertionError("the pool-identity tests run no SQL")

    async def fetchval(
        self, query: str, *params: Any, namespace: str | None = None, customer_scope: UUID | None = None
    ) -> Any:
        raise AssertionError("the pool-identity tests run no SQL")

    async def execute(self, query: str, *params: Any, namespace: str | None = None) -> str:
        raise AssertionError("the pool-identity tests run no SQL")

    async def execute_batch(
        self, queries: list[dict[str, Any]], *, namespace: str | None = None, transaction: bool = True
    ) -> list[Any]:
        raise AssertionError("the pool-identity tests run no SQL")

    def acquire(self) -> Any:
        raise AssertionError("the pool-identity tests run no SQL")

    def transaction(self, namespace: str | None = None) -> Any:
        raise AssertionError("the pool-identity tests run no SQL")


class TestL3PoolAccessor:
    """verify the public ``l3_pool`` attribute exposes the pool the
    registry handed the collection at construction time.

    the hub's ad-hoc-SQL extension seam depends on this identity
    relation: if it drifts, hub code that relies on
    ``self.l3_pool.fetch(...)`` sees a different pool than the one the
    collection uses internally, which silently breaks transactions and
    connection-lifetime assumptions.

    L3B-03 introduced a deliberate normalization: the registry wraps a raw
    asyncpg-shaped pool in a :class:`SqlL3Backend` (so the collection CRUD
    lifecycle can route through the structured ``DurableStore`` ops). The
    wrapper is **identity-stable** (the registry resolves the SAME wrapper
    object every time) and **delegates** ``fetch``/``fetchrow``/``execute``/
    ``acquire``/``transaction`` straight to the wrapped pool — so the hub's
    raw-SQL seam and connection-lifetime contract are preserved. A pool that
    already satisfies ``DurableStore`` passes through un-wrapped.
    """

    def test_l3_pool_returns_registry_pool_by_default(self, config_always: DefaultCoreConfig) -> None:
        """collection.l3_pool is the SAME backend the registry resolves, wrapping the configured pool."""
        sentinel_pool = _RawPool()
        reg = CollectionRegistry()
        reg.configure(l3_pool=sentinel_pool)
        coll = StubCollection(reg, config_always)
        # identity-stable: the collection sees the exact backend the registry resolves
        assert coll.l3_pool is reg.get_l3_pool("test_entities")
        # the raw pool the collection hands the hub's ad-hoc-SQL seam is the configured one:
        # the wrapper forwards what it does not define to it
        assert isinstance(coll.l3_pool, SqlL3Backend)
        assert coll.l3_pool.copy_records_to_table is sentinel_pool.copy_records_to_table

    def test_l3_pool_respects_per_collection_override(self, config_always: DefaultCoreConfig) -> None:
        """per-collection pool override wins over the registry default."""
        default_pool = _RawPool()
        override_pool = _RawPool()
        reg = CollectionRegistry()
        reg.configure(l3_pool=default_pool)
        # override must be registered BEFORE BaseCollection.__init__ reads it;
        # the collection's auto-register call happens last so we pre-stage
        # the override on the registry by hand.
        reg.bind_table("test_entities", l3_pool=override_pool)
        coll = StubCollection(reg, config_always)
        assert isinstance(coll.l3_pool, SqlL3Backend)
        assert coll.l3_pool.copy_records_to_table is override_pool.copy_records_to_table

    def test_l3_pool_none_when_registry_has_no_pool(self, config_always: DefaultCoreConfig) -> None:
        """collection.l3_pool is None when the registry has no pool.

        callers MUST guard with ``if self.l3_pool is not None`` — this
        test pins that contract so the absent-pool case does not
        silently regress to a misleading truthy value.
        """
        reg = CollectionRegistry()
        coll = StubCollection(reg, config_always)
        assert coll.l3_pool is None


# ---------------------------------------------------------------------------
# IMPROVEMENT 1 — l2_key is grammar-safe by default
# ---------------------------------------------------------------------------


class CompositeStubEntity(BaseEntity):
    primary_key_field = "a"


class CompositeStubCollection(BaseCollection[CompositeStubEntity]):
    """composite-pk concrete collection, for l2_key shape tests."""

    primary_key_column = ("a", "b")

    @property
    def table_name(self) -> str:
        return "test_entities"

    @property
    def entity_class(self) -> type[CompositeStubEntity]:
        return CompositeStubEntity

    async def fetch_from_store(self, entity_id: object) -> dict[str, Any] | None:  # pragma: no cover - unused
        return None

    async def save_to_store(
        self, data: dict[str, Any], original_timestamp: datetime | None = None, *, conn: Any = None
    ) -> int:  # pragma: no cover
        return 1

    async def delete_from_store(self, entity_id: object) -> None:  # pragma: no cover - unused
        return None

    def serialize(self, data: dict[str, Any]) -> bytes:
        return json.dumps(data, default=str).encode()

    def deserialize(self, data: bytes) -> dict[str, Any]:
        decoded: dict[str, Any] = json.loads(data)
        return decoded


_HEX = set("0123456789abcdef")


class TestL2KeyGrammarSafe:
    """l2_key keeps grammar-safe pks readable and hashes out-of-grammar ones.

    Every key carries the registry's principal scope as its leading segment
    (``{scope}.{table}.{body}``); the scope itself is exercised in
    ``test_l2_key_scoping.py``, and appears here only because it is part of the key
    these assertions read.
    """

    def test_safe_single_pk_unchanged(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """a grammar-safe single pk keeps its readable key."""
        coll = StubCollection(registry, config_always)
        assert coll.l2_key("e1") == f"{_TEST_SCOPE}.test_entities.e1"
        # uuid-shaped pk (dashes are in-grammar) stays readable too.
        uid = "550e8400-e29b-41d4-a716-446655440000"
        assert coll.l2_key(uid) == f"{_TEST_SCOPE}.test_entities.{uid}"

    def test_safe_composite_pk_unchanged(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """a grammar-safe composite pk keeps the readable underscore-joined body."""
        coll = CompositeStubCollection(registry, config_always)
        assert coll.l2_key(("scope1", "grp7")) == f"{_TEST_SCOPE}.test_entities.scope1_grp7"

    def test_out_of_grammar_pk_is_hashed_and_valid(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """a colon-bearing (out-of-grammar) pk yields a valid SHA-256-hashed key."""
        coll = StubCollection(registry, config_always)
        scope, table, body = coll.l2_key("cust:story:main:scene.md").split(".", 2)
        assert scope == _TEST_SCOPE
        assert table == "test_entities"
        assert ":" not in body
        assert len(body) == 64 and set(body) <= _HEX

    def test_space_pk_is_hashed_and_valid(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """a space (out-of-grammar) yields a valid hashed key, never a raw space."""
        coll = StubCollection(registry, config_always)
        body = coll.l2_key("my file.md").split(".", 2)[2]
        assert " " not in body
        assert len(body) == 64 and set(body) <= _HEX

    def test_naive_colon_to_eq_collision_is_avoided(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """two pks a naive ':'->'=' replace would collide map to DISTINCT keys."""
        coll = StubCollection(registry, config_always)
        # both collapse to "x=y=z" under a ':'->'=' replace.
        assert coll.l2_key("x=y:z") != coll.l2_key("x:y=z")

    def test_deterministic(self, registry: CollectionRegistry, config_always: DefaultCoreConfig) -> None:
        """same pk always yields the same key (safe and hashed paths alike)."""
        coll = StubCollection(registry, config_always)
        assert coll.l2_key("e1") == coll.l2_key("e1")
        assert coll.l2_key("cust:story:f.md") == coll.l2_key("cust:story:f.md")


class TestL2BucketResolutionDegradesGracefully:
    """_ensure_kv()'s KvError must degrade the same way a get/put/delete KvError does.

    regression coverage for a bug where ``kv = await self._ensure_kv()`` sat
    outside each method's ``try/except KvError`` block -- so a bucket-open
    failure (e.g. right after a NATS outage begins, before this collection's
    bucket handle has ever been resolved) propagated uncaught instead of
    degrading to None/False like every other L2 transport failure, breaking
    the "L2 is best-effort, L3 is source of truth" contract these methods'
    own docstrings promise. exercised through the public API (get/save_entity/
    delete), not the private _get_from_l2/_save_to_l2/_delete_from_l2 hooks,
    matching this suite's existing convention (cleanup 2A-4f drove test
    assertions on tier storage through the public API; 2A-4m-final zeroed
    SLF001 across the workspace).
    """

    @pytest.mark.asyncio
    async def test_get_degrades_on_bucket_open_failure(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """L1 miss + L2 bucket-open KvError still resolves via L3 fallback."""
        nats = _make_nats_mock()
        nats.kv_bucket = AsyncMock(side_effect=KvError("bucket open failed"))
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 10}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        entity = await coll.get("e1")

        assert entity is not None
        assert entity.name == "Alice"

    @pytest.mark.asyncio
    async def test_save_entity_degrades_on_bucket_open_failure(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """L2 bucket-open KvError during save still durably writes to L3."""
        nats = _make_nats_mock()
        nats.kv_bucket = AsyncMock(side_effect=KvError("bucket open failed"))
        l3_rows: dict[str, dict[str, Any]] = {}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        entity = coll.create({"id": "e1", "name": "Alice", "score": 10})
        await coll.save_entity(entity)

        assert "e1" in l3_rows
        assert entity.is_dirty is False

    @pytest.mark.asyncio
    async def test_delete_degrades_on_bucket_open_failure(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """L2 bucket-open KvError during delete still durably removes from L3."""
        nats = _make_nats_mock()
        nats.kv_bucket = AsyncMock(side_effect=KvError("bucket open failed"))
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 10}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        result = await coll.delete("e1")

        assert result is True
        assert "e1" not in l3_rows

    @pytest.mark.asyncio
    async def test_non_kverror_from_bucket_open_still_propagates(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """a genuine programming error in bucket resolution still propagates loudly."""
        nats = _make_nats_mock()
        nats.kv_bucket = AsyncMock(side_effect=TypeError("bad bucket name"))
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 10}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        with pytest.raises(TypeError):
            await coll.get("e1")


class _L2StoreCollection(StubCollection):
    """the stub with no durable tier behind L2: L2 is where its rows live."""

    l2_is_the_store: bool = True


class TestAnL2WriteRefusedFailsTheSaveOnlyWhereL2IsTheStore:
    """a write L2 refused is a lost row where L2 is the store, and a cache miss where a durable
    tier stands behind it. the first must fail the save; the second must not."""

    @pytest.mark.asyncio
    async def test_a_save_l2_refused_raises_where_l2_is_the_store(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        nats = _make_nats_mock()
        nats.bucket.put = AsyncMock(side_effect=KvError("broker unreachable"))
        coll = _L2StoreCollection(registry, config_always, nats_client=nats)

        entity = coll.create({"id": "e1", "name": "Alice", "score": 10})
        with pytest.raises(L2WriteRefusedError, match="was not saved: L2 is this collection's only store"):
            await coll.save_entity(entity)

        assert entity.is_dirty is True, "the handle keeps the edits that did not land"
        assert entity.name == "Alice"
        assert coll.get_row_sync("e1") is None, "this pod's L1 must not serve a row no store holds"
        nats.publish.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_delete_l2_refused_raises_where_l2_is_the_store(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        nats = _make_nats_mock()
        coll = _L2StoreCollection(registry, config_always, nats_client=nats)
        await coll.save_entity(coll.create({"id": "e1", "name": "Alice", "score": 10}))
        nats.bucket.delete = AsyncMock(side_effect=KvError("broker unreachable"))

        with pytest.raises(L2WriteRefusedError, match="was not deleted: L2 is this collection's only store"):
            await coll.delete("e1")

        assert nats.store, "the row is still in L2 for every other replica"

    @pytest.mark.asyncio
    async def test_a_subscript_write_l2_refused_is_recorded_and_withdrawn_where_l2_is_the_store(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """fire-and-forget has no caller to raise to: the loss is logged at ERROR instead."""
        nats = _make_nats_mock()
        nats.bucket.put = AsyncMock(side_effect=KvError("broker unreachable"))
        coll = _L2StoreCollection(registry, config_always, nats_client=nats)

        with caplog.at_level("ERROR"):
            coll["e1"] = {"id": "e1", "name": "Alice", "score": 10}
            pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            await asyncio.gather(*pending)

        assert coll.get_row_sync("e1") is None
        assert any("only store; the row is lost" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_a_read_l2_could_not_answer_raises_where_l2_is_the_store(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """nothing stands behind L2 to fall through to: an outage must not read as "absent"."""
        nats = _make_nats_mock()
        coll = _L2StoreCollection(registry, config_always, nats_client=nats)
        await coll.save_entity(coll.create({"id": "e1", "name": "Alice", "score": 10}))
        coll.evict_from_cache_sync("e1")
        nats.bucket.get_latest = AsyncMock(side_effect=KvError("broker unreachable"))

        with pytest.raises(KvError, match="broker unreachable"):
            await coll.get("e1")

    @pytest.mark.asyncio
    async def test_a_read_l2_could_not_answer_still_falls_through_where_a_durable_tier_holds_the_row(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        nats = _make_nats_mock()
        nats.bucket.get_latest = AsyncMock(side_effect=KvError("broker unreachable"))
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows={"e1": {"id": "e1", "name": "Alice"}})

        entity = await coll.get("e1")

        assert entity is not None and entity.name == "Alice"

    @pytest.mark.asyncio
    async def test_with_no_bucket_an_l2_store_collection_keeps_its_rows_in_l1(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        coll = _L2StoreCollection(registry, config_always, nats_client=None)

        await coll.save_entity(coll.create({"id": "e1", "name": "Alice", "score": 10}))

        assert coll.get_row_sync("e1") is not None
        assert await coll.delete("e1") is True

    @pytest.mark.asyncio
    async def test_a_save_l2_refused_still_succeeds_where_a_durable_tier_holds_the_row(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """the decision for three-tier collections: L3 is the durable record, so the save landed."""
        nats = _make_nats_mock()
        nats.bucket.put = AsyncMock(side_effect=KvError("broker unreachable"))
        l3_rows: dict[str, dict[str, Any]] = {}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        entity = coll.create({"id": "e1", "name": "Alice", "score": 10})
        await coll.save_entity(entity)

        assert "e1" in l3_rows
        assert entity.is_dirty is False


# ---------------------------------------------------------------------------
# IMPROVEMENT 2 — l2_cas_mutate (generic L1+L2 atomic read-modify-write)
# ---------------------------------------------------------------------------


class _CasKvBucket:
    """CAS-capable typed-wrapper KV bucket stand-in, matching ``NatsKvBucket``.

    optional ``conflict_first`` makes the first ``update``/``create``/``delete``
    return a conflict (``None``/``False``) regardless of revision, to drive the
    retry branch; ``always_conflict`` forces every write to conflict, to drive
    retry-budget exhaustion.
    """

    def __init__(self, *, conflict_first: bool = False, always_conflict: bool = False) -> None:
        self._store: dict[str, tuple[bytes, int]] = {}
        self._seq = 0
        self._conflict_first = conflict_first
        self._always_conflict = always_conflict

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def _should_conflict(self) -> bool:
        if self._always_conflict:
            return True
        if self._conflict_first:
            self._conflict_first = False
            return True
        return False

    async def get(self, *, key: str) -> bytes | None:
        entry = self._store.get(key)
        return entry[0] if entry is not None else None

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        return self._store.get(key)

    async def put(self, *, key: str, value: bytes) -> int:
        rev = self._next()
        self._store[key] = (value, rev)
        return rev

    async def create(self, *, key: str, value: bytes) -> int | None:
        if self._should_conflict() or key in self._store:
            return None
        rev = self._next()
        self._store[key] = (value, rev)
        return rev

    async def update(self, *, key: str, value: bytes, revision: int) -> int | None:
        if self._should_conflict():
            return None
        entry = self._store.get(key)
        if entry is None or entry[1] != revision:
            return None
        rev = self._next()
        self._store[key] = (value, rev)
        return rev

    async def delete(self, *, key: str, revision: int | None = None) -> bool:
        if self._should_conflict():
            return False
        entry = self._store.get(key)
        if entry is None:
            return True
        if revision is not None and entry[1] != revision:
            return False
        del self._store[key]
        return True


def _make_cas_nats(bucket: _CasKvBucket) -> AsyncMock:
    """wrap a ``_CasKvBucket`` in a NATS-client mock for collection wiring."""
    nats = AsyncMock()
    nats.kv_bucket = AsyncMock(return_value=bucket)
    nats.publish = AsyncMock()
    nats.subscribe_typed = AsyncMock()
    nats.bucket = bucket
    return nats


#: what :meth:`BaseCollection.l2_cas_mutate` runs on the current value: the action and the next value
_Mutate = Callable[[dict[str, Any] | None], tuple[Literal["upsert", "delete", "noop"], dict[str, Any] | None]]


def _append_member(member: str) -> _Mutate:
    """build a mutate callback that appends ``member`` to a CSV ``name`` field.

    the stub L1 schema has no list column, so the "set" is modelled as a
    comma-separated string in the ``name`` column — the CAS contract is
    identical (read current → compute next → write), and the test reads
    members back by splitting on ``,``.
    """

    def _mutate(row: dict[str, Any] | None) -> tuple[Literal["upsert", "delete", "noop"], dict[str, Any] | None]:
        if row is None:
            return "upsert", {"id": "r1", "name": member}
        members = [m for m in row.get("name", "").split(",") if m]
        if member in members:
            return "noop", None
        members.append(member)
        return "upsert", {**row, "name": ",".join(members)}

    return _mutate


def _members(row: dict[str, Any] | None) -> list[str]:
    """read the CSV ``name`` field back as a member list."""
    if row is None:
        return []
    return [m for m in row.get("name", "").split(",") if m]


class TestL2CasMutate:
    """the generic L1+L2 compare-and-swap read-modify-write primitive."""

    @pytest.mark.asyncio
    async def test_upsert_creates_when_absent(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """an upsert on an absent value create-if-absents it into L2 + L1."""
        bucket = _CasKvBucket()
        coll = StubCollection(registry, config_always, nats_client=_make_cas_nats(bucket))

        await coll.l2_cas_mutate("r1", _append_member("conn-1"))

        raw = await bucket.get(key=f"{_TEST_SCOPE}.test_entities.r1")
        assert raw is not None
        assert _members(coll.decode_l2_entry(raw)) == ["conn-1"]
        # L1 reconciled.
        assert _members(coll.get_row_sync("r1")) == ["conn-1"]

    @pytest.mark.asyncio
    async def test_upsert_updates_existing(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """a second upsert CAS-updates the existing value."""
        bucket = _CasKvBucket()
        coll = StubCollection(registry, config_always, nats_client=_make_cas_nats(bucket))

        await coll.l2_cas_mutate("r1", _append_member("conn-1"))
        await coll.l2_cas_mutate("r1", _append_member("conn-2"))

        raw = await bucket.get(key=f"{_TEST_SCOPE}.test_entities.r1")
        assert _members(coll.decode_l2_entry(present(raw))) == ["conn-1", "conn-2"]

    @pytest.mark.asyncio
    async def test_noop_returns_without_writing(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """a 'noop' action writes nothing and publishes no invalidation."""
        bucket = _CasKvBucket()
        nats = _make_cas_nats(bucket)
        coll = StubCollection(registry, config_always, nats_client=nats)

        await coll.l2_cas_mutate("r1", lambda _row: ("noop", None))

        assert await bucket.get(key=f"{_TEST_SCOPE}.test_entities.r1") is None
        nats.publish.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_action_removes_value(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """a 'delete' action CAS-deletes the value from L2 and L1."""
        bucket = _CasKvBucket()
        coll = StubCollection(registry, config_always, nats_client=_make_cas_nats(bucket))
        await coll.l2_cas_mutate("r1", _append_member("conn-1"))
        assert coll.get_row_sync("r1") is not None  # L1 populated by the upsert

        await coll.l2_cas_mutate("r1", lambda _row: ("delete", None))

        assert await bucket.get(key=f"{_TEST_SCOPE}.test_entities.r1") is None
        assert coll.get_row_sync("r1") is None

    @pytest.mark.asyncio
    async def test_retry_on_single_conflict_then_succeeds(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """one CAS conflict then success — the loop retries and lands the write."""
        # seed the value so the write path is update (which conflicts once).
        bucket = _CasKvBucket(conflict_first=True)
        coll = StubCollection(registry, config_always, nats_client=_make_cas_nats(bucket))
        await bucket.put(
            key=f"{_TEST_SCOPE}.test_entities.r1", value=coll.encode_l2_entry({"id": "r1", "name": "seed"})
        )

        await coll.l2_cas_mutate("r1", _append_member("conn-1"))

        raw = await bucket.get(key=f"{_TEST_SCOPE}.test_entities.r1")
        assert _members(coll.decode_l2_entry(present(raw))) == ["seed", "conn-1"]

    @pytest.mark.asyncio
    async def test_retry_budget_exhaustion_raises(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """an always-conflicting bucket exhausts the budget and raises CME."""
        bucket = _CasKvBucket(always_conflict=True)
        coll = StubCollection(registry, config_always, nats_client=_make_cas_nats(bucket))
        await bucket.put(
            key=f"{_TEST_SCOPE}.test_entities.r1", value=coll.encode_l2_entry({"id": "r1", "name": "seed"})
        )

        with pytest.raises(ConcurrentModificationError):
            await coll.l2_cas_mutate("r1", _append_member("conn-1"), max_retries=3)

    @pytest.mark.asyncio
    async def test_l1_only_fallback_upsert_and_delete(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """with no NATS wired, the primitive degrades to an L1 read-modify-write."""
        # nats_client=None -> _ensure_kv() resolves to None -> L1-only fallback path.
        coll = StubCollection(registry, config_always, nats_client=None)

        await coll.l2_cas_mutate("r1", _append_member("conn-1"))
        await coll.l2_cas_mutate("r1", _append_member("conn-2"))
        assert _members(coll.get_row_sync("r1")) == ["conn-1", "conn-2"]

        def _drop_conn1(
            row: dict[str, Any] | None,
        ) -> tuple[Literal["upsert", "delete", "noop"], dict[str, Any] | None]:
            members = [m for m in _members(row) if m != "conn-1"]
            return "upsert", {**present(row), "name": ",".join(members)}

        await coll.l2_cas_mutate("r1", _drop_conn1)
        assert _members(coll.get_row_sync("r1")) == ["conn-2"]

        await coll.l2_cas_mutate("r1", lambda _row: ("delete", None))
        assert coll.get_row_sync("r1") is None


class TestStorageAgnosticL3Contract:
    """The L3 durable tier is a PLUGGABLE backend — storage-agnostic.

    A collection reaches L3 only through three methods: ``fetch_from_store`` /
    ``save_to_store`` / ``delete_from_store``. It never assumes SQL. ``StubCollection``
    backs them with a plain in-memory dict; the SQL backend backs them with
    Postgres; the git store (``GitDurableStore``) backs them with files in a git working tree —
    all three are first-class. This pins that contract: a NON-SQL L3 backend
    drives the full three-tier save → evict → pull-through → delete round-trip,
    so a git L3 implementing the same three methods slots in unchanged.
    """

    @pytest.mark.asyncio
    async def test_non_sql_l3_backend_drives_full_three_tier_roundtrip(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        nats = _make_nats_mock()
        # The ENTIRE durable store is a plain dict — no SQL anywhere. This is the
        # shape the git store's GitDurableStore presents (fetch/save/delete a record by pk).
        l3_rows: dict[str, dict[str, Any]] = {}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        # save → save_to_store persists to the non-SQL durable tier
        await coll.save_entity(StubEntity({"id": "g1", "name": "Gitish", "score": 7}, is_new=True))
        assert l3_rows["g1"]["name"] == "Gitish"  # durable tier holds it; no SQL involved

        # evict L1 + L2 so the next read MUST fall through to the non-SQL L3
        await coll.invalidate_cache("g1")
        assert coll.get_row_sync("g1") is None  # L1 evicted

        # get → L1+L2 miss → fetch_from_store (the non-SQL backend) serves it + promotes up
        got = await coll.get("g1")
        assert got is not None and got.name == "Gitish"
        assert coll.get_row_sync("g1") is not None  # promoted back to L1
        assert f"{_TEST_SCOPE}.test_entities.g1" in nats.store  # promoted to L2

        # delete → delete_from_store removes it from the non-SQL durable tier
        await coll.delete("g1")
        assert "g1" not in l3_rows


class TestCorruptL2EntryFallsThroughToL3:
    """A cached value that will not decode is a cache miss, not a failed read.

    L2 is a cache and L3 is authoritative, so a corrupt entry must not be able to break a
    lookup that L3 could answer. The two alternatives were both worse and both plausible:
    letting the decode error propagate turns one poisoned key into a failed read, and handing
    back the undecoded value gives the caller a `str` in a column it declared as `datetime`,
    which fails far away and usually at the database border.

    Three packages had each written their own rehydration before this moved to the base, and
    all three answered this question differently. This is the answer.
    """

    @pytest.mark.asyncio
    async def test_a_corrupt_timestamp_in_l2_is_served_from_l3_instead(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        class _Timestamped(StubCollection):
            datetime_columns = frozenset({"date_created"})

        nats = _make_nats_mock()
        good = datetime(2026, 7, 26, 12, 0, tzinfo=UTC)
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 10, "date_created": good}}
        coll = _Timestamped(registry, config_always, nats_client=nats, l3_rows=l3_rows)

        # A poisoned L2 entry: right key, right shape, one value that will not decode.
        nats.store[coll.l2_key("e1")] = coll.encode_l2_entry(
            {"id": "e1", "name": "FromCache", "score": 99, "date_created": "not-a-timestamp"}
        )

        entity = await coll.get("e1")

        assert entity is not None, "a corrupt cache entry broke a read that L3 could serve"
        assert entity.name == "Alice", "the corrupt L2 row was served instead of falling through"

    @pytest.mark.asyncio
    async def test_a_decodable_l2_entry_is_still_served_from_l2(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """The negative half. Without it, a base that always fell through to L3 would pass.

        That failure mode is invisible in behaviour and expensive in load, which is exactly the
        kind that survives.
        """

        class _Timestamped(StubCollection):
            datetime_columns = frozenset({"date_created"})

        nats = _make_nats_mock()
        l3_rows = {"e1": {"id": "e1", "name": "Alice", "score": 10}}
        coll = _Timestamped(registry, config_always, nats_client=nats, l3_rows=l3_rows)
        nats.store[coll.l2_key("e1")] = coll.encode_l2_entry(
            {"id": "e1", "name": "FromCache", "score": 99, "date_created": "2026-07-26T12:00:00+00:00"}
        )

        entity = await coll.get("e1")

        assert entity is not None
        assert entity.name == "FromCache", "a healthy L2 entry was bypassed"


class TestNothingInL1Ages:
    """epoch-task-06 contract: an L1 row stays until a write that reaches it is heard; no timer evicts it."""

    def test_there_is_no_l1_max_age(self, registry: CollectionRegistry) -> None:
        assert not hasattr(registry, "set_l1_max_age")
        assert not hasattr(registry, "get_l1_max_age")
        assert not hasattr(BaseCollection, "l1_max_age_seconds")

    @pytest.mark.asyncio
    async def test_a_pulled_through_row_is_served_however_much_time_passes(
        self,
        registry: CollectionRegistry,
        config_always: DefaultCoreConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import time as _time

        nats = _make_nats_mock()
        l3_rows = {"m1": {"id": "m1", "name": "Original", "score": 1}}
        coll = StubCollection(registry, config_always, nats_client=nats, l3_rows=l3_rows)
        coll.l3_pool = _RawPool()
        assert await coll.get("m1") is not None
        l3_rows["m1"] = {"id": "m1", "name": "Later", "score": 2}
        later = _time.monotonic() + 365 * 24 * 3600
        monkeypatch.setattr(_time, "monotonic", lambda: later)

        entity = await coll.get("m1")

        assert entity is not None
        assert entity.name == "Original"


class TestAScanCachesOnlyWhatIsStillNewest:
    """a row a scan read is cached only while nothing of the collection changed since the scan began."""

    def test_an_undisturbed_scan_caches_its_rows(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        coll = StubCollection(registry, config_always)
        ticket = coll.scan_ticket()
        assert coll.write_to_cache_sync({"id": "e1", "name": "Alice", "score": 1}, read_since=ticket) is True
        assert coll.get_row_sync("e1") is not None

    def test_an_eviction_during_the_scan_refuses_its_rows(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """the eviction a peer's broadcast makes for a key not yet in L1 is what the scan must not outrun."""
        coll = StubCollection(registry, config_always)
        ticket = coll.scan_ticket()
        coll.evict_from_cache_sync("e1")  # heard while the scan's L3 read was in flight
        assert coll.write_to_cache_sync({"id": "e1", "name": "Before", "score": 1}, read_since=ticket) is False
        assert coll.get_row_sync("e1") is None
        later = coll.scan_ticket()
        assert coll.write_to_cache_sync({"id": "e1", "name": "After", "score": 2}, read_since=later) is True

    def test_a_row_this_process_decided_during_the_scan_is_not_overwritten_by_it(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        """a write that caches its own row with no ticket (an upsert's RETURNING) still reaches the fence."""
        coll = StubCollection(registry, config_always)
        ticket = coll.scan_ticket()  # the scan's L3 read sees the old row
        assert coll.write_to_cache_sync({"id": "e1", "name": "Decided", "score": 2}) is True
        assert coll.write_to_cache_sync({"id": "e1", "name": "Old", "score": 1}, read_since=ticket) is False
        row = coll.get_row_sync("e1")
        assert row is not None
        assert row["name"] == "Decided"

    @pytest.mark.asyncio
    async def test_a_write_in_flight_or_begun_during_the_scan_refuses_its_rows(
        self, registry: CollectionRegistry, config_always: DefaultCoreConfig
    ) -> None:
        coll = StubCollection(registry, config_always, nats_client=_make_nats_mock())
        entered, release = asyncio.Event(), asyncio.Event()
        stored = coll.save_to_store

        async def slow(data: dict[str, Any], original_timestamp: datetime | None = None, *, conn: Any = None) -> int:
            entered.set()
            await release.wait()
            return await stored(data, original_timestamp, conn=conn)

        coll.save_to_store = slow  # type: ignore[method-assign]
        before = coll.scan_ticket()
        saving = asyncio.create_task(coll.save_entity(coll.create({"id": "e2", "name": "y", "score": 2})))
        await entered.wait()
        during = coll.scan_ticket()  # taken while another key's write is in flight
        assert coll.write_to_cache_sync({"id": "e1", "name": "x", "score": 1}, read_since=during) is False
        release.set()
        await saving
        # a write began on the collection after this scan's ticket
        assert coll.write_to_cache_sync({"id": "e1", "name": "x", "score": 1}, read_since=before) is False
