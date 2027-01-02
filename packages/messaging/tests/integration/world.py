"""a customer with people in it, for the directory's tests: who they are, and what each may really do.

What somebody may do is asked of ``agent-acl``'s evaluator with a cache that holds nothing, so a test sees what the rows
say and never what a command meant to write.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import asyncpg

from threetears.agent.acl import AclCache, EvaluationContext, evaluate_decision
from threetears.agent.acl.loaders import CollectionGrantLoader, CollectionMembershipLoader
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.messaging import (
    DirectoryTables,
    Inbox,
    MessageAction,
    MessageDirectory,
    MessageRole,
    Person,
    Space,
    ensure_message_roles,
)

__all__ = ["ALL", "NONE", "FailingConnection", "HalfWay", "World", "directory_on", "new_id", "now", "open_world"]

_WRITE = re.compile(r"\s*(?:/\*.*?\*/\s*)?(?:INSERT|UPDATE|DELETE|WITH)\b", re.IGNORECASE | re.DOTALL)

#: every action there is, and none
ALL = frozenset(MessageAction)
NONE: frozenset[MessageAction] = frozenset()

#: every table a command may write
TABLES = (
    "message_customers",
    "message_spaces",
    "message_names",
    "message_inboxes",
    "message_agents",
    "message_agent_keys",
    "message_person_keys",
    "message_claims",
    "message_conversations",
    "namespaces",
    "groups",
    "group_members",
    "role_assignments",
)


def new_id() -> uuid.UUID:
    """an id no other test has: they share one database, where a repeated one would show a test another's rows.

    :return: the id
    :rtype: uuid.UUID
    """
    return uuid.uuid4()  # prawduct:allow prawduct/test-scope -- tests share a database that outlives a run


def now() -> datetime:
    """the time by which the code under test judges what has run out.

    :return: the time
    :rtype: datetime
    """
    return datetime.now(UTC)  # prawduct:allow prawduct/test-scope -- the code compares it with its own real clock


class HalfWay(Exception):
    """a command's transaction stopped after one of its writes."""


class FailingConnection(asyncpg.Connection):  # type: ignore[misc]  # asyncpg ships no type for its connection class
    """a connection that fails right after its ``fail_at``-th write, once told to: the write has reached the database, as
    when a service is killed in the middle of a command."""

    fail_at: int | None = None

    @classmethod
    def _count(cls, sql: str) -> None:
        if cls.fail_at is not None and _WRITE.match(sql):
            cls.fail_at -= 1
            if cls.fail_at <= 0:
                raise HalfWay(sql[:80])

    async def execute(self, query: str, *args: Any, **options: Any) -> Any:
        answer = await super().execute(query, *args, **options)
        self._count(query)
        return answer

    async def fetch(self, query: str, *args: Any, **options: Any) -> Any:
        answer = await super().fetch(query, *args, **options)
        self._count(query)
        return answer

    async def fetchrow(self, query: str, *args: Any, **options: Any) -> Any:
        answer = await super().fetchrow(query, *args, **options)
        self._count(query)
        return answer

    async def fetchval(self, query: str, *args: Any, **options: Any) -> Any:
        answer = await super().fetchval(query, *args, **options)
        self._count(query)
        return answer


@dataclass(frozen=True)
class World:
    """one customer's directory, its administrator and two people.

    :ivar cache: the access cache the directory was given, as the service's own
    """

    pool: asyncpg.Pool
    tables: DirectoryTables
    roles: Any
    directory: MessageDirectory
    cache: AclCache
    system: Space
    admin: Person
    ann: Person
    bob: Person
    ann_space: Space
    bob_space: Space

    def someone(self) -> Person:
        """a person of this customer nobody has added.

        :return: the person
        :rtype: Person
        """
        return Person(self.admin.customer_id, new_id())

    async def inbox(self, name: str) -> Inbox:
        """the inbox of a readable name.

        :param name: the name
        :ptype name: str
        :return: the inbox
        :rtype: Inbox
        """
        found = await self.directory.inbox_named(self.admin.customer_id, name)
        assert found is not None, name
        return found

    async def may(
        self, on: Inbox | Space, person: Person | None = None, agent: uuid.UUID | None = None
    ) -> frozenset[MessageAction]:
        """what a person, an agent, or an agent for a person may do with an inbox, as the rows say now.

        :param on: the inbox
        :ptype on: Inbox | Space
        :param person: the person
        :ptype person: Person | None
        :param agent: the agent
        :ptype agent: uuid.UUID | None
        :return: the actions
        :rtype: frozenset[MessageAction]
        """
        cache = fresh_cache(self.tables)
        user_id = None if person is None else person.user_id
        return frozenset(
            [
                action
                for action in MessageAction
                if await evaluate_decision(
                    EvaluationContext(namespace=on.namespace, action=action, user_id=user_id, agent_id=agent),
                    cache=cache,
                )
            ]
        )

    async def rows(self) -> dict[str, list[str]]:
        """every row of every table a command may write, so two readings can be compared whole.

        :return: each table's rows
        :rtype: dict[str, list[str]]
        """
        return {
            table: sorted(f"{dict(row)}" for row in await self.pool.fetch(f"SELECT * FROM {table}"))  # noqa: S608
            for table in TABLES
        }

    async def grant(self, group_id: uuid.UUID, role: MessageRole, on: Inbox | Space, *, beneath: bool = False) -> None:
        """a grant made outside the directory's commands.

        :param group_id: the group
        :ptype group_id: uuid.UUID
        :param role: the role
        :ptype role: MessageRole
        :param on: the inbox or space
        :ptype on: Inbox | Space
        :param beneath: whether it is on everything beneath as well
        :ptype beneath: bool
        :return: nothing
        :rtype: None
        """
        async with self.pool.acquire() as conn, CallerTransaction(conn):
            await self.tables.assignments.grant_within(
                conn, group_id=group_id, role_id=self.roles[role], namespace=on.namespace, beneath=beneath
            )


def fresh_cache(tables: DirectoryTables) -> AclCache:
    """an access cache that holds nothing.

    :param tables: the collections it reads
    :ptype tables: DirectoryTables
    :return: the cache
    :rtype: AclCache
    """
    return AclCache(
        membership_loader=CollectionMembershipLoader(tables.members),
        grant_loader=CollectionGrantLoader(tables.assignments, tables.roles, tables.groups),
    )


async def directory_on(pool: asyncpg.Pool) -> tuple[DirectoryTables, Any, AclCache, MessageDirectory]:
    """a directory with collections of its own, as each process of a service has.

    :param pool: the pool
    :ptype pool: asyncpg.Pool
    :return: its collections, its roles, its shared cache and itself
    :rtype: tuple[DirectoryTables, Any, AclCache, MessageDirectory]
    """
    registry = CollectionRegistry()
    registry.configure(l3_pool=pool, kv_key_scope=f"messaging-{new_id().hex[-8:]}")
    config = DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")
    tables = DirectoryTables.over(registry, config)
    roles = await ensure_message_roles(tables.roles)
    cache = fresh_cache(tables)
    return tables, roles, cache, MessageDirectory(tables, roles, cache)


async def open_world(pool: asyncpg.Pool) -> World:
    """a customer set up, with an administrator and two people.

    :param pool: the pool
    :ptype pool: asyncpg.Pool
    :return: the customer
    :rtype: World
    """
    tables, roles, cache, directory = await directory_on(pool)
    customer = new_id()
    admin, ann, bob = (Person(customer, new_id()) for _ in range(3))
    system = await directory.set_up_customer(customer, {admin.user_id: "root"})
    ann_space = await directory.add_person(ann, "ann")
    bob_space = await directory.add_person(bob, "bob")
    return World(pool, tables, roles, directory, cache, system, admin, ann, bob, ann_space, bob_space)
