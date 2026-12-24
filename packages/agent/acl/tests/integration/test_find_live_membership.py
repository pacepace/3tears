"""``GroupMemberCollection.find_live_membership``: a member's oldest live membership in one group, read by key.

``group_members`` holds no unique key over ``(group, member)``, so a caller making a membership idempotently (add it
unless one is live) needs the live row it would otherwise duplicate, and, where an earlier race left two, the same one
every time: the oldest by ``date_added``, its ``id`` breaking a tie. The read goes through
``idx_group_members_reverse`` (member_type, member_id), never a scan of the group.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from threetears.agent.acl import GroupMemberCollection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.testing.kv import FakeNatsClient
from threetears.nats import set_default_namespace

from .access_schema import access_pool, access_schema, empty_tables, loosen_parents

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

#: when the oldest membership was added; the others follow it
_START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("aclfind")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def _module_schema(db_container: str) -> AsyncIterator[str]:
    """the access tables the acl migrations built, their parents' foreign keys dropped: the tests add memberships of
    groups and members they never create."""
    async with access_schema(db_container, "aclfind") as schema:
        pool = await access_pool(db_container, schema, max_size=1)
        try:
            await loosen_parents(pool)
        finally:
            await pool.close()
        yield schema


@pytest_asyncio.fixture(loop_scope="module")
async def members(db_container: str, _module_schema: str) -> AsyncIterator[GroupMemberCollection]:
    """the collection on real Postgres, its tables emptied for this test."""
    pool = await access_pool(db_container, _module_schema, max_size=4)
    try:
        await empty_tables(pool)
        bus = FakeNatsClient()
        registry = CollectionRegistry()
        registry.configure(l3_pool=pool, l2_client=bus, kv_key_scope="find")
        yield GroupMemberCollection(
            registry, DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables=""), nats_client=bus
        )
    finally:
        await pool.close()


async def _add(
    members: GroupMemberCollection,
    group_id: uuid.UUID,
    member_id: uuid.UUID,
    *,
    added: datetime,
    row_id: uuid.UUID | None = None,
    member_type: str = "user",
) -> uuid.UUID:
    row = row_id or uuid.uuid7()
    entity = members.create(
        {
            "id": row,
            "group_id": group_id,
            "member_type": member_type,
            "member_id": member_id,
            "customer_id": None,
            "date_added": added,
        }
    )
    await members.save_entity(entity)
    return row


def _row_id(entity: object) -> object:
    return entity.to_dict()["id"]  # type: ignore[attr-defined]


async def test_a_member_of_no_group_has_no_live_membership(members: GroupMemberCollection) -> None:
    assert await members.find_live_membership(uuid.uuid7(), "user", uuid.uuid7()) is None


async def test_the_one_live_membership_is_found(members: GroupMemberCollection) -> None:
    group, user = uuid.uuid7(), uuid.uuid7()
    row = await _add(members, group, user, added=_START)

    found = await members.find_live_membership(group, "user", user)

    assert found is not None
    assert _row_id(found) == row


async def test_of_two_live_memberships_the_older_is_found(members: GroupMemberCollection) -> None:
    """the younger is written first, with the smaller id, so neither write order nor id order finds the older by
    luck: only ``date_added`` can."""
    group, user = uuid.uuid7(), uuid.uuid7()
    smaller, larger = sorted([uuid.uuid4(), uuid.uuid4()])
    await _add(members, group, user, added=_START + timedelta(hours=1), row_id=smaller)
    older = await _add(members, group, user, added=_START, row_id=larger)

    found = await members.find_live_membership(group, "user", user)

    assert found is not None
    assert _row_id(found) == older


async def test_two_added_at_once_resolve_to_the_smaller_id(members: GroupMemberCollection) -> None:
    group, user = uuid.uuid7(), uuid.uuid7()
    smaller, larger = sorted([uuid.uuid4(), uuid.uuid4()])
    await _add(members, group, user, added=_START, row_id=larger)
    await _add(members, group, user, added=_START, row_id=smaller)

    found = await members.find_live_membership(group, "user", user)

    assert found is not None
    assert _row_id(found) == smaller


async def test_a_retired_membership_is_not_found(members: GroupMemberCollection) -> None:
    """an older membership that was retired is skipped for the younger live one, and once both are retired there is
    none."""
    group, user = uuid.uuid7(), uuid.uuid7()
    retired = await _add(members, group, user, added=_START)
    live = await _add(members, group, user, added=_START + timedelta(hours=1))
    await members.delete((group, retired))

    found = await members.find_live_membership(group, "user", user)
    assert found is not None
    assert _row_id(found) == live

    await members.delete((group, live))
    assert await members.find_live_membership(group, "user", user) is None


async def test_the_membership_is_the_members_in_that_group_only(members: GroupMemberCollection) -> None:
    """the same member in another group, and another member type with the same id, are not this membership."""
    group, other_group, user = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    await _add(members, other_group, user, added=_START)
    await _add(members, group, user, added=_START, member_type="agent")

    assert await members.find_live_membership(group, "user", user) is None


async def test_an_older_membership_elsewhere_does_not_hide_this_groups(members: GroupMemberCollection) -> None:
    """the member joined another group first: this group's own live membership is the one found, not none."""
    group, other_group, user = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    await _add(members, other_group, user, added=_START)
    here = await _add(members, group, user, added=_START + timedelta(hours=1))

    found = await members.find_live_membership(group, "user", user)

    assert found is not None
    assert _row_id(found) == here
