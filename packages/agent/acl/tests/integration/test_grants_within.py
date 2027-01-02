"""a grant made and taken back in a caller's transaction, on a real database: ``RoleAssignmentCollection.grant_within``,
``revoke_within`` and ``list_granted_by``.

A command that makes a group and its grants leaves all of it or none, and a grant once revoked is made again under
whoever makes it now. The natural-key index keeps a revoked namespace grant's row, so a plain insert of the same grant is
refused: the tests that grant, revoke and grant again fail without the revive.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from threetears.agent.acl import Namespace, RoleAssignmentCollection
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.ddl.row_epoch import next_epoch

from .access_schema import access_pool, access_schema, empty_tables

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def _module_schema(db_container: str) -> AsyncIterator[str]:
    """the module's schema, as the acl migrations build it."""
    async with access_schema(db_container, "grants_within") as schema:
        yield schema


@pytest_asyncio.fixture(loop_scope="module")
async def pool(db_container: str, _module_schema: str) -> AsyncIterator[asyncpg.Pool]:
    """a pool on the module's schema, its access tables emptied for this test."""
    made = await access_pool(db_container, _module_schema)
    try:
        await empty_tables(made)
        yield made
    finally:
        await made.close()


async def _parents(pool: asyncpg.Pool) -> tuple[uuid.UUID, uuid.UUID, Namespace]:
    """a group and a namespace of one customer, and a platform role.

    :param pool: the pool
    :ptype pool: asyncpg.Pool
    :return: the group's id, the role's id and the namespace
    :rtype: tuple[uuid.UUID, uuid.UUID, Namespace]
    """
    customer, group_id, role_id, namespace_id = (uuid.uuid4() for _ in range(4))
    name = f"tools.n{namespace_id.hex}"
    await pool.execute(
        "INSERT INTO groups (row_scope, group_id, customer_id, name, epoch) VALUES ('customer', $1, $2, $3, $4)",
        group_id,
        customer,
        f"g{group_id.hex}",
        next_epoch(),
    )
    await pool.execute(
        "INSERT INTO roles (role_id, name, description, permissions, epoch) VALUES ($1, $2, '', '{}'::jsonb, $3)",
        role_id,
        f"r{role_id.hex}",
        next_epoch(),
    )
    await pool.execute(
        "INSERT INTO namespaces (row_scope, namespace_id, name, namespace_type, customer_id, date_created,"
        " date_updated, epoch) VALUES ('customer', $1, $2, 'tool', $3, now(), now(), $4)",
        namespace_id,
        name,
        customer,
        next_epoch(),
    )
    namespace = Namespace(id=namespace_id, customer_id=customer, namespace_type="tool", owner_agent_id=None, name=name)
    return group_id, role_id, namespace


@pytest.fixture
def grants(pool: asyncpg.Pool) -> RoleAssignmentCollection:
    """a collection of the grants over the test's pool."""
    registry = CollectionRegistry()
    registry.configure(l3_pool=pool, kv_key_scope=f"grants-{uuid.uuid4().hex[:6]}")
    return RoleAssignmentCollection(registry, DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables=""))


async def _within(pool: asyncpg.Pool, work: Callable[[Any], Any]) -> Any:
    """``work``'s answer, run in a transaction of its own.

    :param pool: the pool
    :ptype pool: asyncpg.Pool
    :param work: what to run on the connection
    :ptype work: Callable[[Any], Any]
    :return: its answer
    :rtype: Any
    """
    async with pool.acquire() as conn, CallerTransaction(conn):
        return await work(conn)


@pytest.mark.parametrize("beneath", [False, True])
async def test_a_grant_is_made_once_and_taken_back(
    pool: asyncpg.Pool, grants: RoleAssignmentCollection, beneath: bool
) -> None:
    """granting twice is one row; revoking leaves none; granting again is by whoever grants now."""
    group_id, role_id, namespace = await _parents(pool)
    first, second = uuid.uuid4(), uuid.uuid4()

    async def grant(by: uuid.UUID) -> tuple[uuid.UUID, bool]:
        answer: tuple[uuid.UUID, bool] = await _within(
            pool,
            lambda conn: grants.grant_within(
                conn, group_id=group_id, role_id=role_id, namespace=namespace, beneath=beneath, granted_by=by
            ),
        )
        return answer

    made, created = await grant(first)
    assert created and await grant(second) == (made, False)
    assert [row.id for row in await grants.list_granted_by(first)] == [made]
    row = await pool.fetchrow("SELECT * FROM role_assignments WHERE assignment_id = $1", made)
    assert row["scope_type"] == ("subtree" if beneath else "namespace")
    assert row["scope_namespace_name"] == (namespace.name if beneath else None)
    assert row["scope_namespace_id"] == (None if beneath else namespace.id)

    # the other reach of the same grant is another grant: taking it back touches nothing
    other = await _within(
        pool, lambda conn: grants.revoke_within(conn, group_id=group_id, namespace=namespace, beneath=not beneath)
    )
    assert other == 0 and len(await grants.list_by_group(group_id)) == 1

    gone = await _within(
        pool, lambda conn: grants.revoke_within(conn, group_id=group_id, namespace=namespace, beneath=beneath)
    )
    assert gone == 1 and await grants.list_by_group(group_id) == [] and await grants.list_granted_by(first) == []

    again, created = await grant(second)
    assert created
    assert [row.id for row in await grants.list_granted_by(second)] == [again]
    assert await grants.list_granted_by(first) == []


@pytest.mark.parametrize("beneath", [False, True])
async def test_a_grant_goes_with_the_transaction_it_was_made_in(
    pool: asyncpg.Pool, grants: RoleAssignmentCollection, beneath: bool
) -> None:
    """a transaction that fails after the grant, or after the revoke, leaves what was there before."""
    group_id, role_id, namespace = await _parents(pool)
    of: dict[str, Any] = {"group_id": group_id, "namespace": namespace, "beneath": beneath}

    async def grant_then_fail(conn: Any) -> None:
        await grants.grant_within(conn, role_id=role_id, **of)
        raise RuntimeError("half way")

    async def revoke_then_fail(conn: Any) -> None:
        await grants.revoke_within(conn, **of)
        raise RuntimeError("half way")

    with pytest.raises(RuntimeError, match="half way"):
        await _within(pool, grant_then_fail)
    assert await grants.list_by_group(group_id) == []
    await _within(pool, lambda conn: grants.grant_within(conn, role_id=role_id, **of))
    with pytest.raises(RuntimeError, match="half way"):
        await _within(pool, revoke_then_fail)
    assert len(await grants.list_by_group(group_id)) == 1


async def test_only_the_named_role_is_taken_back(pool: asyncpg.Pool, grants: RoleAssignmentCollection) -> None:
    """a revoke that names a role leaves the group's other roles there; one that names none takes them all."""
    group_id, role_id, namespace = await _parents(pool)
    _, other_role, _ = await _parents(pool)

    async def grant_both(conn: Any) -> None:
        for role in (role_id, other_role):
            await grants.grant_within(conn, group_id=group_id, role_id=role, namespace=namespace)

    await _within(pool, grant_both)
    await _within(
        pool, lambda conn: grants.revoke_within(conn, group_id=group_id, namespace=namespace, role_id=role_id)
    )
    assert [row.role_id for row in await grants.list_by_group(group_id)] == [other_role]
    await _within(pool, lambda conn: grants.grant_within(conn, group_id=group_id, role_id=role_id, namespace=namespace))
    assert await _within(pool, lambda conn: grants.revoke_within(conn, group_id=group_id, namespace=namespace)) == 2


async def test_a_grant_outside_a_caller_s_transaction_is_refused(
    pool: asyncpg.Pool, grants: RoleAssignmentCollection
) -> None:
    """a connection whose transaction nothing of ours opened would leave the caches unsettled: refused, none written."""
    group_id, role_id, namespace = await _parents(pool)
    async with pool.acquire() as conn:
        with pytest.raises(ValueError):
            await grants.grant_within(conn, group_id=group_id, role_id=role_id, namespace=namespace)
    assert await grants.list_by_group(group_id) == []


async def test_nothing_is_beneath_a_namespace_with_no_name(
    pool: asyncpg.Pool, grants: RoleAssignmentCollection
) -> None:
    """a subtree grant is read by name, so one on an unnamed namespace is refused rather than written unread."""
    group_id, role_id, namespace = await _parents(pool)
    unnamed = Namespace(
        id=namespace.id, customer_id=namespace.customer_id, namespace_type="tool", owner_agent_id=None, name=None
    )
    with pytest.raises(ValueError, match="no name"):
        await _within(
            pool,
            lambda conn: grants.grant_within(conn, group_id=group_id, role_id=role_id, namespace=unnamed, beneath=True),
        )
