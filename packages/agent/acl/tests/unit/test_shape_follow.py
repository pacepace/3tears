"""a person's membership cache and the shape answers' dependencies are each bound and followed in one call.

What is pinned: which tables each follows, that each is trusted only while its watches run, that the
dependencies start from the generation the first watch judged, and that stopping unbinds.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest

from threetears.agent.acl import ACCESS_TABLES, AccessShape, CallerAccessCache, CallerKey, ShapeDependencies
from threetears.agent.acl.generation_follow import follow_access_shape_answers, follow_caller_memberships
from threetears.core.collections import CollectionRegistry
from threetears.core.collections.epoch_change import ChangedRow
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationReader, EpochGenerationSource


async def _listening_registry() -> CollectionRegistry:
    bus = FakeNatsClient()
    registry = CollectionRegistry()
    registry.configure(l2_client=bus, kv_key_scope="hub")
    await registry.start_invalidation_listener(bus)
    return registry


class _Pushing:
    """a watcher that pushes one generation per table and then waits."""

    async def watch(self, table_name: str) -> Any:
        yield "inc:3"
        await asyncio.Event().wait()


async def _until(condition: Any) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.005)


async def test_a_membership_cache_follows_group_members_alone() -> None:
    registry = await _listening_registry()
    cache: CallerAccessCache[AccessShape] = CallerAccessCache()
    following = follow_caller_memberships(registry, cache, _Pushing())
    key = CallerKey(uuid4(), uuid4())
    try:
        await _until(lambda: following.healthy)
        assert set(following.follower.health) == {"group_members"}
        assert cache.trusted
        assert cache.put(key, AccessShape.of([]), fence=cache.read_fence())
        assert registry.has_derived_caches("group_members")
        assert not registry.has_derived_caches("role_assignments")
    finally:
        await following.stop()
    assert not cache.trusted
    assert cache.get(key) is None
    assert not registry.has_derived_caches("group_members")


async def test_shape_dependencies_follow_every_table_and_start_from_the_judged_generation() -> None:
    registry = await _listening_registry()
    tables = (*ACCESS_TABLES, "rest_shares")
    dependencies = ShapeDependencies(registry, tables)
    assert not dependencies.trusted
    following = follow_access_shape_answers(registry, dependencies, _Pushing())
    try:
        await _until(lambda: dependencies.trusted)
        assert dependencies.trusted
        assert set(following.follower.health) == set(tables)
        assert dependencies.stamp() == dict.fromkeys(tables, "inc:3")
        assert all(registry.has_derived_caches(table) for table in tables)
    finally:
        await following.stop()
    assert not dependencies.trusted
    assert not any(registry.has_derived_caches(table) for table in tables)


async def test_answers_are_trusted_right_after_start_when_no_access_table_has_an_epoch_in_the_log() -> None:
    """owner's ruling 2026-12-16 (cobalt dev: a fresh hub answered the access-shape prewarm 503 for about six hours
    after every start, whenever an access table had no write in the log's 24 h): a table the log holds no epoch of is
    pushed nothing by its watch, so the follower's quiet pass at start sights it; trust holds at once, with no write."""
    bus = FakeNatsClient()
    await EpochGenerationSource(bus).advance_with_change("precincts", [ChangedRow(ids=["p0"])])
    state = await bus.change_log(EPOCH_CHANGES_BUCKET).state()
    assert state is not None
    registry = CollectionRegistry()
    registry.configure(l2_client=bus, kv_key_scope="hub")
    await registry.start_invalidation_listener(bus)
    dependencies = ShapeDependencies(registry, ACCESS_TABLES)
    following = follow_access_shape_answers(registry, dependencies, EpochGenerationReader(bus))
    try:
        await _until(lambda: dependencies.trusted)
        assert dependencies.trusted, dependencies.why_untrusted()
        assert dependencies.stamp() == dict.fromkeys(ACCESS_TABLES, f"{state.incarnation}:{state.last_seq}")
    finally:
        await following.stop()


async def test_following_needs_the_listener() -> None:
    registry = CollectionRegistry()
    registry.configure(l2_client=FakeNatsClient(), kv_key_scope="hub")
    with pytest.raises(RuntimeError, match="invalidation listener"):
        follow_access_shape_answers(registry, ShapeDependencies(registry, ACCESS_TABLES), _Pushing())
    with pytest.raises(RuntimeError, match="invalidation listener"):
        follow_caller_memberships(registry, CallerAccessCache(), _Pushing())


class _RolesFails:
    """a watcher that pushes one generation for every table but ``roles``, whose watch fails each time."""

    async def watch(self, table_name: str) -> Any:
        if table_name == "roles":
            raise ConnectionError("no grant on the roles key")
        yield "inc:3"
        await asyncio.Event().wait()


async def test_the_dependencies_name_the_table_whose_watch_is_not_running() -> None:
    """cobalt dev, 2026-12-16: the untrusted answers' log said nothing of which watch."""
    registry = await _listening_registry()
    dependencies = ShapeDependencies(registry, ACCESS_TABLES)
    following = follow_access_shape_answers(registry, dependencies, _RolesFails())
    try:
        await _until(lambda: following.follower.health["roles"].consecutive_failures > 0)
        why = dependencies.why_untrusted()
        assert why is not None
        assert "watch of roles not running" in why and "no grant on the roles key" in why
        assert "table roles not stamped" in why
    finally:
        await following.stop()
