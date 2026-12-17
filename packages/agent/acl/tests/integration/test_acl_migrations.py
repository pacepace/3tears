"""integration: the agent-acl package builds the five rbac tables, and they hold the platform's rules.

On a fresh schema, with ``agent_tools_platform`` registered after it (it
ALTERs ``namespaces``): the build applies, a second build applies nothing,
and each uniqueness the evaluator and the idempotent writers rely on refuses
the row that would break it -- including the grant race, through the
package's own natural-key index rather than one a test wrote.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest

from threetears.agent.acl import RoleAssignmentCollection
from threetears.agent.acl.migrations import register as register_acl
from threetears.agent.tools.platform_migrations import register as register_tools_platform
from threetears.core.collections import init_connection
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.data.migrations import MigrationRunner

pytestmark = pytest.mark.integration


class _Store:
    """The DataStore surface the runner drives, over one connection."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    async def execute(self, sql: str, *params: Any) -> str:
        status: str = await self._conn.execute(sql, *params)
        return status

    async def query(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in await self._conn.fetch(sql, *params)]


def _runner() -> MigrationRunner:
    runner = MigrationRunner()
    register_acl(runner)
    register_tools_platform(runner, depends_on=("agent_acl",))
    return runner


@pytest.fixture
async def acl_pool(db_container: str) -> AsyncIterator[asyncpg.Pool]:
    """A pool on a fresh schema the two packages have built."""
    schema = f"acl_{uuid.uuid4().hex[:12]}"
    conn = await asyncpg.connect(db_container)
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'SET search_path TO "{schema}"')
        # acl v001-v012 and agent-tools platform v001-v004; v007 creates the moves table namespaces' moveable row_scope
        # needs, so the run's end passes refuse_moveable_without_moves with nothing created beside the chain
        assert await _runner().apply_for_platform_schema(_Store(conn)) == 16
    finally:
        await conn.close()
    pool: asyncpg.Pool = await asyncpg.create_pool(
        db_container,
        min_size=1,
        max_size=12,
        init=init_connection,
        server_settings={"search_path": f'"{schema}"'},
    )
    try:
        yield pool
    finally:
        await pool.close()
        conn = await asyncpg.connect(db_container)
        try:
            await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            await conn.close()


async def _group(pool: asyncpg.Pool, name: str, customer: uuid.UUID | None) -> uuid.UUID:
    group_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO groups (row_scope, group_id, customer_id, name, epoch) VALUES ($1, $2, $3, $4, 1)",
        "platform" if customer is None else "customer",
        group_id,
        customer,
        name,
    )
    return group_id


async def _role(pool: asyncpg.Pool, name: str, customer: uuid.UUID | None = None) -> uuid.UUID:
    role_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO roles (role_id, name, description, permissions, customer_id, epoch) "
        "VALUES ($1, $2, 'r', '[]', $3, 1)",
        role_id,
        name,
        customer,
    )
    return role_id


async def _namespace(pool: asyncpg.Pool, name: str, **over: Any) -> uuid.UUID:
    row = {"row_scope": "platform", "namespace_type": "tool", "customer_id": None, "schema_name": None, **over}
    namespace_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO namespaces (row_scope, namespace_id, name, namespace_type, customer_id, schema_name, "
        "owner_namespace, date_created, date_updated, epoch) VALUES ($1, $2, $3, $4, $5, $6, $7, now(), now(), 1)",
        row["row_scope"],
        namespace_id,
        name,
        row["namespace_type"],
        row["customer_id"],
        row["schema_name"],
        over.get("owner_namespace"),
    )
    return namespace_id


async def test_a_second_build_applies_nothing(acl_pool: asyncpg.Pool) -> None:
    async with acl_pool.acquire() as conn:
        assert await _runner().apply_for_platform_schema(_Store(conn)) == 0
        columns = {
            r["column_name"]
            for r in await conn.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'namespaces' "
                "AND table_schema = current_schema()"
            )
        }
    assert {"owner_namespace", "tool_eligible", "face_rest"} <= columns


async def test_names_are_unique_within_their_scope(acl_pool: asyncpg.Pool) -> None:
    one, two = uuid.uuid4(), uuid.uuid4()
    await _group(acl_pool, "editors", None)
    await _group(acl_pool, "editors", one)
    await _group(acl_pool, "editors", two)  # another customer's group may share the name
    for customer in (None, one):
        with pytest.raises(asyncpg.UniqueViolationError):
            await _group(acl_pool, "editors", customer)
    await _role(acl_pool, "reader")
    await _role(acl_pool, "reader", one)
    with pytest.raises(asyncpg.UniqueViolationError):
        await _role(acl_pool, "reader")
    # two servers may expose a tool of one name: the row is addressed by its id
    await _namespace(acl_pool, "tools/a")
    await _namespace(acl_pool, "tools/a")


async def test_a_gone_name_is_created_again_as_a_new_row(acl_pool: asyncpg.Pool) -> None:
    """v008: a group's and a role's name holds its live rows only, so a deleted (gone) name is created again."""
    customer = uuid.uuid4()
    for scope in (None, customer):
        first_group = await _group(acl_pool, "editors", scope)
        await acl_pool.execute("UPDATE groups SET gone = true WHERE group_id = $1", first_group)
        again = await _group(acl_pool, "editors", scope)
        assert again != first_group
        # two live groups of one name in one scope are still refused
        with pytest.raises(asyncpg.UniqueViolationError):
            await _group(acl_pool, "editors", scope)
        first_role = await _role(acl_pool, "reader", scope)
        await acl_pool.execute("UPDATE roles SET gone = true WHERE role_id = $1", first_role)
        assert await _role(acl_pool, "reader", scope) != first_role
        with pytest.raises(asyncpg.UniqueViolationError):
            await _role(acl_pool, "reader", scope)


async def test_namespace_rows_keep_the_platform_rules(acl_pool: asyncpg.Pool) -> None:
    customer = uuid.uuid4()
    await _namespace(
        acl_pool, "ws/a", namespace_type="workspace", row_scope="customer", customer_id=customer, schema_name="shared"
    )
    await _namespace(
        acl_pool, "ws/b", namespace_type="workspace", row_scope="customer", customer_id=customer, schema_name="shared"
    )
    await _namespace(acl_pool, "tools/x", schema_name="only_mine")
    with pytest.raises(asyncpg.UniqueViolationError):
        await _namespace(acl_pool, "tools/y", schema_name="only_mine")
    with pytest.raises(asyncpg.CheckViolationError):
        await _namespace(acl_pool, "agents/z", namespace_type="agent")  # a platform row is a platform type
    # an owner is a name, not a row: an agent's own namespace exists only where a registry made it
    await _namespace(acl_pool, "tools/child", owner_namespace="agents.nobody-registered")


async def test_an_unstamped_grant_is_manual(acl_pool: asyncpg.Pool) -> None:
    group_id, role_id = await _group(acl_pool, "g", None), await _role(acl_pool, "r")
    await acl_pool.execute(
        "INSERT INTO role_assignments (row_scope, assignment_id, role_id, group_id, scope_type, epoch) "
        "VALUES ('platform', $1, $2, $3, 'all', 1)",
        uuid.uuid4(),
        role_id,
        group_id,
    )
    assert await acl_pool.fetchval("SELECT managed_by FROM role_assignments") == "manual"


async def _member(pool: asyncpg.Pool, group_id: uuid.UUID, member_type: str) -> None:
    await pool.execute(
        "INSERT INTO group_members (id, group_id, member_type, member_id, epoch) VALUES ($1, $2, $3, $4, 1)",
        uuid.uuid4(),
        group_id,
        member_type,
        uuid.uuid4(),
    )


async def _grant(pool: asyncpg.Pool, scope_type: str, root: str | None) -> None:
    group_id, role_id = await _group(pool, f"g-{uuid.uuid4().hex[:8]}", None), await _role(pool, uuid.uuid4().hex)
    await pool.execute(
        "INSERT INTO role_assignments (row_scope, assignment_id, role_id, group_id, scope_type, "
        "scope_namespace_name, epoch) VALUES ('platform', $1, $2, $3, $4, $5, 1)",
        uuid.uuid4(),
        role_id,
        group_id,
        scope_type,
        root,
    )


async def test_a_group_holds_users_agents_and_groups_and_nothing_else(acl_pool: asyncpg.Pool) -> None:
    """v012: a group nests in a group, as the evaluator walks it; the member types stay a closed set."""
    parent = await _group(acl_pool, "parent", None)
    for member_type in ("user", "agent", "group"):
        await _member(acl_pool, parent, member_type)
    with pytest.raises(asyncpg.CheckViolationError):
        await _member(acl_pool, parent, "role")


async def test_a_grant_names_a_subtree_and_the_scope_types_stay_closed(acl_pool: asyncpg.Pool) -> None:
    """v012: a grant covers a namespace-name node and what is beneath it, whether or not the node is a row."""
    await _grant(acl_pool, "subtree", "projects.draupnir")
    await _grant(acl_pool, "subtree", "projects")
    assert await acl_pool.fetchval("SELECT count(*) FROM role_assignments WHERE scope_type = 'subtree'") == 2
    with pytest.raises(asyncpg.CheckViolationError):
        await _grant(acl_pool, "branch", "projects.draupnir")


@pytest.mark.parametrize("root", [None, "", " projects", "projects ", "projects\t", ".projects", "projects."])
async def test_a_malformed_subtree_root_is_refused(acl_pool: asyncpg.Pool, root: str | None) -> None:
    """v012: containment compares exactly, so a root it could never match is refused where it is written."""
    with pytest.raises(asyncpg.CheckViolationError):
        await _grant(acl_pool, "subtree", root)


async def test_the_subtree_root_rule_binds_subtree_grants_only(acl_pool: asyncpg.Pool) -> None:
    """a grant of another scope carries no root, and is not held to one."""
    await _grant(acl_pool, "all", None)


async def _check_oids(conn: asyncpg.Connection) -> dict[str, int]:
    return {
        r["conname"]: r["oid"]
        for r in await conn.fetch(
            "SELECT pc.conname, pc.oid FROM pg_constraint pc JOIN pg_class c ON c.oid = pc.conrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = current_schema() "
            "AND pc.contype = 'c' AND c.relname IN ('role_assignments', 'group_members')"
        )
    }


async def test_widening_the_checks_again_changes_nothing(acl_pool: asyncpg.Pool) -> None:
    """v012 run again, as after a run that stopped before recording it: each check is the one already there, neither
    dropped nor made again, and still decides the same rows."""
    checks = (
        "role_assignments_scope_type_check",
        "group_members_member_type_check",
        "role_assignments_subtree_root_check",
    )
    async with acl_pool.acquire() as conn:
        before = await _check_oids(conn)
        await conn.execute("DELETE FROM _schema_migrations WHERE version = 12 AND package = 'agent_acl'")
        assert await _runner().apply_for_platform_schema(_Store(conn)) == 1
        after = await _check_oids(conn)
    assert {name: after[name] for name in checks} == {name: before[name] for name in checks}
    await _grant(acl_pool, "subtree", "projects.draupnir")
    with pytest.raises(asyncpg.CheckViolationError):
        await _grant(acl_pool, "subtree", "projects.")
    with pytest.raises(asyncpg.CheckViolationError):
        await _member(acl_pool, await _group(acl_pool, "replayed", None), "role")


async def test_concurrent_ensures_of_one_grant_leave_one_row(acl_pool: asyncpg.Pool) -> None:
    """The hub found grants held twice; the package's natural-key index makes the ensure race-safe."""
    group_id, role_id = await _group(acl_pool, "g", None), await _role(acl_pool, "r")
    namespace_id = await _namespace(acl_pool, "tools/raced")

    def _collection() -> RoleAssignmentCollection:
        registry = CollectionRegistry()
        registry.configure(l3_pool=acl_pool, kv_key_scope=f"acl-mig-{uuid.uuid4().hex[:6]}")
        return RoleAssignmentCollection(
            registry, DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")
        )

    results = await asyncio.gather(
        *(
            _collection().ensure_group_role_assignment(
                group_id=group_id,
                role_id=role_id,
                scope_type="namespace",
                scope_id=namespace_id,
                managed_by="bootstrap",
            )
            for _ in range(12)
        )
    )

    assert await acl_pool.fetchval("SELECT count(*) FROM role_assignments") == 1
    assert len({assignment_id for assignment_id, _ in results}) == 1
    assert sum(1 for _, created in results if created) == 1
