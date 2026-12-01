"""unit tests for the L1+L2-only presence collections.

covers the pk-keyed entry logic (per-connection + room-index), the L3
raise-loudly guards, entry serialize/deserialize round-trips, the
``l2_key`` colon-sanitization, and the room-index member CAS semantics.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from threetears.channels.presence.collection import (
    PresenceConnectionCollection,
    RoomIndexCollection,
)

from threetears.channels.presence.room_state import RoomState
from threetears.core.exceptions import L2WriteRefusedError
from threetears.nats.errors import KvError

from .conftest import InMemoryNatsBus, make_pod

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# L3 raise-loudly guards (L1+L2 only)
# ---------------------------------------------------------------------------


class TestL3Guards:
    """presence is ephemeral; every L3 path must raise loudly."""

    @pytest.mark.parametrize("table", ["connections", "rooms"])
    async def test_fetch_from_store_raises(self, bus: InMemoryNatsBus, table: str) -> None:
        collection, _ = make_pod(bus)
        sub = getattr(collection, table)
        with pytest.raises(RuntimeError):
            await sub.fetch_from_store("anything")

    @pytest.mark.parametrize("table", ["connections", "rooms"])
    async def test_save_to_store_raises(self, bus: InMemoryNatsBus, table: str) -> None:
        collection, _ = make_pod(bus)
        sub = getattr(collection, table)
        with pytest.raises(RuntimeError):
            await sub.save_to_store({"x": 1})

    @pytest.mark.parametrize("table", ["connections", "rooms"])
    async def test_delete_from_store_raises(self, bus: InMemoryNatsBus, table: str) -> None:
        collection, _ = make_pod(bus)
        sub = getattr(collection, table)
        with pytest.raises(RuntimeError):
            await sub.delete_from_store("anything")

    async def test_l3_pool_is_none(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        assert collection.connections.l3_pool is None
        assert collection.rooms.l3_pool is None


# ---------------------------------------------------------------------------
# per-connection entry (pk = connection_id)
# ---------------------------------------------------------------------------


class TestConnectionEntry:
    """per-connection pk-keyed entry logic."""

    async def test_save_then_get_round_trips_identity(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        now = datetime.now(UTC)
        entity = collection.connections.create(
            {
                "connection_id": "conn-1",
                "room_id": "cust:story:main:scene.md",
                "user_id": "user-1",
                "pod_id": "pod-a",
                "customer_id": "cust",
                "date_last_heartbeat": now,
            }
        )
        await collection.connections.save_entity(entity)

        hit = await collection.connections.get("conn-1")
        assert hit is not None
        assert hit.connection_id == "conn-1"
        assert hit.room_id == "cust:story:main:scene.md"
        assert hit.user_id == "user-1"
        assert hit.pod_id == "pod-a"
        assert hit.customer_id == "cust"

    async def test_a_saved_handle_reads_its_row_after_l1_drops_the_key(self, bus: InMemoryNatsBus) -> None:
        """L1 is a cache of L2 here; a peer's broadcast may drop the key, and the handle must not read None."""
        collection, _ = make_pod(bus)
        entity = collection.connections.create(
            {
                "connection_id": "conn-held",
                "room_id": "cust:story:main:scene.md",
                "user_id": "user-1",
                "pod_id": "pod-a",
                "customer_id": "cust",
                "date_last_heartbeat": datetime.now(UTC),
            }
        )
        await collection.connections.save_entity(entity)
        collection.connections.evict_from_cache_sync("conn-held")
        assert entity.user_id == "user-1"
        assert entity.date_updated is not None

    async def test_get_unknown_returns_none(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        assert await collection.connections.get("nope") is None

    async def test_heartbeat_refresh_only_touches_connection(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        old = datetime(2020, 1, 1, tzinfo=UTC)
        entity = collection.connections.create(
            {
                "connection_id": "conn-hb",
                "room_id": "cust:story:main:scene.md",
                "user_id": "user-1",
                "pod_id": "pod-a",
                "customer_id": "cust",
                "date_last_heartbeat": old,
            }
        )
        await collection.connections.save_entity(entity)
        fresh = await collection.connections.get("conn-hb")
        assert fresh is not None
        fresh.date_last_heartbeat = datetime.now(UTC)
        await collection.connections.save_entity(fresh)
        again = await collection.connections.get("conn-hb")
        assert again is not None
        assert again.date_last_heartbeat > old


# ---------------------------------------------------------------------------
# serialize / deserialize round-trips
# ---------------------------------------------------------------------------


class TestSerialization:
    """L2 codec round-trips, including datetime rehydration."""

    async def test_connection_serialize_deserialize_round_trip(self, bus: InMemoryNatsBus) -> None:
        """a row one pod writes comes back to another pod's read with its datetimes as datetimes.

        Through the real L2 read path: pod B has never seen the row, so its read misses L1 and is
        served from the shared bucket pod A wrote -- ``serialize`` on the way in, ``deserialize``
        and the base collection's datetime rehydration on the way out.
        """
        pod_a, _ = make_pod(bus)
        pod_b, _ = make_pod(bus)
        now = datetime.now(UTC)
        await pod_a.connections.save_entity(
            pod_a.connections.create(
                {
                    "connection_id": "conn-x",
                    "room_id": "cust:story:main:scene.md",
                    "user_id": "user-1",
                    "pod_id": "pod-a",
                    "customer_id": "cust",
                    "date_last_heartbeat": now,
                }
            )
        )

        restored = await pod_b.connections.get("conn-x")

        assert restored is not None
        assert restored.connection_id == "conn-x"
        # datetimes come back as aware-UTC datetime objects, not strings
        assert isinstance(restored.date_last_heartbeat, datetime)
        assert restored.date_last_heartbeat.tzinfo is not None
        assert restored.date_last_heartbeat == now

    async def test_naive_datetime_coerced_to_aware_utc(self, bus: InMemoryNatsBus) -> None:
        """an L2 entry carrying a naive timestamp is read back as aware UTC.

        The entry is written to the shared bucket as an older writer would have left it, then
        read by a pod that has never cached the row.
        """
        pod, _ = make_pod(bus)
        coll = pod.connections
        naive_iso = "2024-06-01T12:00:00"
        payload = coll.encode_l2_entry(
            {
                "connection_id": "c",
                "room_id": "cust:story:main:scene.md",
                "user_id": "user-1",
                "pod_id": "pod-a",
                "customer_id": "cust",
                "date_last_heartbeat": naive_iso,
                "date_created": naive_iso,
                "date_updated": naive_iso,
            }
        )
        bucket = await bus.kv_bucket(name=coll.L2_BUCKET_SUFFIX)
        await bucket.put(key=coll.l2_key("c"), value=payload)

        restored = await coll.get("c")

        assert restored is not None
        assert restored.date_last_heartbeat.tzinfo is UTC
        assert restored.date_last_heartbeat == datetime(2024, 6, 1, 12, 0, tzinfo=UTC)

    async def test_room_members_round_trip(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        coll = collection.rooms
        now = datetime.now(UTC)
        row = {
            "room_id": "cust:story:main:scene.md",
            "customer_id": "cust",
            "members": ["conn-1", "conn-2"],
            "date_created": now,
            "date_updated": now,
        }
        restored = coll.deserialize(coll.serialize(row))
        assert restored["members"] == ["conn-1", "conn-2"]


# ---------------------------------------------------------------------------
# l2_key colon sanitization
# ---------------------------------------------------------------------------


class TestRoomKeySanitization:
    """the room id must map to a JetStream-grammar-safe, collision-safe KV key."""

    async def test_room_l2_key_is_grammar_safe_and_collision_safe(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        rooms = collection.rooms
        key = rooms.l2_key("cust:story-7:main:chapter/scene.md")

        # SHA-256 hex key: no colon, grammar-valid (hex), scoped by principal + table.
        scope, table, digest = key.split(".", 2)
        assert scope == "test-principal"
        assert table == "presence_rooms"
        assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
        assert ":" not in key

        # deterministic — reads/writes/CAS must resolve the same key.
        assert key == rooms.l2_key("cust:story-7:main:chapter/scene.md")

        # collision-safe: two ids that the old ':'->'=' replace would collide
        # onto one key ("x=y=z") must map to DISTINCT keys.
        assert rooms.l2_key("x=y:z") != rooms.l2_key("x:y=z")

        # out-of-grammar characters (a space) still produce a valid key (no KvError).
        space_digest = rooms.l2_key("cust:s:main:my file.md").split(".", 2)[2]
        assert len(space_digest) == 64 and all(c in "0123456789abcdef" for c in space_digest)

    async def test_connection_l2_key_is_plain(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        key = collection.connections.l2_key("conn-1")
        assert key == "test-principal.presence_connections.conn-1"


# ---------------------------------------------------------------------------
# room-index member CAS
# ---------------------------------------------------------------------------


class TestRoomIndexMembers:
    """room-index member add/remove + the empty-room cleanup."""

    async def test_add_member_creates_room_index(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-1")
        assert await collection.rooms.members("cust:s:main:f.md") == ["conn-1"]

    async def test_add_member_is_idempotent(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-1")
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-1")
        assert await collection.rooms.members("cust:s:main:f.md") == ["conn-1"]

    async def test_add_multiple_members(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-1")
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-2")
        assert set(await collection.rooms.members("cust:s:main:f.md")) == {"conn-1", "conn-2"}

    async def test_remove_member(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-1")
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-2")
        await collection.rooms.remove_member("cust:s:main:f.md", "conn-1")
        assert await collection.rooms.members("cust:s:main:f.md") == ["conn-2"]

    async def test_remove_last_member_deletes_room_index(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-1")
        await collection.rooms.remove_member("cust:s:main:f.md", "conn-1")
        assert await collection.rooms.members("cust:s:main:f.md") == []
        assert await collection.rooms.get("cust:s:main:f.md") is None

    async def test_remove_unknown_member_is_noop(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-1")
        await collection.rooms.remove_member("cust:s:main:f.md", "ghost")
        assert await collection.rooms.members("cust:s:main:f.md") == ["conn-1"]

    async def test_remove_from_missing_room_is_noop(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        await collection.rooms.remove_member("cust:s:main:absent.md", "conn-1")
        assert await collection.rooms.members("cust:s:main:absent.md") == []

    async def test_members_of_missing_room_is_empty(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        assert await collection.rooms.members("cust:s:main:none.md") == []


class TestRoomIndexL1Only:
    """member mutation must work with no NATS client (single-pod / unit mode)."""

    async def test_add_and_remove_l1_only(self) -> None:
        collection, _ = make_pod(None)
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-1")
        await collection.rooms.add_member("cust:s:main:f.md", "cust", "conn-2")
        assert set(await collection.rooms.members("cust:s:main:f.md")) == {"conn-1", "conn-2"}
        await collection.rooms.remove_member("cust:s:main:f.md", "conn-1")
        assert await collection.rooms.members("cust:s:main:f.md") == ["conn-2"]
        await collection.rooms.remove_member("cust:s:main:f.md", "conn-2")
        assert await collection.rooms.get("cust:s:main:f.md") is None


class TestPrimaryKeyShape:
    """the two collections stay strictly single-pk-keyed."""

    async def test_connection_pk(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        assert isinstance(collection.connections, PresenceConnectionCollection)
        assert collection.connections.primary_key_columns == ("connection_id",)

    async def test_room_pk(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        assert isinstance(collection.rooms, RoomIndexCollection)
        assert collection.rooms.primary_key_columns == ("room_id",)


# ---------------------------------------------------------------------------
# L2 is the store: a write it refused raises
# ---------------------------------------------------------------------------


def _connection_row() -> dict[str, object]:
    return {
        "connection_id": "conn-1",
        "room_id": "cust:story:main:scene.md",
        "user_id": "user-1",
        "pod_id": "pod-a",
        "customer_id": "cust",
        "date_last_heartbeat": datetime.now(UTC),
    }


class TestAPresenceWriteL2RefusedRaises:
    """presence has no L3: a write L2 refused is a member no other pod sees, so it must not read
    as saved, and this pod's L1 must not keep serving it."""

    async def test_a_save_l2_refused_raises_and_leaves_no_l1_row(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        (await bus.kv_bucket(name="collections")).become_unreachable(KvError("broker unreachable"))

        entity = collection.connections.create(_connection_row())
        with pytest.raises(L2WriteRefusedError, match="was not saved"):
            await collection.connections.save_entity(entity)

        assert collection.connections.get_row_sync("conn-1") is None
        assert entity.to_dict()["connection_id"] == "conn-1", "the handle keeps the row it was saving"

    async def test_a_delete_l2_refused_raises_and_the_row_is_still_there(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        await collection.connections.save_entity(collection.connections.create(_connection_row()))
        bucket = await bus.kv_bucket(name="collections")
        bucket.become_unreachable(KvError("broker unreachable"))

        with pytest.raises(KvError, match="was not deleted"):
            await collection.connections.delete("conn-1")

        bucket.become_reachable()
        peer, _ = make_pod(bus)
        assert await peer.connections.get("conn-1") is not None

    async def test_a_delete_joining_a_callers_transaction_is_refused_and_the_row_stays(
        self, bus: InMemoryNatsBus
    ) -> None:
        """Flips if presence's delete takes a caller's L3 transaction (``BaseCollection.delete(conn=...)``) and
        deletes outside it: presence holds no L3 row, so its delete is never part of one."""
        collection, _ = make_pod(bus)
        await collection.connections.save_entity(collection.connections.create(_connection_row()))

        with pytest.raises(ValueError, match="joins no L3 transaction"):
            await collection.connections.delete("conn-1", conn=object())

        assert await collection.connections.get("conn-1") is not None

    async def test_a_join_whose_presence_row_l2_refused_raises(self, bus: InMemoryNatsBus) -> None:
        collection, _ = make_pod(bus)
        state = RoomState(collection, pod_id="pod-a")
        (await bus.kv_bucket(name="collections")).become_unreachable(KvError("broker unreachable"))

        with pytest.raises(KvError, match="was not saved"):
            await state.join("cust:story:main:scene.md", "conn-1", "user-1", "cust")


async def test_a_presence_delete_refuses_a_callers_transaction() -> None:
    """presence rows live in L1 and L2 only: there is no L3 transaction for a delete to join."""
    presence, _registry = make_pod(None)
    with pytest.raises(ValueError, match="cannot delete inside a caller's transaction"):
        await presence.connections.delete("conn-1", conn=object())
