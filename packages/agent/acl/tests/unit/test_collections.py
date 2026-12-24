"""unit tests for the canonical rbac three-tier Collections.

these tests exercise the Collection methods every rbac-consuming
3tears app shares (canonical CRUD + evaluator-loader query shapes
+ universal lookup helpers). hub-specific subclasses live in the
deploying repo and have their own tests there.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid7

import asyncpg
import duckdb
import pytest
from threetears.agent.acl import (
    GroupCollection,
    GroupMemberCollection,
    GroupMembership,
    MemberType,
    NamespaceCollection,
    Role,
    RoleAssignment,
    RoleAssignmentCollection,
    RoleCollection,
    ScopeType,
)

from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections.scan_cache import ScanCache
from threetears.core.keyed import ThreadedDuckDB

from .collection_support import make_collection


def _group_row(
    *,
    customer_id: UUID | None = None,
    name: str = "Engineering",
) -> dict[str, Any]:
    """build a fake ``groups`` row.

    :param customer_id: owning customer UUID
    :ptype customer_id: UUID | None
    :param name: group name (non-unique human label)
    :ptype name: str
    :return: row dict
    :rtype: dict[str, Any]
    """
    now = datetime.now(UTC)
    cid = customer_id if customer_id is not None else uuid7()
    return {
        "row_scope": "customer" if cid is not None else "platform",
        "group_id": uuid7(),
        "customer_id": cid,
        "name": name,
        "description": f"{name} description",
        "date_created": now,
        "date_updated": now,
    }


def _role_row(
    *,
    name: str = "Reader",
    is_builtin: bool = True,
) -> dict[str, Any]:
    """build a fake ``roles`` row.

    :param name: role name
    :ptype name: str
    :param is_builtin: builtin flag
    :ptype is_builtin: bool
    :return: row dict
    :rtype: dict[str, Any]
    """
    now = datetime.now(UTC)
    return {
        "role_id": uuid7(),
        "name": name,
        "description": f"{name} role",
        "permissions": {"*": ["read"]},
        "is_builtin": is_builtin,
        "date_created": now,
        "date_updated": now,
    }


def _assignment_row(
    *,
    group_id: UUID,
    role_id: UUID,
    scope_type: str = "namespace",
    scope_namespace_id: UUID | None = None,
    scope_namespace_type: str | None = None,
    scope_customer_id: UUID | None = None,
) -> dict[str, Any]:
    """build a fake ``role_assignments`` row.

    :param group_id: owning group UUID
    :ptype group_id: UUID
    :param role_id: role UUID
    :ptype role_id: UUID
    :param scope_type: scope discriminator
    :ptype scope_type: str
    :param scope_namespace_id: target namespace UUID for namespace
        scope
    :ptype scope_namespace_id: UUID | None
    :param scope_namespace_type: namespace type for type_customer
        scope
    :ptype scope_namespace_type: str | None
    :param scope_customer_id: customer UUID for type_customer scope
    :ptype scope_customer_id: UUID | None
    :return: row dict
    :rtype: dict[str, Any]
    """
    now = datetime.now(UTC)
    if scope_type == "all":
        row_scope = "platform"
    elif scope_type == "type_customer" and scope_customer_id is None:
        row_scope = "platform"
    else:
        row_scope = "customer"
    return {
        "row_scope": row_scope,
        "assignment_id": uuid7(),
        "role_id": role_id,
        "group_id": group_id,
        "scope_type": scope_type,
        "scope_namespace_id": scope_namespace_id,
        "scope_namespace_type": scope_namespace_type,
        "scope_customer_id": scope_customer_id,
        "granted_by": None,
        "date_granted": now,
        "managed_by": "manual",
    }


# ---------------------------------------------------------------------------
# GroupCollection
# ---------------------------------------------------------------------------


class TestGroupCollectionPages:
    """a customer's groups and every group, a keyset page at a time."""

    @pytest.mark.asyncio
    async def test_a_customers_page_is_by_name_with_a_cursor(self) -> None:
        """one more row than the page keeps means a next page; the cursor reads past the page's last name and id."""
        customer_id = uuid7()
        rows = [_group_row(customer_id=customer_id, name=name) for name in ("A", "B", "C")]
        pool = AsyncMock()
        pool.fetch.return_value = rows
        coll = make_collection(GroupCollection, l3_pool=pool)

        page = await coll.page_by_customer(customer_id, limit=2)

        assert [e.name for e in page.entities] == ["A", "B"]
        assert page.next_cursor is not None
        sql = pool.fetch.await_args.args[0]
        assert 't."row_scope" = $1 AND t."customer_id" = $2' in sql
        # by the name, a tie by the id (names may be labels: group_names_unique=False); the pinned columns are
        # constants on every row
        assert sql.endswith('ORDER BY t."name" ASC, t."group_id" ASC LIMIT 3'), sql
        assert pool.fetch.await_args.args[1:] == ("customer", customer_id)

        pool.fetch.return_value = rows[2:]
        last = await coll.page_by_customer(customer_id, limit=2, cursor=page.next_cursor)
        assert [e.name for e in last.entities] == ["C"]
        assert last.next_cursor is None
        assert pool.fetch.await_args.args[-2:] == ("B", str(rows[1]["group_id"]))

    @pytest.mark.asyncio
    async def test_every_group_pages_by_id(self) -> None:
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(GroupCollection, l3_pool=pool)
        page = await coll.page_all(limit=5)
        assert page.entities == [] and page.next_cursor is None
        sql = pool.fetch.await_args.args[0]
        # every group, its live rows alone (ROW_STAMPED: a deleted group is marked gone): the guard is the one condition
        assert (
            ' WHERE (NOT t."gone") ORDER BY t."group_id"' in sql and sql.count("WHERE") == 1 and sql.endswith("LIMIT 6")
        )


class TestGroupCollectionGetMany:
    """``GroupCollection.get_many`` bulk lookup."""

    @pytest.mark.asyncio
    async def test_empty_input_no_round_trip(self) -> None:
        """empty input short-circuits without a SQL call."""
        pool = AsyncMock()
        coll = make_collection(GroupCollection, l3_pool=pool)
        result = await coll.get_many([])
        assert result == []
        pool.fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_entities_for_ids(self) -> None:
        """fetched rows surface as ``GroupEntity`` instances."""
        gid_a = uuid7()
        gid_b = uuid7()
        row_a = _group_row(name="A")
        row_b = _group_row(name="B")
        row_a["group_id"] = gid_a
        row_b["group_id"] = gid_b
        pool = AsyncMock()
        pool.fetch.return_value = [row_a, row_b]
        coll = make_collection(GroupCollection, l3_pool=pool)
        result = await coll.get_many([gid_a, gid_b])
        assert {e.id for e in result} == {gid_a, gid_b}

    @pytest.mark.asyncio
    async def test_coerces_string_uuid_from_proxy_pool(self) -> None:
        """string UUIDs from the NATS proxy pool round-trip to UUID."""
        gid = uuid7()
        cid = uuid7()
        row = _group_row(customer_id=cid)
        row["group_id"] = str(gid)
        row["customer_id"] = str(cid)
        pool = AsyncMock()
        pool.fetch.return_value = [row]
        coll = make_collection(GroupCollection, l3_pool=pool)
        result = await coll.get_many([gid])
        assert len(result) == 1
        assert isinstance(result[0].id, UUID)


class TestGroupGetByName:
    """``GroupCollection.get_by_name`` is the exact per-scope group lookup.

    ``name`` is unique per scope in the platform DDL (a partial unique index per
    customer, another across platform-scoped rows), which is what makes this a
    lookup rather than a search. It replaced ``get_by_managed_key``, whose column
    re-declared that same uniqueness under a name that read as something an
    operator had to mint.
    """

    @pytest.mark.asyncio
    async def test_resolves_customer_scoped_group(self) -> None:
        """a customer-scoped group resolves by ``(name, customer_id)``."""
        cid = uuid7()
        row = _group_row(customer_id=cid, name="Tenant administrators")
        pool = AsyncMock()
        pool.fetch.return_value = [row]
        coll = make_collection(GroupCollection, l3_pool=pool)
        result = await coll.get_by_name("Tenant administrators", cid)
        assert result is not None
        assert result.name == "Tenant administrators"
        assert result.customer_id == cid
        pool.fetch.assert_awaited_once()
        # a customer's group by the customer's own unique name index (customer_id, name)
        sql = pool.fetch.await_args.args[0]
        assert 't."customer_id" = $1 AND t."name" = $2' in sql
        assert pool.fetch.await_args.args[1] == cid
        assert pool.fetch.await_args.args[2] == "Tenant administrators"

    @pytest.mark.asyncio
    async def test_resolves_platform_scoped_group_with_none_customer(self) -> None:
        """a platform group resolves with ``customer_id=None`` (NULL partition).

        ``customer_id IS NULL`` rather than ``=`` is what makes this match: a
        plain equality against NULL matches nothing. It is also the predicate of
        the platform's unique name index, so the read goes through it.
        """
        row = _group_row(customer_id=None, name="Platform administrators")
        row["customer_id"] = None
        row["row_scope"] = "platform"
        pool = AsyncMock()
        pool.fetch.return_value = [row]
        coll = make_collection(GroupCollection, l3_pool=pool)
        result = await coll.get_by_name("Platform administrators", None)
        assert result is not None
        assert result.name == "Platform administrators"
        sql = pool.fetch.await_args.args[0]
        assert 't."name" = $1 AND t."customer_id" IS NULL' in sql
        assert pool.fetch.await_args.args[1:] == ("Platform administrators",)

    @pytest.mark.asyncio
    async def test_returns_none_when_absent(self) -> None:
        """no matching group yields ``None`` rather than raising."""
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(GroupCollection, l3_pool=pool)
        result = await coll.get_by_name("does-not-exist", uuid7())
        assert result is None


class TestGroupMemberLoadForUser:
    """``GroupMemberCollection.load_for_user`` returns dataclasses."""

    @pytest.mark.asyncio
    async def test_returns_membership_dataclass(self) -> None:
        """rows surface as :class:`GroupMembership`, not entity."""
        user_id = uuid7()
        group_id = uuid7()
        cid = uuid7()
        rows = [
            {
                "group_id": group_id,
                "member_type": "user",
                "member_id": user_id,
                "customer_id": cid,
            },
        ]
        pool = AsyncMock()
        pool.fetch.return_value = rows
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        result = await coll.load_for_user(user_id)
        assert len(result) == 1
        assert isinstance(result[0], GroupMembership)
        assert result[0].member_type == MemberType.USER
        assert result[0].group_id == group_id
        assert result[0].customer_id == cid

    @pytest.mark.asyncio
    async def test_filters_by_user_member_type(self) -> None:
        """SQL filters on ``member_type='user'`` exactly."""
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        user = uuid7()
        await coll.load_for_user(user)
        sql, member_type, members = pool.fetch.await_args.args
        assert 't."member_type" = $1' in sql
        assert (member_type, members) == ("user", [user])


class TestGroupMemberLoadForAgent:
    """``GroupMemberCollection.load_for_agent`` symmetric to user side."""

    @pytest.mark.asyncio
    async def test_returns_membership_dataclass(self) -> None:
        agent_id = uuid7()
        group_id = uuid7()
        rows = [
            {
                "group_id": group_id,
                "member_type": "agent",
                "member_id": agent_id,
                "customer_id": uuid7(),
            },
        ]
        pool = AsyncMock()
        pool.fetch.return_value = rows
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        result = await coll.load_for_agent(agent_id)
        assert len(result) == 1
        assert result[0].member_type == MemberType.AGENT


class TestRoleGetMany:
    """``RoleCollection.get_many`` returns ACL :class:`Role` dataclass."""

    @pytest.mark.asyncio
    async def test_empty_input_no_round_trip(self) -> None:
        pool = AsyncMock()
        coll = make_collection(RoleCollection, l3_pool=pool)
        result = await coll.get_many([])
        assert result == []
        pool.fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_role_dataclass_with_permissions(self) -> None:
        """permissions JSONB coerces to ``dict[str, frozenset[str]]``."""
        role_id = uuid7()
        rows = [
            {
                "role_id": role_id,
                "name": "Reader",
                "permissions": {"workspace": ["read"], "*": ["read"]},
                "is_builtin": True,
                "customer_id": None,
            },
        ]
        pool = AsyncMock()
        pool.fetch.return_value = rows
        coll = make_collection(RoleCollection, l3_pool=pool)
        result = await coll.get_many([role_id])
        assert len(result) == 1
        role = result[0]
        assert isinstance(role, Role)
        assert role.permissions["workspace"] == frozenset({"read"})
        assert role.permissions["*"] == frozenset({"read"})
        assert role.customer_id is None

    @pytest.mark.asyncio
    async def test_carries_owning_customer_for_an_authored_role(self) -> None:
        """ownership reaches the evaluator's value type, not just the table.

        the read is a bare ``row["customer_id"]`` rather than a
        defaulted ``.get()`` on purpose: a missing column would
        otherwise read as "platform-owned", which is the fail-OPEN
        direction for the ownership wall in
        :func:`~threetears.agent.acl.evaluator._walk_assignments`.
        """
        role_id = uuid7()
        customer_id = uuid7()
        rows = [
            {
                "role_id": role_id,
                "name": "Field Manager",
                "permissions": {"workspace": ["read"]},
                "is_builtin": False,
                "customer_id": customer_id,
            },
        ]
        pool = AsyncMock()
        pool.fetch.return_value = rows
        coll = make_collection(RoleCollection, l3_pool=pool)
        result = await coll.get_many([role_id])
        assert result[0].customer_id == customer_id
        assert "customer_id" in pool.fetch.await_args.args[0]


class TestRoleAssignmentLoadForGroups:
    """``RoleAssignmentCollection.load_for_groups`` returns dataclasses."""

    @pytest.mark.asyncio
    async def test_empty_input_no_round_trip(self) -> None:
        pool = AsyncMock()
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        result = await coll.load_for_groups([])
        assert result == []
        pool.fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_assignment_dataclass(self) -> None:
        group_id = uuid7()
        role_id = uuid7()
        ns_id = uuid7()
        rows = [
            {
                "assignment_id": uuid7(),
                "role_id": role_id,
                "group_id": group_id,
                "scope_type": "namespace",
                "scope_namespace_id": ns_id,
                "scope_namespace_type": None,
                "scope_customer_id": None,
                "scope_namespace_name": None,
            },
        ]
        pool = AsyncMock()
        pool.fetch.return_value = rows
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        result = await coll.load_for_groups([group_id])
        assert len(result) == 1
        ra = result[0]
        assert isinstance(ra, RoleAssignment)
        assert ra.scope_type == ScopeType.NAMESPACE
        assert ra.scope_namespace_id == ns_id
        assert ra.scope_namespace_name is None

    @pytest.mark.asyncio
    async def test_carries_a_subtree_root_through_to_the_dataclass(self) -> None:
        # a subtree row is invisible to the evaluator unless the loader
        # selects and carries its root; the scope would silently cover
        # nothing.
        group_id = uuid7()
        rows = [
            {
                "assignment_id": uuid7(),
                "role_id": uuid7(),
                "group_id": group_id,
                "scope_type": "subtree",
                "scope_namespace_id": None,
                "scope_namespace_type": None,
                "scope_customer_id": None,
                "scope_namespace_name": "tools.pentest",
            },
        ]
        pool = AsyncMock()
        pool.fetch.return_value = rows
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        result = await coll.load_for_groups([group_id])
        assert len(result) == 1
        ra = result[0]
        assert ra.scope_type == ScopeType.SUBTREE
        assert ra.scope_namespace_name == "tools.pentest"

    def test_the_schema_declares_the_subtree_root_column(self) -> None:
        columns = {column.name for column in RoleAssignmentCollection.schema.columns}
        assert "scope_namespace_name" in columns


class TestNamespaceListIdsUnderName:
    """``NamespaceCollection.list_ids_under_name`` expands a subtree root."""

    @pytest.mark.asyncio
    async def test_returns_the_node_and_its_descendants_only(self) -> None:
        node_id = uuid7()
        child_id = uuid7()
        imposter_id = uuid7()
        unrelated_id = uuid7()
        pool = AsyncMock()
        pool.fetch.return_value = [
            {"namespace_id": node_id, "name": "tools.pentest"},
            {"namespace_id": child_id, "name": "tools.pentest.sqlmap"},
            {"namespace_id": imposter_id, "name": "tools.pentestimposter.sqlmap"},
            {"namespace_id": unrelated_id, "name": "tools.dipp.thing"},
        ]
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        result = await coll.list_ids_under_name("tools.pentest")
        assert result == [node_id, child_id]
        # keyed: the node by name and the byte range of names beneath it, never every namespace
        assert pool.fetch.await_args.args[1:] == (
            ["platform", "customer"],
            "tools.pentest",
            "tools.pentest.",
            "tools.pentest/",
        )

    @pytest.mark.asyncio
    async def test_an_empty_node_expands_to_nothing(self) -> None:
        pool = AsyncMock()
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        assert await coll.list_ids_under_name("") == []
        pool.fetch.assert_not_awaited()


class TestNamespaceListOwnedBy:
    """``NamespaceCollection.list_owned_by`` finds what a namespace owns, or refuses to guess."""

    @pytest.mark.asyncio
    async def test_the_owned_rows_come_back_as_entities(self) -> None:
        child_id, owner_id = uuid7(), uuid7()
        pool = AsyncMock()
        pool.fetch.return_value = [
            {
                "row_scope": "platform",
                "namespace_id": child_id,
                "name": "tools.probe.example.1-0",
                "namespace_type": "tool",
                "owner_namespace": "agents.owner",
                "owner_namespace_id": owner_id,
            },
        ]
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        owned = await coll.list_owned_by(owner_id)
        assert [entity.id for entity in owned] == [child_id]
        # the owner by id, bound after the two row scopes it reads across: never its name
        assert pool.fetch.await_args.args[1:3] == (["platform", "customer"], owner_id)
        assert '"owner_namespace_id"' in pool.fetch.await_args.args[0]

    @pytest.mark.asyncio
    async def test_no_pool_refuses_rather_than_answering_nothing_is_owned(self) -> None:
        """an empty list tells a teardown walker the owner is a leaf; with no pool that is a guess."""
        coll = make_collection(NamespaceCollection, l3_pool=None)
        with pytest.raises(RuntimeError, match="list_owned_by requires an L3 pool"):
            await coll.list_owned_by(uuid7())


class TestNamespaceSchemaInUse:
    """``NamespaceCollection.schema_in_use`` says whether a schema is still named, or refuses to guess."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("named", [True, False])
    async def test_it_answers_what_the_table_says(self, named: bool) -> None:
        pool = AsyncMock()
        # the keyed probe answers one row when a namespace names the schema, none when none does
        pool.fetch.return_value = [{"held": 1}] if named else []
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        assert await coll.schema_in_use("agent_0123") is named
        assert pool.fetch.await_args.args[2] == "agent_0123"

    @pytest.mark.asyncio
    async def test_an_empty_schema_name_is_never_in_use_and_asks_nothing(self) -> None:
        pool = AsyncMock()
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        assert await coll.schema_in_use("") is False
        pool.fetchval.assert_not_awaited()
        pool.fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_pool_refuses_rather_than_answering_the_schema_is_free(self) -> None:
        """``False`` means safe to drop; answering it without looking hands a caller a DROP SCHEMA."""
        coll = make_collection(NamespaceCollection, l3_pool=None)
        with pytest.raises(RuntimeError, match="schema_in_use requires an L3 pool"):
            await coll.schema_in_use("agent_0123")


class TestEnsureGroupRoleAssignment:
    """``RoleAssignmentCollection.ensure_group_role_assignment`` idempotent."""

    @pytest.mark.asyncio
    async def test_returns_existing_id(self) -> None:
        """existing matching row wins; no INSERT; created=False."""
        existing_id = uuid7()
        pool = AsyncMock()
        # the grant's natural-key read (a keyed first page, through fetch) finds it held
        pool.fetch.return_value = [{"assignment_id": existing_id}]
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        assignment_id, created = await coll.ensure_group_role_assignment(
            group_id=uuid7(),
            role_id=uuid7(),
            scope_type="namespace",
            scope_id=uuid7(),
        )
        assert assignment_id == existing_id
        assert created is False
        # the insert goes through fetchval (``ON CONFLICT DO NOTHING RETURNING``),
        # so that is the call that must not happen; and no statement on ANY pool
        # method may be an INSERT, so moving the write to another method still fails.
        pool.fetchval.assert_not_awaited()
        statements = [call.args[0] for call in pool.mock_calls if call.args and isinstance(call.args[0], str)]
        assert statements, "the lookup was not seen; the no-INSERT check below would be vacuous"
        assert not [sql for sql in statements if "INSERT" in sql.upper()], statements

    @pytest.mark.asyncio
    async def test_inserts_new_when_absent(self) -> None:
        """missing row triggers INSERT and returns the id it inserted."""
        pool = AsyncMock()
        pool.fetchrow.return_value = None
        pool.fetch.return_value = []  # no grant held, and the namespace names no customer
        pool.fetchval.side_effect = lambda sql, *args: args[1]
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        coll.invalidate_cache_many = AsyncMock()
        group_id = uuid7()
        assignment_id, created = await coll.ensure_group_role_assignment(
            group_id=group_id,
            role_id=uuid7(),
            scope_type="namespace",
            scope_id=uuid7(),
        )
        assert isinstance(assignment_id, UUID)
        assert created is True
        insert_sql = pool.fetchval.await_args_list[0].args[0]
        assert "ON CONFLICT DO NOTHING" in insert_sql
        assert pool.fetchval.await_count == 1
        # the inserted row is announced, naming its group, in one advance
        coll.invalidate_cache_many.assert_awaited_once_with(
            [("customer", assignment_id)], rows=[{"group_id": group_id}]
        )

    @pytest.mark.asyncio
    async def test_a_lost_race_answers_the_row_that_won(self) -> None:
        """the insert absorbed by the natural-key index: the winner is read back, created=False."""
        winner = uuid7()
        rereads: list[tuple[Any, ...]] = []

        async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
            # the natural-key read finds none held (nor a namespace customer); the winner read finds the winner
            if '"date_granted"' in sql:
                rereads.append((sql, *args))
                return [{"row_scope": "platform", "assignment_id": winner, "date_granted": None}]
            return []

        pool = AsyncMock()
        pool.fetch.side_effect = fetch
        pool.fetchval.side_effect = [None]
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        coll.invalidate_cache_many = AsyncMock()
        group_id, role_id, scope_id = uuid7(), uuid7(), uuid7()
        assignment_id, created = await coll.ensure_group_role_assignment(
            group_id=group_id,
            role_id=role_id,
            scope_type="namespace",
            scope_id=scope_id,
            managed_by="bootstrap",
        )
        assert (assignment_id, created) == (winner, False)
        (reread,) = rereads
        sql, *args = reread
        # the winner is read in either row scope (the natural-key index that absorbed ours spans both), by the grant
        assert '"row_scope" = ANY($1' in sql, sql
        # the scope written as the literal its natural-key index's predicate names (WHERE scope_type = 'namespace'),
        # so a generic plan proves the predicate; every other pin bound
        assert "\"scope_type\" = 'namespace'" in sql, sql
        assert args[1:] == [group_id, role_id, scope_id, "bootstrap"]
        assert sorted(args[0]) == ["customer", "platform"]
        # through the broker the absorbed insert still advanced the table: the winner is announced
        coll.invalidate_cache_many.assert_awaited_once_with([("platform", winner)], rows=[{"group_id": group_id}])

    @pytest.mark.asyncio
    async def test_an_absorbed_insert_with_no_winner_is_not_reported_as_found(self) -> None:
        """a conflict on something other than the grant is raised, never answered as the grant."""
        pool = AsyncMock()
        pool.fetch.return_value = []  # every read finds none, the winner read too
        pool.fetchval.side_effect = [None]
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        with pytest.raises(RuntimeError, match="no row holds that grant"):
            await coll.ensure_group_role_assignment(
                group_id=uuid7(),
                role_id=uuid7(),
                scope_type="namespace",
                scope_id=uuid7(),
            )

    @pytest.mark.asyncio
    async def test_a_yugabyte_conflict_on_the_insert_answers_the_winner(self) -> None:
        """Flips if YugabyteDB's SerializationError on a racing insert escapes the ensure (every hub replica ensures
        the same grant at deploy): the insert is tried again, absorbed by the winner's row, and the winner answered."""
        winner = uuid7()

        async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
            # the natural-key read finds none held (nor a namespace customer); the winner read finds the winner
            if '"date_granted"' in sql:
                return [{"row_scope": "customer", "assignment_id": winner, "date_granted": None}]
            return []

        pool = AsyncMock()
        pool.fetch.side_effect = fetch
        pool.fetchval.side_effect = [asyncpg.SerializationError("conflict with concurrently committed data"), None]
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        coll.invalidate_cache_many = AsyncMock()
        group_id = uuid7()
        assignment_id, created = await coll.ensure_group_role_assignment(
            group_id=group_id, role_id=uuid7(), scope_type="namespace", scope_id=uuid7(), managed_by="bootstrap"
        )
        assert (assignment_id, created) == (winner, False)
        assert pool.fetchval.await_count == 2
        coll.invalidate_cache_many.assert_awaited_once_with([("customer", winner)], rows=[{"group_id": group_id}])

    @pytest.mark.asyncio
    async def test_a_conflict_that_never_clears_is_raised(self) -> None:
        """Flips if a conflict on every attempt is swallowed (the grant would be answered as held, unwritten), or the
        insert is never tried again."""
        pool = AsyncMock()
        pool.fetch.return_value = []
        pool.fetchval.side_effect = asyncpg.SerializationError("conflict with concurrently committed data")
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        coll.invalidate_cache_many = AsyncMock()
        with pytest.raises(asyncpg.SerializationError):
            await coll.ensure_group_role_assignment(
                group_id=uuid7(), role_id=uuid7(), scope_type="namespace", scope_id=uuid7()
            )
        assert pool.fetchval.await_count > 1
        coll.invalidate_cache_many.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_unsupported_scope_type(self) -> None:
        coll = make_collection(
            RoleAssignmentCollection,
            l3_pool=AsyncMock(),
        )
        with pytest.raises(ValueError):
            await coll.ensure_group_role_assignment(
                group_id=uuid7(),
                role_id=uuid7(),
                scope_type="type_customer",
                scope_id=None,
            )

    @pytest.mark.asyncio
    async def test_rejects_namespace_scope_without_id(self) -> None:
        coll = make_collection(
            RoleAssignmentCollection,
            l3_pool=AsyncMock(),
        )
        with pytest.raises(ValueError):
            await coll.ensure_group_role_assignment(
                group_id=uuid7(),
                role_id=uuid7(),
                scope_type="namespace",
                scope_id=None,
            )

    @pytest.mark.asyncio
    async def test_rejects_all_scope_with_id(self) -> None:
        coll = make_collection(
            RoleAssignmentCollection,
            l3_pool=AsyncMock(),
        )
        with pytest.raises(ValueError):
            await coll.ensure_group_role_assignment(
                group_id=uuid7(),
                role_id=uuid7(),
                scope_type="all",
                scope_id=uuid7(),
            )


class TestDeleteByGroupAndScope:
    """``RoleAssignmentCollection.delete_by_group_and_scope``."""

    @pytest.mark.asyncio
    async def test_returns_zero_on_empty_delete(self) -> None:
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        coll.invalidate_cache_many = AsyncMock()
        n = await coll.delete_by_group_and_scope(
            group_id=uuid7(),
            scope_type="namespace",
            scope_id=uuid7(),
        )
        assert n == 0
        # nothing matched, so no DELETE was sent (through the broker one would advance the table
        # with no row to hear) and nothing is announced
        statements = [call.args[0] for call in pool.fetch.await_args_list]
        assert not [sql for sql in statements if "DELETE" in sql.upper()], statements
        coll.invalidate_cache_many.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_count_on_match(self) -> None:
        ids = [uuid7(), uuid7(), uuid7()]
        rows = [{"assignment_id": i} for i in ids]
        pool = AsyncMock()
        pool.fetch.side_effect = [rows, rows]
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        coll.invalidate_cache_many = AsyncMock()
        group_id = uuid7()
        n = await coll.delete_by_group_and_scope(
            group_id=group_id,
            scope_type="namespace",
            scope_id=uuid7(),
        )
        assert n == 3
        # every deleted row announced, naming its group, in one advance
        coll.invalidate_cache_many.assert_awaited_once_with(
            [("customer", i) for i in ids], rows=[{"group_id": group_id}] * 3
        )

    @pytest.mark.asyncio
    async def test_a_row_a_concurrent_delete_took_is_still_announced(self) -> None:
        ids = [uuid7(), uuid7()]
        pool = AsyncMock()
        pool.fetch.side_effect = [[{"assignment_id": i} for i in ids], [{"assignment_id": ids[0]}]]
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        coll.invalidate_cache_many = AsyncMock()
        group_id = uuid7()
        n = await coll.delete_by_group_and_scope(group_id=group_id, scope_type="all", scope_id=None)
        assert n == 1
        keys = coll.invalidate_cache_many.await_args.args[0]
        assert keys == [("platform", ids[0]), ("platform", ids[1])]

    @pytest.mark.asyncio
    async def test_a_revoke_whose_statement_raised_is_still_announced(self) -> None:
        """Flips if a revoke announces its grants only after its statement returns: one that raised may still have
        reached L3, and every pod would keep the grants it marked gone."""
        ids = [uuid7(), uuid7()]
        pool = AsyncMock()
        pool.fetch.side_effect = [[{"assignment_id": i} for i in ids], ConnectionError("lost after the statement")]
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        coll.invalidate_cache_many = AsyncMock()
        group_id = uuid7()
        with pytest.raises(ConnectionError):
            await coll.delete_by_group_and_scope(group_id=group_id, scope_type="all", scope_id=None)
        coll.invalidate_cache_many.assert_awaited_once_with(
            [("platform", i) for i in ids], rows=[{"group_id": group_id}] * 2
        )

    @pytest.mark.asyncio
    async def test_managed_by_filter_appended(self) -> None:
        """``managed_by`` argument adds a fifth predicate."""
        pool = AsyncMock()
        pool.fetch.side_effect = [[{"assignment_id": uuid7()}], []]
        coll = make_collection(RoleAssignmentCollection, l3_pool=pool)
        coll.invalidate_cache_many = AsyncMock()
        await coll.delete_by_group_and_scope(
            group_id=uuid7(),
            scope_type="namespace",
            scope_id=uuid7(),
            managed_by="auto:agent-yaml",
        )
        # a revoke marks its grants gone in place (ROW_STAMPED), never a DELETE: the gone flag and the risen epoch are
        # $1 and $2, so the pins follow from $3; the scope is the literal its partial indexes' predicates name
        delete = pool.fetch.await_args_list[1]
        assert delete.args[0].lstrip().upper().startswith('UPDATE "ROLE_ASSIGNMENTS" SET "GONE" = $1')
        assert "\"scope_type\" = 'namespace'" in delete.args[0]
        assert '"managed_by" = $6' in delete.args[0]
        assert delete.args[-1] == "auto:agent-yaml"


# ---------------------------------------------------------------------------
# NamespaceCollection
# ---------------------------------------------------------------------------


def _namespace_row(
    *,
    customer_id: UUID | None = None,
    namespace_type: str = "workspace",
    name: str = "ws.acme.alpha",
    owner_agent_id: UUID | None = None,
) -> dict[str, Any]:
    """build a fake ``namespaces`` row."""
    now = datetime.now(UTC)
    return {
        "row_scope": "platform" if customer_id is None else "customer",
        "namespace_id": uuid7(),
        "name": name,
        "namespace_type": namespace_type,
        "owner_agent_id": owner_agent_id,
        "customer_id": customer_id,
        "schema_name": None,
        "metadata": None,
        "date_created": now,
        "date_updated": now,
    }


class TestNamespaceCollectionFindById:
    """``NamespaceCollection.find_by_id`` resolves via UNIQUE (id)."""

    @pytest.mark.asyncio
    async def test_returns_entity(self) -> None:
        cid = uuid7()
        row = _namespace_row(customer_id=cid)
        pool = AsyncMock()
        pool.fetch.return_value = [row]
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        result = await coll.find_by_id(row["namespace_id"])
        assert result is not None
        assert result.id == row["namespace_id"]

    @pytest.mark.asyncio
    async def test_returns_none_when_absent(self) -> None:
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        result = await coll.find_by_id(uuid7())
        assert result is None


class TestNamespaceGetByName:
    """``NamespaceCollection.get_by_name`` resolves a unique name."""

    @pytest.mark.asyncio
    async def test_returns_entity(self) -> None:
        cid = uuid7()
        row = _namespace_row(customer_id=cid, name="ws.acme")
        pool = AsyncMock()
        pool.fetch.return_value = [row]
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        result = await coll.get_by_name("ws.acme")
        assert result is not None
        assert result.name == "ws.acme"

    @pytest.mark.asyncio
    async def test_returns_none_when_absent(self) -> None:
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        result = await coll.get_by_name("missing")
        assert result is None


class TestNamespaceGetByNameIsCached:
    """the broker resolves a request's namespace by name on every statement (cobalt dev, 2026-10-29: 56 a
    second against L3); a name resolved once is served from the scan cache until ``namespaces`` is written."""

    @staticmethod
    def _collection(row: dict[str, Any] | None) -> tuple[Any, AsyncMock, ScanCache]:
        # an L1 of its own: the backend's default database is shared by every backend in the process
        cache = ScanCache(SQLiteBackend(f"ns_by_name_{uuid7().hex}"), trusted=lambda _tables: True)
        pool = AsyncMock()
        # the name read (a keyed read_row: fetch) and the row's read by its key (fetchrow) both answer the row
        pool.fetch.return_value = [] if row is None else [row]
        pool.fetchrow.return_value = row
        registry = MagicMock()
        registry.get_l1_backend.return_value = None
        registry.get_l3_pool.return_value = pool
        registry.register.return_value = None
        registry.scan_cache = cache
        config = MagicMock()
        config.collection_flush = "ALWAYS"
        config.collection_flush_tables = ""
        # no NATS: the row is read by its key from L3, where the pod's L1/L2 would serve it
        coll = NamespaceCollection(registry=registry, config=config, nats_client=None)
        return coll, pool, cache

    @staticmethod
    def _by_name(pool: AsyncMock) -> int:
        return sum(1 for call in pool.fetch.await_args_list if 'WHERE t."name" = $1' in call.args[0])

    @pytest.mark.asyncio
    async def test_a_name_resolved_once_is_not_read_by_name_again(self) -> None:
        coll, pool, _ = self._collection(_namespace_row(name="ws.acme"))
        first = await coll.get_by_name("ws.acme")
        second = await coll.get_by_name("ws.acme")
        assert first is not None and second is not None
        assert second.name == "ws.acme" and second.id == first.id
        assert self._by_name(pool) == 1

    @pytest.mark.asyncio
    async def test_a_write_to_namespaces_has_the_name_read_again(self) -> None:
        coll, pool, cache = self._collection(_namespace_row(name="ws.acme"))
        await coll.get_by_name("ws.acme")
        cache.drop_for_table("namespaces")
        await coll.get_by_name("ws.acme")
        assert self._by_name(pool) == 2

    @pytest.mark.asyncio
    async def test_an_absent_name_is_read_every_time(self) -> None:
        """a namespace may be created by SQL no collection write announces, so absence is never held."""
        coll, pool, _ = self._collection(None)
        assert await coll.get_by_name("missing") is None
        assert await coll.get_by_name("missing") is None
        assert self._by_name(pool) == 2

    @pytest.mark.asyncio
    async def test_a_held_name_whose_row_no_longer_carries_it_is_read_by_name(self) -> None:
        row = _namespace_row(name="ws.acme")
        coll, pool, _ = self._collection(row)
        await coll.get_by_name("ws.acme")
        renamed = {**row, "name": "ws.renamed"}

        async def answer(sql: str, *args: Any) -> list[dict[str, Any]]:
            return [] if 'WHERE t."name" = $1' in sql else [renamed]

        pool.fetch.side_effect = answer
        pool.fetchrow.return_value = renamed
        assert await coll.get_by_name("ws.acme") is None
        assert self._by_name(pool) == 2


class TestNamespaceGetByOwnerAndCustomer:
    """``NamespaceCollection.get_by_owner_and_customer`` triple lookup."""

    @pytest.mark.asyncio
    async def test_platform_scope_when_customer_none(self) -> None:
        """``customer_id=None`` queries the platform partition."""
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        await coll.get_by_owner_and_customer(
            namespace_type="shared",
            owner_agent_id=None,
            customer_id=None,
        )
        # row_scope is the first parameter
        assert pool.fetch.await_args.args[1] == "platform"

    @pytest.mark.asyncio
    async def test_customer_scope_when_customer_set(self) -> None:
        cid = uuid7()
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        await coll.get_by_owner_and_customer(
            namespace_type="memory",
            owner_agent_id=uuid7(),
            customer_id=cid,
        )
        assert pool.fetch.await_args.args[1] == "customer"


class TestNamespaceListIdsByCustomerAndType:
    """``list_ids_by_customer_and_type`` returns ids only."""

    @pytest.mark.asyncio
    async def test_returns_list_of_uuids(self) -> None:
        ids = [uuid7(), uuid7()]
        pool = AsyncMock()
        pool.fetch.return_value = [{"namespace_id": i} for i in ids]
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        result = await coll.list_ids_by_customer_and_type(uuid7(), "workspace")
        assert result == ids


class TestNamespaceListIdsByAgentAndType:
    """``list_ids_by_agent_and_type``: the ids of one agent's namespaces of one type, both partitions, by the owner."""

    @staticmethod
    def _namespaces(rows: list[tuple[str, UUID, str, UUID | None]]) -> ThreadedDuckDB:
        """an in-memory ``namespaces`` table holding ``rows``.

        :param rows: each ``(row_scope, namespace_id, namespace_type, owner_agent_id)``
        :ptype rows: list[tuple[str, UUID, str, UUID | None]]
        :return: the table's pool
        :rtype: ThreadedDuckDB
        """
        db = duckdb.connect()
        db.execute(
            "CREATE TABLE namespaces (row_scope TEXT, namespace_id UUID PRIMARY KEY, namespace_type TEXT,"
            " owner_agent_id UUID, gone BOOLEAN DEFAULT FALSE)"
        )
        for row in rows:
            db.execute(
                "INSERT INTO namespaces (row_scope, namespace_id, namespace_type, owner_agent_id) VALUES (?, ?, ?, ?)",
                list(row),
            )
        return ThreadedDuckDB(db)

    @pytest.mark.asyncio
    async def test_the_agents_namespaces_of_the_type_in_both_partitions_and_no_others(self) -> None:
        agent, other_agent = uuid7(), uuid7()
        owned_customer, owned_platform = uuid7(), uuid7()
        pool = self._namespaces(
            [
                ("customer", owned_customer, "workspace", agent),
                ("platform", owned_platform, "workspace", agent),
                ("customer", uuid7(), "agent", agent),  # the agent's, another type
                ("customer", uuid7(), "workspace", other_agent),  # the type, another agent
                ("customer", uuid7(), "workspace", None),  # the type, no owner
            ]
        )
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        assert sorted(await coll.list_ids_by_agent_and_type(agent, "workspace")) == sorted(
            [owned_customer, owned_platform]
        )
        assert await coll.list_ids_by_agent_and_type(uuid7(), "workspace") == []
        assert await coll.list_ids_by_agent_and_type(agent, "tool") == []

    @pytest.mark.asyncio
    async def test_one_statement_by_the_owner_and_both_scopes_reading_ids_only(self) -> None:
        agent = uuid7()
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        assert await coll.list_ids_by_agent_and_type(agent, "workspace") == []
        pool.fetch.assert_awaited_once()
        sql, *params = pool.fetch.await_args.args
        assert sql.startswith('SELECT t."namespace_id" FROM "namespaces"'), sql
        assert '"owner_agent_id" = $2' in sql and '"namespace_type" = $3' in sql, sql
        # both partitions named by key, never the scope left out
        assert params == [["platform", "customer"], agent, "workspace"]

    @pytest.mark.asyncio
    async def test_no_pool_reads_nothing(self) -> None:
        coll = make_collection(NamespaceCollection, l3_pool=None)
        assert await coll.list_ids_by_agent_and_type(uuid7(), "workspace") == []


class TestNamespacePageIds:
    """``page_ids``: every namespace id, a keyset page at a time by id (each page within one partition, its
    primary key's lead pinned: feat/acl-keyed-methods' page, the hub's caller)."""

    @pytest.mark.asyncio
    async def test_pages_by_id(self) -> None:
        ids = sorted([uuid7(), uuid7(), uuid7()])
        pool = AsyncMock()
        pool.fetch.return_value = [{"namespace_id": i} for i in ids]
        coll = make_collection(NamespaceCollection, l3_pool=pool)
        page = await coll.page_ids(limit=2)
        assert [row["namespace_id"] for row in page.rows] == ids[:2]
        assert page.next_cursor is not None
        # by id within the partition the page pins (the primary key's lead)
        assert 'ORDER BY t."namespace_id" ASC LIMIT' in pool.fetch.await_args.args[0]


class TestGroupMemberPageByGroup:
    """``page_by_group``: one group's memberships by its key, a page at a time."""

    @pytest.mark.asyncio
    async def test_pages_the_groups_key_range(self) -> None:
        group_id = uuid7()
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        page = await coll.page_by_group(group_id, limit=10)
        assert page.entities == [] and page.next_cursor is None
        sql = pool.fetch.await_args.args[0]
        # the pinned group is a constant on every row: the page orders by the key alone
        assert sql.endswith('WHERE t."group_id" = $1 AND (NOT t."gone") ORDER BY t."id" ASC LIMIT 11'), sql
        assert pool.fetch.await_args.args[1:] == (group_id,)


class TestGroupMemberCountByGroup:
    """``count_by_group``: how many memberships one group holds, counted by the database by the group."""

    @pytest.mark.asyncio
    async def test_counts_the_groups_memberships_and_no_others(self) -> None:
        group, other = uuid7(), uuid7()
        db = duckdb.connect()
        db.execute("CREATE TABLE group_members (id UUID PRIMARY KEY, group_id UUID, member_type TEXT, member_id UUID)")
        for owner, count in ((group, 3), (other, 2)):
            for _ in range(count):
                db.execute("INSERT INTO group_members VALUES (?, ?, 'user', ?)", [uuid7(), owner, uuid7()])
        coll = make_collection(GroupMemberCollection, l3_pool=ThreadedDuckDB(db))
        assert await coll.count_by_group(group) == 3
        assert await coll.count_by_group(other) == 2
        assert await coll.count_by_group(uuid7()) == 0

    @pytest.mark.asyncio
    async def test_one_statement_by_the_group(self) -> None:
        group = uuid7()
        pool = AsyncMock()
        pool.fetch.return_value = []
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        assert await coll.count_by_group(group) == 0
        pool.fetch.assert_awaited_once()
        sql, *params = pool.fetch.await_args.args
        assert 'FROM "group_members"' in sql and '"group_id" = ANY($1::uuid[])' in sql, sql
        assert params == [[group]]

    @pytest.mark.asyncio
    async def test_no_pool_counts_nothing(self) -> None:
        coll = make_collection(GroupMemberCollection, l3_pool=None)
        assert await coll.count_by_group(uuid7()) == 0


class TestGroupMemberLoadForGroups:
    """``GroupMemberCollection.load_for_groups`` reads a whole level of parent edges at once."""

    @pytest.mark.asyncio
    async def test_empty_input_no_round_trip(self) -> None:
        pool = AsyncMock()
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        assert await coll.load_for_groups([]) == []
        pool.fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_many_children_are_one_read_of_group_edges(self) -> None:
        children = [uuid7(), uuid7(), uuid7()]
        parent, customer = uuid7(), uuid7()
        pool = AsyncMock()
        pool.fetch.return_value = [
            {"group_id": parent, "member_type": "group", "member_id": children[1], "customer_id": customer}
        ]
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        result = await coll.load_for_groups(children)
        assert result == [
            GroupMembership(group_id=parent, member_type=MemberType.GROUP, member_id=children[1], customer_id=customer)
        ]
        pool.fetch.assert_awaited_once()
        sql, member_type, ids = pool.fetch.await_args.args
        assert 't."member_type" = $1' in sql
        assert 't."member_id" = ANY($2::uuid[])' in sql
        assert (member_type, ids) == ("group", children)


class TestGroupMembershipCycleGuard:
    """``membership_would_cycle`` keeps group-in-group edges acyclic.

    a cycle cannot loop resolution -- the read-time walk is depth-capped
    -- but the row is nonsense, and removing one edge of a cycle would
    silently change which grants an entire organization reaches. writers
    call this before inserting a ``member_type='group'`` row.
    """

    @pytest.mark.asyncio
    async def test_a_group_inside_itself_is_a_cycle_with_no_io(self) -> None:
        """self-membership refuses before any pool call."""
        pool = AsyncMock()
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        group = uuid7()
        assert await coll.membership_would_cycle(group_id=group, member_group_id=group) is True
        pool.fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_two_edge_cycle_is_detected(self) -> None:
        """adding A into B when B is already inside A closes the loop."""
        group_a = uuid7()
        group_b = uuid7()
        # the edge that exists: B is a member of A. The candidate insert puts A inside B.
        pool = _GroupEdges({(group_a, group_b)})
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        assert await coll.membership_would_cycle(group_id=group_b, member_group_id=group_a) is True
        # walked up from B by the members' key: B's parents are {A}, the candidate
        assert pool.asked == [[group_b]]

    @pytest.mark.asyncio
    async def test_a_deep_cycle_is_detected_and_an_unrelated_chain_is_not(self) -> None:
        """C inside B inside A: adding A into C closes the loop three edges up; D into C does not."""
        group_a, group_b, group_c, group_d = uuid7(), uuid7(), uuid7(), uuid7()
        pool = _GroupEdges({(group_a, group_b), (group_b, group_c)})
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        assert await coll.membership_would_cycle(group_id=group_c, member_group_id=group_a) is True
        assert await coll.membership_would_cycle(group_id=group_c, member_group_id=group_d) is False

    @pytest.mark.asyncio
    async def test_an_ordinary_edge_is_not_a_cycle(self) -> None:
        """a parent with no group-parents accepts a child cleanly."""
        pool = _GroupEdges(set())
        coll = make_collection(GroupMemberCollection, l3_pool=pool)
        assert await coll.membership_would_cycle(group_id=uuid7(), member_group_id=uuid7()) is False


class _GroupEdges:
    """group-in-group edges ``(parent, child)``, answering only the keyed read of the memberships naming members."""

    def __init__(self, edges: set[tuple[Any, Any]]) -> None:
        self.edges = edges
        self.asked: list[list[Any]] = []

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        # the first page of the memberships naming the members, in the members' order under the rail's cap: one page
        # holds every edge here
        assert sql == (
            'SELECT t."group_id", t."member_type", t."member_id", t."customer_id", t."id" FROM "group_members" AS t'
            ' WHERE t."member_type" = $1 AND t."member_id" = ANY($2::uuid[]) AND (NOT t."gone")'
            ' ORDER BY t."member_id" ASC, t."group_id" ASC, t."id" ASC LIMIT 999'
        ), sql
        member_type, member_ids = params
        assert member_type == "group", params
        self.asked.append(list(member_ids))
        return [
            {"group_id": parent, "member_type": "group", "member_id": child, "customer_id": None, "id": parent}
            for parent, child in self.edges
            if child in member_ids
        ]


class TestSchemasDeclareTheHubTablesDefaults:
    """the schemas carry the defaults the hub migrates onto the access tables (hub v001).

    Found by the hub's live tier-parity gate. A default the schema does not declare is a column a
    save that leaves it out lets the database fill without reading the stored value back.
    ``namespaces.metadata`` keeps its declared ``'{}'::jsonb`` (generated writes leave it out when a
    row does not name it, so an update never clears it) and ``face_rest_declaration`` its ``NULL``,
    for the same reason.
    """

    @pytest.mark.parametrize("collection", [NamespaceCollection, GroupCollection, RoleAssignmentCollection])
    def test_row_scope_defaults_to_customer(self, collection: Any) -> None:
        assert collection.schema.column("row_scope").server_default == "'customer'"

    def test_an_assignment_is_managed_manually_by_default(self) -> None:
        assert RoleAssignmentCollection.schema.column("managed_by").server_default == "'manual'"
