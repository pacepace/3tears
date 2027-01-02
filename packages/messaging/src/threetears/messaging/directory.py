"""the directory's commands: add a person or an agent, make or rename an inbox, decide who works it and who may contact it.

Who may do what is ``agent-acl``'s: every right is a grant to a group, and a command writes groups, memberships and grants
beside the directory's own rows. What this module adds is who may write them.

- **Every command says who gives it,** and refuses someone not in charge of the inbox or space. An id of another customer's,
  an id nobody has and one the caller may not touch get the same refusal.
- **Nobody gives more than they hold.** A grant on a whole space is held to what the caller holds on everything in it, later
  inboxes included (:func:`~threetears.agent.acl.delegation.resolve_held_beneath`).
- **A command is one transaction.** It writes all its rows or none.
- **Two commands of one customer never pass each other.** A command reads the customer's row, checks, and saves that row over
  the version it read as the first write of its transaction. When another command got in between, it starts again, checks
  included. Without this, someone could be let in by a manager whose own right was taken away a moment before.
- **The checks read the database,** through a cache made for the one command. The service's shared cache is told of the change
  once the transaction has ended, never before: told earlier, it would read the old rows again and keep them.

A write to the access tables that is not one of these commands takes no part in that order.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, Self
from uuid import UUID, uuid7

from threetears.agent.acl import (
    MAX_GROUP_MEMBERSHIP_DEPTH,
    AclCache,
    GroupCollection,
    GroupMemberCollection,
    HeldPermissions,
    MemberType,
    Namespace,
    NamespaceCollection,
    PermissionEscalation,
    RoleAssignment,
    RoleAssignmentCollection,
    RoleCollection,
    ScopeType,
    enforce_within_held_permissions,
    held_actions_on,
    resolve_held_beneath,
)
from threetears.agent.acl.loaders import CollectionGrantLoader, CollectionMembershipLoader
from threetears.agent.acl.write_eviction import evict_after_rbac_write
from threetears.conversations.requests import AuditSink
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import SchemaBackedCollection
from threetears.core.config import CoreConfig
from threetears.core.keyed import Sort, keyset_page, read_by
from threetears.observe import get_logger

from threetears.messaging.audit import Act, Recording, audited
from threetears.messaging.collections import (
    DirectoryCollection,
    MessageAgentKeysCollection,
    MessageAgentsCollection,
    MessageClaimsCollection,
    MessageConversationsCollection,
    MessageCustomersCollection,
    MessageInboxesCollection,
    MessageNamesCollection,
    MessagePersonKeysCollection,
    MessageSpacesCollection,
)
from threetears.messaging.model import Agent, DirectoryRefused, Grant, Inbox, Person, Refusal, Space
from threetears.messaging.permissions import (
    MESSAGE_NAMESPACE_TYPE,
    MessageAction,
    MessageRole,
    named_id,
    stored_name,
)
from threetears.messaging.rows import add_row, again, change_row, person_key_rows, person_row

__all__ = ["DirectoryTables", "MessageDirectory"]

log = get_logger(__name__)

#: the name of the space system agents are in, which no person may have
_SYSTEM: Final[str] = "system"

#: a readable name: short, lower case, and safe to type after an ``@`` or in a command
_NAME: Final[re.Pattern[str]] = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?")

#: the actions that only reach somebody: a group given no more than these may be joined with no say from their inbox's side
_ONLY_SENDS: Final[frozenset[str]] = frozenset({MessageAction.SEND, MessageAction.ASK_APPROVAL})

#: the roles a command may give. Working an inbox is being in its workers' group, never a grant to another group
_GIVEN: Final[tuple[MessageRole, ...]] = (
    MessageRole.SENDER,
    MessageRole.READER,
    MessageRole.APPROVER,
    MessageRole.MANAGER,
)

#: the roles only people are given: an agent approves nothing and is in charge of nothing
_FOR_PEOPLE: Final[frozenset[MessageRole]] = frozenset({MessageRole.APPROVER, MessageRole.MANAGER})


@dataclass(frozen=True, slots=True)
class DirectoryTables:
    """the collections a command reads and writes: the directory's own and the access tables', all on one database."""

    customers: MessageCustomersCollection
    spaces: MessageSpacesCollection
    names: MessageNamesCollection
    inboxes: MessageInboxesCollection
    agents: MessageAgentsCollection
    keys: MessageAgentKeysCollection
    person_keys: MessagePersonKeysCollection
    claims: MessageClaimsCollection
    conversations: MessageConversationsCollection
    namespaces: NamespaceCollection
    groups: GroupCollection
    members: GroupMemberCollection
    roles: RoleCollection
    assignments: RoleAssignmentCollection

    @classmethod
    def over(cls, registry: CollectionRegistry, config: CoreConfig, nats_client: Any = None) -> Self:
        """every collection made on one registry, for a service that has none of its own.

        :param registry: the registry, its L3 pool on the schema holding the tables
        :ptype registry: CollectionRegistry
        :param config: the configuration, which must write through
        :ptype config: CoreConfig
        :param nats_client: the NATS client, or ``None``
        :ptype nats_client: Any
        :return: the collections
        :rtype: Self
        """
        return cls(
            customers=MessageCustomersCollection(registry, config, nats_client),
            spaces=MessageSpacesCollection(registry, config, nats_client),
            names=MessageNamesCollection(registry, config, nats_client),
            inboxes=MessageInboxesCollection(registry, config, nats_client),
            agents=MessageAgentsCollection(registry, config, nats_client),
            keys=MessageAgentKeysCollection(registry, config, nats_client),
            person_keys=MessagePersonKeysCollection(registry, config, nats_client),
            claims=MessageClaimsCollection(registry, config, nats_client),
            conversations=MessageConversationsCollection(registry, config, nats_client),
            namespaces=NamespaceCollection(registry, config, nats_client),
            groups=GroupCollection(registry, config, nats_client),
            members=GroupMemberCollection(registry, config, nats_client),
            roles=RoleCollection(registry, config, nats_client),
            assignments=RoleAssignmentCollection(registry, config, nats_client),
        )


@dataclass(frozen=True, slots=True)
class _Member:
    """a person or an agent, as a group's member."""

    kind: MemberType
    id: UUID


def _user(user_id: UUID) -> _Member:
    """a person as a member.

    :param user_id: the person
    :ptype user_id: UUID
    :return: the member
    :rtype: _Member
    """
    return _Member(MemberType.USER, user_id)


def _agent(agent_id: UUID) -> _Member:
    """an agent as a member.

    :param agent_id: the agent
    :ptype agent_id: UUID
    :return: the member
    :rtype: _Member
    """
    return _Member(MemberType.AGENT, agent_id)


def _act(name: str, caller: Person, **about: Any) -> Act:
    """a command as the audit trail names it.

    :param name: the command
    :ptype name: str
    :param caller: who gives it
    :ptype caller: Person
    :param about: the ids it is about, by :class:`~threetears.messaging.audit.Act`'s fields
    :ptype about: Any
    :return: it
    :rtype: Act
    """
    return Act(name=name, customer_id=caller.customer_id, by_user=caller.user_id, **about)


def _not_yours() -> DirectoryRefused:
    """the one refusal for what the caller is not in charge of, whether it exists or not.

    :return: the refusal
    :rtype: DirectoryRefused
    """
    return DirectoryRefused(Refusal.NOT_YOURS, "there is no such inbox, space or agent, or you are not in charge of it")


def _nobody() -> DirectoryRefused:
    """the refusal of naming somebody who is not in the directory.

    :return: the refusal
    :rtype: DirectoryRefused
    """
    return DirectoryRefused(Refusal.NOBODY, "nobody here has that id")


def _checked(name: str) -> str:
    """``name``, refused unless it can be a readable name.

    :param name: the name
    :ptype name: str
    :return: the name
    :rtype: str
    :raises DirectoryRefused: when it cannot
    """
    if _NAME.fullmatch(name) is None:
        raise DirectoryRefused(
            Refusal.BAD_NAME,
            "a name is 1 to 64 lower-case letters, digits, dots, dashes and underscores, and starts and ends with a letter"
            " or digit",
        )
    return name


def _not_set_up() -> DirectoryRefused:
    """the refusal of a customer with no directory.

    :return: the refusal
    :rtype: DirectoryRefused
    """
    return DirectoryRefused(Refusal.NOT_SET_UP, "this customer has no directory yet")


class _CustomerReading:
    """what one try of a command reads to decide: the database itself, never a row some cache still holds."""

    def __init__(self, tables: DirectoryTables, customer_id: UUID) -> None:
        """read for one customer.

        :param tables: the collections
        :ptype tables: DirectoryTables
        :param customer_id: the customer
        :ptype customer_id: UUID
        """
        self.tables = tables
        self.customer_id = customer_id
        self.cache = AclCache(
            membership_loader=CollectionMembershipLoader(tables.members),
            grant_loader=CollectionGrantLoader(tables.assignments, tables.roles, tables.groups),
        )

    async def customer(self) -> dict[str, Any] | None:
        """the customer's own row: its system space and the version its commands take turns on.

        :return: the row, or ``None`` for a customer not set up
        :rtype: dict[str, Any] | None
        """
        customers = self.tables.customers
        found = await read_by(customers.required_l3_pool, "message_customers", by={"customer_id": self.customer_id})
        return next(iter(customers.coerced(found)), None)

    async def names_id(self, name: str) -> UUID | None:
        """what a readable name was given to, now or before.

        :param name: the name
        :ptype name: str
        :return: the space's or inbox's id, or ``None`` for a name nobody had
        :rtype: UUID | None
        """
        names = self.tables.names
        found = await read_by(
            names.required_l3_pool, "message_names", by={"customer_id": self.customer_id, "name": name}
        )
        return next((row["names_id"] for row in names.coerced(found)), None)

    async def keys_of(self, agent_id: UUID) -> list[dict[str, Any]]:
        """an agent's keys that were not revoked.

        :param agent_id: the agent
        :ptype agent_id: UUID
        :return: their rows
        :rtype: list[dict[str, Any]]
        """
        keys = self.tables.keys
        found = await read_by(
            keys.required_l3_pool, "message_agent_keys", by={"customer_id": self.customer_id, "agent_id": agent_id}
        )
        return [row for row in keys.coerced(found) if row["date_revoked"] is None]

    async def space(self, space_id: UUID) -> Space | None:
        """a space of this customer.

        :param space_id: the space
        :ptype space_id: UUID
        :return: the space, or ``None``
        :rtype: Space | None
        """
        found = await _space_rows(self.tables, self.tables.spaces.required_l3_pool, self.customer_id, space_id)
        return next(map(Space.from_row, found), None)

    async def inbox(self, inbox_id: UUID) -> Inbox | None:
        """an inbox of this customer.

        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :return: the inbox, or ``None``
        :rtype: Inbox | None
        """
        found = await _inbox_rows(self.tables, self.tables.inboxes.required_l3_pool, self.customer_id, inbox_id)
        return next(map(Inbox.from_row, found), None)

    async def place(self, namespace_id: UUID) -> Space | Inbox | None:
        """the space or inbox an id names.

        :param namespace_id: the id
        :ptype namespace_id: UUID
        :return: it, or ``None``
        :rtype: Space | Inbox | None
        """
        return await self.space(namespace_id) or await self.inbox(namespace_id)

    async def agent(self, agent_id: UUID) -> Agent | None:
        """an agent of this customer that was not removed.

        :param agent_id: the agent
        :ptype agent_id: UUID
        :return: the agent, or ``None``
        :rtype: Agent | None
        """
        found = await _agent_rows(self.tables, self.tables.agents.required_l3_pool, self.customer_id, agent_id)
        return next((agent for agent in map(Agent.from_row, found) if not agent.removed), None)

    async def person(self, user_id: UUID) -> Space | None:
        """a person's space, theirs even when they were removed.

        :param user_id: the person
        :ptype user_id: UUID
        :return: their space, or ``None`` for someone never added
        :rtype: Space | None
        """
        row = await person_row(self.tables.spaces, self.customer_id, user_id)
        return None if row is None else Space.from_row(row)

    async def agents_of(self, user_id: UUID) -> list[Agent]:
        """the agents a person owns that were not removed.

        :param user_id: the person
        :ptype user_id: UUID
        :return: the agents
        :rtype: list[Agent]
        """
        agents = self.tables.agents
        found = await read_by(
            agents.required_l3_pool, "message_agents", by={"customer_id": self.customer_id, "owner_user_id": user_id}
        )
        return [agent for agent in map(Agent.from_row, agents.coerced(found)) if not agent.removed]

    async def members(self, group_id: UUID) -> frozenset[_Member]:
        """who is in a group.

        :param group_id: the group
        :ptype group_id: UUID
        :return: its members
        :rtype: frozenset[_Member]
        """
        found = await self.tables.members.members_of_groups([group_id])
        return frozenset(_Member(member.member_type, member.member_id) for member in found)

    async def held(self, caller: Person, on: Space | Inbox, resource_types: Iterable[str] = ()) -> HeldPermissions:
        """what a person holds on an inbox, or on a space and everything in it, later inboxes included.

        :param caller: the person
        :ptype caller: Person
        :param on: the inbox or space
        :ptype on: Space | Inbox
        :param resource_types: namespace types asked about besides ``message``
        :ptype resource_types: Iterable[str]
        :return: what they hold
        :rtype: HeldPermissions
        """
        if isinstance(on, Space):
            return await resolve_held_beneath(
                node=on.namespace,
                resource_types={MESSAGE_NAMESPACE_TYPE, *resource_types},
                user_id=caller.user_id,
                agent_id=None,
                cache=self.cache,
            )
        actions, trails = await held_actions_on(
            namespaces=[on.namespace], user_id=caller.user_id, agent_id=None, cache=self.cache
        )
        return HeldPermissions(
            actions_by_resource_type={MESSAGE_NAMESPACE_TYPE: actions}, trails=trails, namespace_count=1
        )

    async def manages(self, caller: Person, on: Space | Inbox | None) -> bool:
        """whether a person is in charge of an inbox, or of a whole space.

        :param caller: the person
        :ptype caller: Person
        :param on: the inbox or space; nobody is in charge of ``None``
        :ptype on: Space | Inbox | None
        :return: whether they are
        :rtype: bool
        """
        if on is None or on.customer_id != caller.customer_id:
            return False
        held = (await self.held(caller, on)).actions_by_resource_type[MESSAGE_NAMESPACE_TYPE]
        return MessageAction.MANAGE in held

    async def stays_in_charge(self, caller: Person, system: Space, gone: Callable[[RoleAssignment], bool]) -> None:
        """refuse a command that would leave its caller no longer in charge of ``system``.

        Each command that can end somebody's being in charge of it asks this, so there is always one left: whoever gave it.

        :param caller: who gives the command
        :ptype caller: Person
        :param system: the ``system`` space
        :ptype system: Space
        :param gone: whether the command takes a grant back
        :ptype gone: Callable[[RoleAssignment], bool]
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when it would
        """
        for trail in (await self.held(caller, system)).trails:
            # a grant on the space's own row alone is not being in charge of it, as in ``manages``
            reaches = trail.assignment.scope_type != ScopeType.NAMESPACE
            if reaches and MessageAction.MANAGE in trail.contributed_actions and not gone(trail.assignment):
                return
        raise DirectoryRefused(
            Refusal.LAST_ADMINISTRATOR,
            "you would no longer be an administrator, and there must always be one: another administrator can do this",
        )

    async def may_give(self, caller: Person, role: MessageRole, role_id: UUID, on: Space | Inbox) -> None:
        """refuse a grant of more than its giver holds, whatever the role's row allows now.

        :param caller: who gives it
        :ptype caller: Person
        :param role: the role
        :ptype role: MessageRole
        :param role_id: its id
        :ptype role_id: UUID
        :param on: the inbox or space
        :ptype on: Space | Inbox
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they do not hold all of it
        """
        found = await self.tables.roles.get_many((role_id,))
        if not found:
            raise DirectoryRefused.beyond(role, on.name)
        permissions = found[0].permissions
        try:
            enforce_within_held_permissions(permissions, await self.held(caller, on, permissions))
        except PermissionEscalation as refused:
            raise DirectoryRefused.beyond(role, on.name) from refused

    async def may_widen(self, caller: Person, inbox: Inbox) -> None:
        """refuse adding somebody new to an inbox's workers when those do more than send to another the caller is not in charge of.

        Whoever joins gets all the workers' group has, and all that any group it is in has. What it has on the inbox itself
        was settled by who is in charge of that. Only inboxes and spaces count: what a host granted the group on things of
        its own is the host's to guard.

        :param caller: who adds somebody
        :ptype caller: Person
        :param inbox: the inbox
        :ptype inbox: Inbox
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they do
        """
        groups = {inbox.workers_group_id}
        level = groups
        for _ in range(MAX_GROUP_MEMBERSHIP_DEPTH):
            level = {row.group_id for row in await self.tables.members.load_for_groups(tuple(level))} - groups
            if not level:
                break
            groups = groups | level
        grants = await self.tables.assignments.load_for_groups(tuple(groups))
        roles = {role.id: role for role in await self.tables.roles.get_many(tuple({g.role_id for g in grants}))}
        for grant in grants:
            role = roles.get(grant.role_id)
            if role is None or role.actions_for(MESSAGE_NAMESPACE_TYPE) <= _ONLY_SENDS:
                continue
            if grant.scope_namespace_id == inbox.inbox_id:
                continue
            if grant.scope_type == ScopeType.NAMESPACE and grant.scope_namespace_id is not None:
                known = await self.tables.namespaces.find_by_id(grant.scope_namespace_id)
                if known is None or known.namespace_type != MESSAGE_NAMESPACE_TYPE:
                    continue
                on = await self.place(grant.scope_namespace_id)
            elif grant.scope_type == ScopeType.SUBTREE:
                on = await self.named(grant.scope_namespace_name)
            else:
                on = None
            # a grant on the space's own row alone reaches none of its inboxes, so being in charge of the space covers it
            if not await self.manages(caller, on):
                raise DirectoryRefused(
                    Refusal.BEYOND_YOURS,
                    "the people and agents working this inbox can do more than send to an inbox you are not in charge of,"
                    " and whoever you add could too",
                )

    async def named(self, name: str | None) -> Space | Inbox | None:
        """the space or inbox of this customer a stored name is of.

        :param name: the stored name
        :ptype name: str | None
        :return: it, or ``None``
        :rtype: Space | Inbox | None
        """
        last = named_id(name)
        found = None if last is None else await self.place(last)
        return found if found is not None and found.namespace.name == name else None


async def _space_rows(tables: DirectoryTables, conn: Any, customer_id: UUID, space_id: UUID) -> list[dict[str, Any]]:
    """a space's row, read on a pool or in a transaction.

    :param tables: the collections
    :ptype tables: DirectoryTables
    :param conn: what to read on
    :ptype conn: Any
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param space_id: the space
    :ptype space_id: UUID
    :return: the row, or none
    :rtype: list[dict[str, Any]]
    """
    found = await read_by(conn, "message_spaces", by={"customer_id": customer_id, "space_id": space_id})
    return tables.spaces.coerced(found)


async def _inbox_rows(tables: DirectoryTables, conn: Any, customer_id: UUID, inbox_id: UUID) -> list[dict[str, Any]]:
    """an inbox's row, read on a pool or in a transaction.

    :param tables: the collections
    :ptype tables: DirectoryTables
    :param conn: what to read on
    :ptype conn: Any
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param inbox_id: the inbox
    :ptype inbox_id: UUID
    :return: the row, or none
    :rtype: list[dict[str, Any]]
    """
    found = await read_by(conn, "message_inboxes", by={"customer_id": customer_id, "inbox_id": inbox_id})
    return tables.inboxes.coerced(found)


async def _agent_rows(tables: DirectoryTables, conn: Any, customer_id: UUID, agent_id: UUID) -> list[dict[str, Any]]:
    """an agent's row, read on a pool or in a transaction.

    :param tables: the collections
    :ptype tables: DirectoryTables
    :param conn: what to read on
    :ptype conn: Any
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param agent_id: the agent
    :ptype agent_id: UUID
    :return: the row, or none
    :rtype: list[dict[str, Any]]
    """
    found = await read_by(conn, "message_agents", by={"customer_id": customer_id, "agent_id": agent_id})
    return tables.agents.coerced(found)


class _Writing:
    """one command's writes, on its transaction's connection, and what the shared cache must forget once it ends."""

    def __init__(
        self, tables: DirectoryTables, roles: Mapping[MessageRole, UUID], customer_id: UUID, conn: Any
    ) -> None:
        """write for one customer.

        :param tables: the collections
        :ptype tables: DirectoryTables
        :param roles: each role's id
        :ptype roles: Mapping[MessageRole, UUID]
        :param customer_id: the customer
        :ptype customer_id: UUID
        :param conn: the transaction's connection
        :ptype conn: Any
        """
        self.tables = tables
        self.roles = roles
        self.customer_id = customer_id
        self.conn = conn
        self.now = datetime.now(UTC)
        self.members: tuple[_Member, ...] = ()
        self.groups: tuple[UUID, ...] = ()

    async def add(self, collection: SchemaBackedCollection[Any], **row: Any) -> None:
        """write a new row of this customer.

        :param collection: the table's collection
        :ptype collection: SchemaBackedCollection[Any]
        :param row: its columns, the customer and the dates aside
        :ptype row: Any
        :return: nothing
        :rtype: None
        """
        await add_row(self.conn, collection, self.customer_id, **row)

    async def change(self, collection: DirectoryCollection, row: Mapping[str, Any], **to: Any) -> None:
        """change a row, if it is still what was read.

        :param collection: the table's collection
        :ptype collection: DirectoryCollection
        :param row: the row as it was read, its ``date_updated`` included
        :ptype row: Mapping[str, Any]
        :param to: the columns changed
        :ptype to: Any
        :return: nothing
        :rtype: None
        :raises ConcurrentModificationError: when it was changed since
        """
        await change_row(self.conn, collection, row, **to)

    async def change_inbox(self, inbox_id: UUID, **to: Any) -> None:
        """change an inbox's row.

        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param to: the columns changed
        :ptype to: Any
        :return: nothing
        :rtype: None
        """
        for row in await _inbox_rows(self.tables, self.conn, self.customer_id, inbox_id):
            await self.change(self.tables.inboxes, row, **to)

    async def name(self, name: str, names_id: UUID) -> None:
        """give a readable name, for good.

        :param name: the name
        :ptype name: str
        :param names_id: the space or inbox it is given to
        :ptype names_id: UUID
        :return: nothing
        :rtype: None
        """
        await self.add(self.tables.names, name=name, names_id=names_id)

    async def group(self, name: str, *members: _Member) -> UUID:
        """make a group.

        :param name: its name
        :ptype name: str
        :param members: who is in it
        :ptype members: _Member
        :return: its id
        :rtype: UUID
        """
        group_id = uuid7()
        await self.add(self.tables.groups, group_id=group_id, name=name, description="")
        self.groups = (*self.groups, group_id)
        for member in members:
            await self.join(group_id, member)
        return group_id

    async def namespace(self, namespace: Namespace) -> None:
        """write a space's or an inbox's namespace. No agent owns it: one that did would hold every right on it.

        :param namespace: the namespace
        :ptype namespace: Namespace
        :return: nothing
        :rtype: None
        """
        await self.add(
            self.tables.namespaces,
            namespace_id=namespace.id,
            name=namespace.name,
            namespace_type=namespace.namespace_type,
            owner_agent_id=None,
            owner_namespace=None,
            owner_namespace_id=None,
            schema_name=None,
            metadata={},
        )

    async def _membership(self, group_id: UUID, member: _Member) -> list[UUID]:
        """the rows that put a member in a group.

        :param group_id: the group
        :ptype group_id: UUID
        :param member: the member
        :ptype member: _Member
        :return: their ids
        :rtype: list[UUID]
        """
        rows = await read_by(
            self.conn,
            "group_members",
            by={"group_id": group_id, "member_type": member.kind.value, "member_id": member.id},
            columns=("id",),
        )
        return [UUID(f"{row['id']}") for row in rows]

    async def join(self, group_id: UUID, member: _Member) -> None:
        """put somebody in a group, once.

        :param group_id: the group
        :ptype group_id: UUID
        :param member: who
        :ptype member: _Member
        :return: nothing
        :rtype: None
        """
        if await self._membership(group_id, member):
            return
        await self.add(
            self.tables.members,
            id=uuid7(),
            group_id=group_id,
            member_type=member.kind.value,
            member_id=member.id,
            date_added=self.now,
        )
        self.members = (*self.members, member)

    async def leave(self, group_id: UUID, member: _Member) -> None:
        """take somebody out of a group.

        :param group_id: the group
        :ptype group_id: UUID
        :param member: who
        :ptype member: _Member
        :return: nothing
        :rtype: None
        """
        for row_id in await self._membership(group_id, member):
            await self.tables.members.delete((group_id, row_id), conn=self.conn)
        self.members = (*self.members, member)

    async def grant(
        self, group_id: UUID, role: MessageRole, on: Namespace, *, beneath: bool, granted_by: UUID | None = None
    ) -> None:
        """give a group a role.

        :param group_id: the group
        :ptype group_id: UUID
        :param role: the role
        :ptype role: MessageRole
        :param on: the inbox's or space's namespace
        :ptype on: Namespace
        :param beneath: whether it is on everything beneath as well: a space's
        :ptype beneath: bool
        :param granted_by: who gives it; ``None`` for what the service sets up itself
        :ptype granted_by: UUID | None
        :return: nothing
        :rtype: None
        """
        await self.tables.assignments.grant_within(
            self.conn,
            group_id=group_id,
            role_id=self.roles[role],
            namespace=on,
            beneath=beneath,
            granted_by=granted_by,
        )
        self.groups = (*self.groups, group_id)

    async def make_space(self, name: str, owner: UUID | None, managers: Collection[UUID]) -> Space:
        """write a space: its namespace, its groups and their grants.

        :param name: its readable name
        :ptype name: str
        :param owner: whose it is; ``None`` for ``system``, which has no group of agents
        :ptype owner: UUID | None
        :param managers: who is in charge of it
        :ptype managers: Collection[UUID]
        :return: the space
        :rtype: Space
        """
        space_id = uuid7()
        stored = stored_name(space_id)
        space = Space(
            customer_id=self.customer_id,
            space_id=space_id,
            name=name,
            owner_user_id=owner,
            managers_group_id=await self.group(f"{stored}.managers", *map(_user, sorted(managers))),
            agents_group_id=None if owner is None else await self.group(f"{stored}.agents"),
            removed=False,
        )
        await self.name(name, space_id)
        await self.namespace(space.namespace)
        await self.add(
            self.tables.spaces,
            space_id=space_id,
            kind=_SYSTEM if owner is None else "person",
            name=name,
            owner_user_id=owner,
            managers_group_id=space.managers_group_id,
            agents_group_id=space.agents_group_id,
            date_removed=None,
        )
        await self.grant(space.managers_group_id, MessageRole.MANAGER, space.namespace, beneath=True)
        if space.agents_group_id is not None:
            await self.grant(space.agents_group_id, MessageRole.SENDER, space.namespace, beneath=True)
        return space

    async def make_person(self, user_id: UUID, name: str) -> Space:
        """write a person: their space, and an inbox of their own name in it that they work.

        :param user_id: the person
        :ptype user_id: UUID
        :param name: their readable name
        :ptype name: str
        :return: their space
        :rtype: Space
        """
        space = await self.make_space(name, user_id, (user_id,))
        await self.make_inbox(space, f"{name}/{name}", _user(user_id))
        return space

    async def make_inbox(self, space: Space, name: str, *workers: _Member) -> Inbox:
        """write an inbox: its namespace, its workers' group and that group's grant.

        :param space: the space it is in
        :ptype space: Space
        :param name: its readable name, the space's first
        :ptype name: str
        :param workers: who works it
        :ptype workers: _Member
        :return: the inbox
        :rtype: Inbox
        """
        inbox_id = uuid7()
        # in an agent's first inbox the owner works it because the agent does
        by_themselves = all(worker.kind == MemberType.USER for worker in workers)
        people = frozenset(worker.id for worker in workers) if by_themselves else frozenset[UUID]()
        inbox = Inbox(
            customer_id=self.customer_id,
            inbox_id=inbox_id,
            space_id=space.space_id,
            name=name,
            workers_group_id=await self.group(f"{stored_name(space.space_id, inbox_id)}.workers", *workers),
            topic=False,
            people_added=people,
        )
        await self.name(name, inbox_id)
        await self.namespace(inbox.namespace)
        await self.add(
            self.tables.inboxes,
            inbox_id=inbox_id,
            space_id=space.space_id,
            name=name,
            workers_group_id=inbox.workers_group_id,
            topic=inbox.topic,
            people_added=sorted(f"{person}" for person in people),
            wake_on_request=inbox.wake_on_request,
            one_agent=inbox.one_agent,
            held_by=None,
            paused_by=None,
            date_retired=None,
        )
        await self.grant(inbox.workers_group_id, MessageRole.WORKER, inbox.namespace, beneath=False)
        return inbox

    async def set_people_added(self, inbox: Inbox, people: frozenset[UUID]) -> None:
        """record who was added to work an inbox themselves.

        :param inbox: the inbox
        :ptype inbox: Inbox
        :param people: the people
        :ptype people: frozenset[UUID]
        :return: nothing
        :rtype: None
        """
        if people != inbox.people_added:
            named = sorted(f"{person}" for person in people)
            await self.change_inbox(inbox.inbox_id, people_added=named)


#: what a command does once its checks passed
type _Work[T] = Callable[[_Writing], Awaitable[T]]


class MessageDirectory:
    """who has which inbox, who works it and who may contact it. See the module for what every command keeps to."""

    def __init__(
        self,
        tables: DirectoryTables,
        roles: Mapping[MessageRole, UUID],
        cache: AclCache,
        *,
        audit: AuditSink | None = None,
        tries: int = 30,
    ) -> None:
        """direct one database's directory.

        :param tables: the collections
        :ptype tables: DirectoryTables
        :param roles: the roles' ids (:func:`~threetears.messaging.permissions.ensure_message_roles`)
        :ptype roles: Mapping[MessageRole, UUID]
        :param cache: the access cache the service decides with, told of each change once it is made
        :ptype cache: AclCache
        :param audit: where each command, done or refused, is recorded; ``None`` for nowhere
        :ptype audit: AuditSink | None
        :param tries: how often a command is tried when others of its customer's get in first. Each round lets at least
            one through
        :ptype tries: int
        """
        self._tables = tables
        self._roles = roles
        self._cache = cache
        self._audit = audit
        self._tries = tries

    async def set_up_customer(self, customer_id: UUID, administrators: Mapping[UUID, str]) -> Space:
        """make a customer's directory, its ``system`` space, and each administrator's own space and inbox. The service's own step: no caller is asked about, so
        nothing a person can reach may call it.

        A customer already set up is left as it is, its administrators included.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param administrators: who is in charge of ``system``, each with their readable name. They are people of the
            directory like any other, so another administrator can remove them
        :ptype administrators: Mapping[UUID, str]
        :return: the ``system`` space
        :rtype: Space
        :raises ValueError: when nobody is named: nobody could ever change ``system``
        :raises DirectoryRefused: when a name cannot be had, or two have the same
        """
        if not administrators:
            raise ValueError("a customer needs an administrator: without one nobody could change its system space")
        names = [_checked(name) for name in administrators.values()]
        for name in names:
            if name == _SYSTEM or names.count(name) > 1:
                raise _taken(name)

        async def once() -> Space | None:
            reading = _CustomerReading(self._tables, customer_id)
            if await reading.customer() is not None:
                return None

            async def work(writing: _Writing) -> Space:
                space = await writing.make_space(_SYSTEM, None, tuple(administrators))
                for user_id, name in administrators.items():
                    await writing.make_person(user_id, name)
                await writing.add(self._tables.customers, system_space_id=space.space_id, commands=1)
                await recording.within(writing.conn, space_id=space.space_id)
                return space

            return await self._write(customer_id, work)

        recording = Recording(self._audit, Act(name="set_up_customer", customer_id=customer_id))
        made = await again(once, tries=self._tries)
        if made is None:
            return await self._system_space(_CustomerReading(self._tables, customer_id))
        await recording.done()
        return made

    async def add_person(self, person: Person, name: str, *, by: Person | None = None) -> Space:
        """give a person their space, their groups and an inbox of their own name.

        The service writes these first grants, as somebody new holds nothing. People add themselves, and an administrator
        adds others. Somebody already added gets the space they have.

        :param person: who
        :ptype person: Person
        :param name: their readable name
        :ptype name: str
        :param by: the administrator who adds them, of the same customer; ``None`` for the person themselves
        :ptype by: Person | None
        :return: their space
        :rtype: Space
        :raises DirectoryRefused: when the name cannot be had, the customer is not set up, they were removed, or ``by`` may not
        """
        caller = by or person
        if caller.customer_id != person.customer_id:
            raise _not_yours()

        async def plan(reading: _CustomerReading, system: Space) -> _Work[Space]:
            if caller != person and not await reading.manages(caller, system):
                raise _not_yours()
            had = await reading.person(person.user_id)
            if had is not None and had.removed:
                raise DirectoryRefused(Refusal.REMOVED, "this person was removed from this directory")
            if had is None:
                await self._free(reading, _checked(name))

            async def work(writing: _Writing) -> Space:
                if had is not None:
                    return had
                return await writing.make_person(person.user_id, name)

            return work

        return await self._command(caller, plan, _act("add_person", caller, user_id=person.user_id))

    async def add_agent(self, caller: Person, name: str, *, system: bool = False, for_session: bool = False) -> Agent:
        """add an agent, with an inbox of its own name.

        The caller's own agent goes in their space and among their agents. A system agent is nobody's, goes in
        ``system``, and only an administrator adds one. Which of the two it is never changes.

        :param caller: who adds it
        :ptype caller: Person
        :param name: its name
        :ptype name: str
        :param system: whether it is a system agent
        :ptype system: bool
        :param for_session: whether a program adds it for a session it makes
        :ptype for_session: bool
        :return: the agent
        :rtype: Agent
        :raises DirectoryRefused: when they may not, or the name cannot be had
        """

        async def plan(reading: _CustomerReading, system_space: Space) -> _Work[Agent]:
            space = system_space if system else await reading.person(caller.user_id)
            if space is None or space.removed or not await reading.manages(caller, space):
                raise _not_yours()
            await reading.may_give(caller, MessageRole.WORKER, self._roles[MessageRole.WORKER], space)
            full = f"{space.name}/{_checked(name)}"
            await self._free(reading, full)
            agent_id = uuid7()

            async def work(writing: _Writing) -> Agent:
                owner = None if system else caller.user_id
                workers = (_agent(agent_id),) if owner is None else (_agent(agent_id), _user(owner))
                inbox = await writing.make_inbox(space, full, *workers)
                if space.agents_group_id is not None:
                    await writing.join(space.agents_group_id, _agent(agent_id))
                await writing.add(
                    self._tables.agents,
                    agent_id=agent_id,
                    kind=_SYSTEM if owner is None else "personal",
                    name=name,
                    owner_user_id=owner,
                    space_id=space.space_id,
                    inbox_id=inbox.inbox_id,
                    paused_by=None,
                    wakes_day="",
                    wakes=0,
                    date_removed=None,
                    for_session=for_session,
                )
                return Agent(
                    caller.customer_id,
                    agent_id,
                    name,
                    owner,
                    space.space_id,
                    inbox.inbox_id,
                    removed=False,
                    for_session=for_session,
                )

            return work

        return await self._command(caller, plan, _act("add_agent", caller))

    async def session_agent(self, caller: Person, name: str) -> Agent:
        """the caller's agent for a session of that name: the one the session had before, or a new one.

        An agent that was not added this way is never given out: whoever makes sessions would get at every agent of the person.

        :param caller: whose session it is
        :ptype caller: Person
        :param name: the session's name
        :ptype name: str
        :return: the agent
        :rtype: Agent
        :raises DirectoryRefused: when the name is another agent's or inbox's, or cannot be one
        """

        async def had() -> Agent | None:
            return next((one for one in await self.agents_of(caller) if one.for_session and one.name == name), None)

        found = await had()
        if found is None:
            try:
                return await self.add_agent(caller, name, for_session=True)
            except DirectoryRefused as refused:
                # two that ask at once get the same one
                if refused.refusal is not Refusal.NAME_TAKEN or (found := await had()) is None:
                    raise
        return found

    async def make_inbox(self, caller: Person, space_id: UUID, name: str) -> Inbox:
        """make an inbox nobody works yet.

        :param caller: who makes it, in charge of the space
        :ptype caller: Person
        :param space_id: the space
        :ptype space_id: UUID
        :param name: its name within the space
        :ptype name: str
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they may not, or the name cannot be had
        """

        async def plan(reading: _CustomerReading, _system: Space) -> _Work[Inbox]:
            space = await reading.space(space_id)
            if space is None or not await reading.manages(caller, space):
                raise _not_yours()
            await reading.may_give(caller, MessageRole.WORKER, self._roles[MessageRole.WORKER], space)
            full = f"{space.name}/{_checked(name)}"
            await self._free(reading, full)
            return lambda writing: writing.make_inbox(space, full)

        return await self._command(caller, plan, _act("make_inbox", caller, space_id=space_id))

    async def rename_inbox(self, caller: Person, inbox_id: UUID, name: str) -> Inbox:
        """change an inbox's readable name and nothing else. The old name is not given to another.

        :param caller: who renames it, in charge of it
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param name: its new name within the same space
        :ptype name: str
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they may not, or the name cannot be had
        """

        async def plan(reading: _CustomerReading, _system: Space) -> _Work[Inbox]:
            inbox = await self._managed_inbox(reading, caller, inbox_id)
            full = f"{inbox.name.partition('/')[0]}/{_checked(name)}"
            had = await reading.names_id(full)
            if had not in {None, inbox_id}:
                raise _taken(full)

            async def work(writing: _Writing) -> Inbox:
                if had is None:
                    await writing.name(full, inbox_id)
                if full != inbox.name:
                    await writing.change_inbox(inbox_id, name=full)
                return replace(inbox, name=full)

            return work

        return await self._command(caller, plan, _act("rename_inbox", caller, inbox_id=inbox_id))

    async def set_topic(self, caller: Person, inbox_id: UUID, topic: bool) -> Inbox:
        """say where a message to an inbox goes unless its sender says otherwise: to every agent working it, or to one.

        :param caller: who says so, in charge of it
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param topic: ``True`` for a copy to each, ``False`` for one copy that one of them takes
        :ptype topic: bool
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they may not
        """
        act = _act("set_topic", caller, inbox_id=inbox_id, topic=topic)
        return await self._set_on_inbox(act, caller, inbox_id, {"topic": topic}, topic=topic)

    async def set_wake_on_request(self, caller: Person, inbox_id: UUID, allowed: bool) -> Inbox:
        """say whether a plain message to an inbox may wake an idle agent when its sender asks for that. At first it may.

        :param caller: who says so, in charge of it
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param allowed: whether it may
        :ptype allowed: bool
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they may not
        """
        act = _act("set_wake_on_request", caller, inbox_id=inbox_id, to=allowed)
        return await self._set_on_inbox(act, caller, inbox_id, {"wake_on_request": allowed}, wake_on_request=allowed)

    async def set_one_agent(self, caller: Person, inbox_id: UUID, one_agent: bool) -> Inbox:
        """limit an inbox to one connected agent at a time, for a job two must not do at once, or end that.

        The first agent that comes for its messages works it, until its session ends or it works the inbox no more.

        :param caller: who says so, in charge of it
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param one_agent: whether it is limited
        :ptype one_agent: bool
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they may not
        """
        act = _act("set_one_agent", caller, inbox_id=inbox_id, to=one_agent)
        to = {"one_agent": one_agent, "held_by": None}
        return await self._set_on_inbox(act, caller, inbox_id, to, one_agent=one_agent)

    async def set_inbox_paused(self, caller: Person, inbox_id: UUID, paused: bool) -> Inbox:
        """stop giving out an inbox's messages, or go on. They wait, in order, and it may still be sent to.

        :param caller: who says so, in charge of it
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param paused: whether it is paused
        :ptype paused: bool
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they may not
        """
        act = _act("set_inbox_paused", caller, inbox_id=inbox_id, to=paused)
        to = {"paused_by": caller.user_id if paused else None}
        return await self._set_on_inbox(act, caller, inbox_id, to, paused=paused)

    async def set_retired(self, caller: Person, inbox_id: UUID) -> Inbox:
        """end an inbox for good: nothing is sent to it, from it or taken from it. Its name is given to no other.

        What is open in it is ended by :meth:`~threetears.messaging.control.MessageControl.retire_inbox`, which calls this.

        :param caller: who ends it, in charge of it
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they may not
        """
        act = _act("set_retired", caller, inbox_id=inbox_id)
        return await self._set_on_inbox(act, caller, inbox_id, {"date_retired": datetime.now(UTC)}, retired=True)

    async def _set_on_inbox(self, act: Act, caller: Person, inbox_id: UUID, to: Mapping[str, Any], **now: Any) -> Inbox:
        """change columns of an inbox the caller is in charge of.

        :param act: what the audit trail calls it
        :ptype act: Act
        :param caller: who changes it
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param to: the columns changed
        :ptype to: Mapping[str, Any]
        :param now: the same, as the inbox's fields
        :ptype now: Any
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they are not
        """

        async def plan(reading: _CustomerReading, _system: Space) -> _Work[Inbox]:
            inbox = await self._managed_inbox(reading, caller, inbox_id)

            async def work(writing: _Writing) -> Inbox:
                await writing.change_inbox(inbox_id, **to)
                return replace(inbox, **now)

            return work

        return await self._command(caller, plan, act)

    async def set_agent_paused(self, caller: Person, agent_id: UUID, paused: bool) -> Agent:
        """give an agent nothing for now, and hold what it sends, or go on. Nothing is lost, and a restart changes nothing.

        :param caller: who says so: its owner, or an administrator for anybody's
        :ptype caller: Person
        :param agent_id: the agent
        :ptype agent_id: UUID
        :param paused: whether it is paused
        :ptype paused: bool
        :return: the agent
        :rtype: Agent
        :raises DirectoryRefused: when they may not
        """
        to = {"paused_by": caller.user_id if paused else None}
        act = _act("set_agent_paused", caller, agent_id=agent_id, to=paused)
        return replace(await self._set_on_agent(act, caller, agent_id, to), paused=paused)

    async def allow_more_wakes(self, caller: Person, agent_id: UUID) -> Agent:
        """let an agent that was woken as often as it may be today be woken as often again: its count starts anew.

        :param caller: who says so: its owner, or an administrator for anybody's
        :ptype caller: Person
        :param agent_id: the agent
        :ptype agent_id: UUID
        :return: the agent
        :rtype: Agent
        :raises DirectoryRefused: when they may not
        """
        act = _act("allow_more_wakes", caller, agent_id=agent_id)
        return await self._set_on_agent(act, caller, agent_id, {"wakes": 0})

    async def _set_on_agent(self, act: Act, caller: Person, agent_id: UUID, to: Mapping[str, Any]) -> Agent:
        """change columns of an agent the caller owns, or any agent for an administrator.

        :param act: what the audit trail calls it
        :ptype act: Act
        :param caller: who changes it
        :ptype caller: Person
        :param agent_id: the agent
        :ptype agent_id: UUID
        :param to: the columns changed
        :ptype to: Mapping[str, Any]
        :return: the agent as it was
        :rtype: Agent
        :raises DirectoryRefused: when they may not
        """

        async def plan(reading: _CustomerReading, system: Space) -> _Work[Agent]:
            agent = await reading.agent(agent_id)
            if agent is None:
                raise _not_yours()
            if agent.owner_user_id != caller.user_id and not await reading.manages(caller, system):
                raise _not_yours()

            async def work(writing: _Writing) -> Agent:
                for row in await _agent_rows(self._tables, writing.conn, caller.customer_id, agent_id):
                    await writing.change(self._tables.agents, row, **to)
                return agent

            return work

        return await self._command(caller, plan, act)

    async def take_over_space(self, caller: Person, space_id: UUID) -> None:
        """be in charge of a removed person's space, to end what is open in it, hand on what waits and retire its inboxes.

        It is a grant to the caller's own space's managers, like :meth:`let_in`, and :meth:`take_out` takes it back. They get
        what the person had in that space, its messages included, and nothing others had let the person in to.

        :param caller: who takes it over: an administrator
        :ptype caller: Person
        :param space_id: the space
        :ptype space_id: UUID
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they are no administrator, or its person was not removed
        """

        async def plan(reading: _CustomerReading, system: Space) -> _Work[None]:
            if not await reading.manages(caller, system):
                raise _not_yours()
            space = await reading.space(space_id)
            own = await reading.person(caller.user_id)
            if space is None or own is None:
                raise _not_yours()
            if not space.removed:
                raise DirectoryRefused(
                    Refusal.NOT_REMOVED, "that space is somebody's: only a removed person's is taken over"
                )

            async def work(writing: _Writing) -> None:
                await writing.grant(
                    own.managers_group_id,
                    MessageRole.MANAGER,
                    space.namespace,
                    beneath=True,
                    granted_by=caller.user_id,
                )

            return work

        await self._command(caller, plan, _act("take_over_space", caller, space_id=space_id))

    async def inbox_named(self, customer_id: UUID, name: str) -> Inbox | None:
        """the inbox that has a readable name now. Who may know of it is for the caller to decide.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param name: the readable name, ``ann/reviewer``
        :ptype name: str
        :return: the inbox, or ``None``: also for a name it had before
        :rtype: Inbox | None
        """
        reading = _CustomerReading(self._tables, customer_id)
        names_id = await reading.names_id(name)
        inbox = None if names_id is None else await reading.inbox(names_id)
        return inbox if inbox is not None and inbox.name == name else None

    async def agent(self, customer_id: UUID, agent_id: UUID) -> Agent | None:
        """an agent as the directory has it now, whose it is included. Who may know of it is for the caller to decide.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param agent_id: the agent
        :ptype agent_id: UUID
        :return: the agent, or ``None``: also for one that was removed
        :rtype: Agent | None
        """
        return await _CustomerReading(self._tables, customer_id).agent(agent_id)

    async def person(self, customer_id: UUID, user_id: UUID) -> Space | None:
        """a person of the directory now, by their space. Who may know of them is for the caller to decide.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param user_id: the person
        :ptype user_id: UUID
        :return: their space, or ``None``: also for one who was removed
        :rtype: Space | None
        """
        space = await _CustomerReading(self._tables, customer_id).person(user_id)
        return None if space is None or space.removed else space

    async def only_customer(self) -> UUID | None:
        """the one customer of a service that has one. For its own commands.

        :return: the customer, or ``None`` when there is none or more than one
        :rtype: UUID | None
        """
        customers = self._tables.customers
        page = await keyset_page(
            customers.required_l3_pool,
            "message_customers",
            columns=("customer_id",),
            by={},
            order=[Sort("customer_id", cast="uuid")],
            limit=2,
        )
        return page.rows[0]["customer_id"] if len(page.rows) == 1 else None

    async def person_called(self, customer_id: UUID, called: str) -> UUID:
        """the person an id or a readable name is of. For the service's own commands: it tells who is there.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param called: the id, or the name of their space
        :ptype called: str
        :return: the person
        :rtype: UUID
        :raises DirectoryRefused: when it is nobody in the directory now
        """
        reading = _CustomerReading(self._tables, customer_id)
        try:
            space = await reading.person(UUID(called))
        except ValueError:
            # NOSILENT: what is not an id is a name, which is looked up here
            named = await reading.names_id(called)
            space = None if named is None else await reading.space(named)
        if space is None or space.removed or space.owner_user_id is None:
            raise DirectoryRefused(Refusal.NOBODY, "nobody in this directory has that id or name")
        return space.owner_user_id

    async def administers(self, caller: Person) -> bool:
        """whether somebody is an administrator of their customer.

        :param caller: who
        :ptype caller: Person
        :return: whether they are
        :rtype: bool
        :raises DirectoryRefused: when the customer is not set up
        """
        reading = _CustomerReading(self._tables, caller.customer_id)
        return await reading.manages(caller, await self._system_space(reading))

    async def agents_of(self, person: Person) -> list[Agent]:
        """the agents a person owns that were not removed.

        :param person: the person
        :ptype person: Person
        :return: the agents
        :rtype: list[Agent]
        """
        return await _CustomerReading(self._tables, person.customer_id).agents_of(person.user_id)

    async def agent_of(self, caller: Person, agent_id: UUID, *, or_administrator: bool = False) -> Agent:
        """an agent the caller is in charge of: their own, or a system agent when they are an administrator.

        :param caller: who asks
        :ptype caller: Person
        :param agent_id: the agent
        :ptype agent_id: UUID
        :param or_administrator: whether an administrator is answered for anybody's agent
        :ptype or_administrator: bool
        :return: the agent
        :rtype: Agent
        :raises DirectoryRefused: when they are not
        """
        reading = _CustomerReading(self._tables, caller.customer_id)
        system = await self._system_space(reading)
        if or_administrator and await reading.manages(caller, system):
            agent = await reading.agent(agent_id)
            if agent is None:
                raise _not_yours()
            return agent
        return await self._own_agent(reading, caller, agent_id, system)

    async def add_worker(
        self, caller: Person, inbox_id: UUID, *, user_id: UUID | None = None, agent_id: UUID | None = None
    ) -> None:
        """let a person, or an agent, work an inbox.

        **Another person's agent takes both people**: whoever is in charge of the inbox adds the person, and that person adds
        their agent. Only its owner adds an agent to anything; for a system agent, an administrator.

        :param caller: who adds them
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param user_id: the person, or ``None`` when an agent is named
        :ptype user_id: UUID | None
        :param agent_id: the agent, or ``None`` when a person is named
        :ptype agent_id: UUID | None
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they may not
        :raises ValueError: unless one of the two is named
        """
        worker = _one_of(user_id, agent_id)

        async def plan(reading: _CustomerReading, system: Space) -> _Work[None]:
            inbox = await reading.inbox(inbox_id)
            if inbox is None:
                raise _not_yours()
            working = await reading.members(inbox.workers_group_id)
            in_charge = await reading.manages(caller, inbox)
            owner: UUID | None = None
            if worker.kind == MemberType.AGENT:
                if not in_charge and _user(caller.user_id) not in working:
                    raise _not_yours()
                agent = await self._own_agent(reading, caller, worker.id, system)
                owner = agent.owner_user_id
            elif not in_charge:
                raise _not_yours()
            else:
                space = await reading.person(worker.id)
                if space is None or space.removed:
                    raise _nobody()
            # an agent of a person who already works the inbox reaches nothing they do not: both sides are checked. Anybody
            # else is somebody new to all the group has
            newcomer = worker if owner is None else _user(owner)
            if newcomer not in working:
                await reading.may_widen(caller, inbox)

            async def work(writing: _Writing) -> None:
                await writing.join(inbox.workers_group_id, worker)
                if owner is not None:
                    await writing.join(inbox.workers_group_id, _user(owner))
                if worker.kind == MemberType.USER:
                    await writing.set_people_added(inbox, inbox.people_added | {worker.id})

            return work

        act = _act("add_worker", caller, inbox_id=inbox_id, user_id=user_id, agent_id=agent_id)
        await self._command(caller, plan, act)

    async def remove_worker(
        self, caller: Person, inbox_id: UUID, *, user_id: UUID | None = None, agent_id: UUID | None = None
    ) -> None:
        """stop a person, or an agent, working an inbox.

        A person's agents leave with them. When a person's last agent leaves, so do they, unless they were added to work the
        inbox themselves. Whoever is in charge of the inbox may do it, and anybody for themselves and their own agents.

        :param caller: who removes them
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :param user_id: the person, or ``None`` when an agent is named
        :ptype user_id: UUID | None
        :param agent_id: the agent, or ``None`` when a person is named
        :ptype agent_id: UUID | None
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they may not
        :raises ValueError: unless one of the two is named
        """
        worker = _one_of(user_id, agent_id)

        async def plan(reading: _CustomerReading, system: Space) -> _Work[None]:
            inbox = await reading.inbox(inbox_id)
            if inbox is None:
                raise _not_yours()
            working = await reading.members(inbox.workers_group_id)
            agent = await reading.agent(worker.id) if worker.kind == MemberType.AGENT else None
            owner = worker.id if worker.kind == MemberType.USER else agent.owner_user_id if agent is not None else None
            theirs = worker in working and owner == caller.user_id
            if not theirs and not await reading.manages(caller, inbox):
                raise _not_yours()
            owned = () if owner is None else await reading.agents_of(owner)
            agents = {_agent(one.agent_id) for one in owned} & working
            leaving = {worker}
            people = inbox.people_added
            if worker.kind == MemberType.USER:
                leaving |= agents
                people -= {worker.id}
            elif worker in working and owner is not None and owner not in people and agents <= leaving:
                leaving.add(_user(owner))

            async def work(writing: _Writing) -> None:
                for member in sorted(leaving & working, key=lambda one: one.id):
                    await writing.leave(inbox.workers_group_id, member)
                await writing.set_people_added(inbox, people)

            return work

        act = _act("remove_worker", caller, inbox_id=inbox_id, user_id=user_id, agent_id=agent_id)
        await self._command(caller, plan, act)

    async def let_in(self, caller: Person, *, who: UUID, on: UUID, role: MessageRole) -> None:
        """let somebody do something with an inbox, or with every inbox of a space, later ones included.

        ``who`` is a space, for its person and all their agents, or an inbox, for whoever works it. Whoever joins them later
        is let in too. A person and their agents are two groups and both are let in, as an agent and its owner must both hold
        a right. Approving and being in charge are for people: only a space is given them, and only its people get them.

        :param caller: who lets them in, in charge of ``on``
        :ptype caller: Person
        :param who: the space or inbox let in
        :ptype who: UUID
        :param on: the inbox or space they are let in to
        :ptype on: UUID
        :param role: what they may do; working an inbox is :meth:`add_worker`
        :ptype role: MessageRole
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they may not
        """

        async def plan(reading: _CustomerReading, _system: Space) -> _Work[None]:
            place, guest = await self._both(reading, caller, who, on)
            if role not in _GIVEN or (role in _FOR_PEOPLE and isinstance(guest, Inbox)):
                raise DirectoryRefused(Refusal.WRONG_ROLE, f"{role} cannot be given to {guest.name}")
            if isinstance(guest, Space) and guest.removed:
                raise _nobody()
            await reading.may_give(caller, role, self._roles[role], place)
            groups = _groups_of(guest)[:1] if role in _FOR_PEOPLE else _groups_of(guest)

            async def work(writing: _Writing) -> None:
                for group_id in groups:
                    await writing.grant(
                        group_id,
                        role,
                        place.namespace,
                        beneath=isinstance(place, Space),
                        granted_by=caller.user_id,
                    )

            return work

        await self._command(caller, plan, _act("let_in", caller, who=who, on=on, role=role.value))

    async def take_out(self, caller: Person, *, who: UUID, on: UUID) -> None:
        """take back everything :meth:`let_in` let somebody do there, whoever let them in.

        Working the inbox is not that: :meth:`remove_worker` ends it.

        :param caller: who takes them out, in charge of ``on``
        :ptype caller: Person
        :param who: the space or inbox that was let in
        :ptype who: UUID
        :param on: the inbox or space they were let in to
        :ptype on: UUID
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they may not, when they would still be in because they were let in to the whole
            space, or when the caller would no longer be an administrator
        """

        async def plan(reading: _CustomerReading, system: Space) -> _Work[None]:
            place, guest = await self._both(reading, caller, who, on)
            groups = _groups_of(guest)
            if place == system:
                await reading.stays_in_charge(
                    caller,
                    system,
                    lambda grant: grant.group_id in groups and grant.scope_namespace_name == system.namespace.name,
                )
            if isinstance(place, Inbox):
                whole = stored_name(place.space_id)
                held = await self._tables.assignments.load_for_groups(groups)
                if any(grant.scope_type == ScopeType.SUBTREE and grant.scope_namespace_name == whole for grant in held):
                    raise DirectoryRefused(
                        Refusal.WHOLE_SPACE,
                        f"{guest.name} was let in to all of {place.name.partition('/')[0]}, so taking them out of one inbox"
                        " would change nothing: take them out of the space",
                    )

            async def work(writing: _Writing) -> None:
                for group_id in groups:
                    for role in _GIVEN:
                        await self._tables.assignments.revoke_within(
                            writing.conn,
                            group_id=group_id,
                            namespace=place.namespace,
                            beneath=isinstance(place, Space),
                            role_id=self._roles[role],
                        )
                writing.groups = (*writing.groups, *groups)

            return work

        await self._command(caller, plan, _act("take_out", caller, who=who, on=on))

    async def grants_made_by(self, caller: Person, user_id: UUID) -> list[Grant]:
        """what a person let others do. It outlives them, so whoever removes them decides what is kept.

        :param caller: who asks: an administrator
        :ptype caller: Person
        :param user_id: the person
        :ptype user_id: UUID
        :return: their grants on inboxes and spaces of this customer
        :rtype: list[Grant]
        :raises DirectoryRefused: when the caller is not an administrator
        """
        reading = _CustomerReading(self._tables, caller.customer_id)
        async with audited(self._audit, _act("grants_made_by", caller, user_id=user_id), done=False):
            if not await reading.manages(caller, await self._system_space(reading)):
                raise _not_yours()
        return [grant for grant, _ in await self._grants_by(reading, user_id)]

    async def remove_person(
        self,
        caller: Person,
        user_id: UUID,
        *,
        keep: Collection[UUID] = (),
        take_back: Collection[UUID] = (),
    ) -> None:
        """remove a person and their agents: out of every group of the directory, their keys and the agents' revoked.

        Their space, its inboxes and their names stay, as do the grants others made to them, which now reach nobody. What
        they granted is named, each grant to keep or to take back, so that nobody removes a person without having seen it.

        :param caller: who removes them: an administrator
        :ptype caller: Person
        :param user_id: the person
        :ptype user_id: UUID
        :param keep: the grants of theirs that stay
        :ptype keep: Collection[UUID]
        :param take_back: the grants of theirs that go
        :ptype take_back: Collection[UUID]
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they may not, a grant is not decided, or the caller would no longer be an
            administrator: one is always left, and another removes them
        """

        async def plan(reading: _CustomerReading, system: Space) -> _Work[None]:
            if not await reading.manages(caller, system):
                raise _not_yours()
            space = await reading.person(user_id)
            if space is None or space.removed:
                raise _nobody()
            if user_id == caller.user_id:
                await reading.stays_in_charge(caller, system, lambda _grant: True)
            made = await self._grants_by(reading, user_id)
            kept, taken = frozenset(keep), frozenset(take_back)
            if kept & taken or kept | taken != {grant.grant_id for grant, _ in made}:
                raise DirectoryRefused(
                    Refusal.UNDECIDED_GRANTS, "say of each grant they made whether it is kept or taken back"
                )
            await reading.stays_in_charge(caller, system, lambda grant: grant.id in taken)
            agents = await reading.agents_of(user_id)
            leaving = [
                (member, group_id, inbox)
                for member in (_user(user_id), *(_agent(agent.agent_id) for agent in agents))
                for group_id, inbox in await self._memberships(reading, member)
            ]
            keys = [key for agent in agents for key in await reading.keys_of(agent.agent_id)]

            async def work(writing: _Writing) -> None:
                for member, group_id, inbox in leaving:
                    await writing.leave(group_id, member)
                    if inbox is not None and member == _user(user_id):
                        await writing.set_people_added(inbox, inbox.people_added - {user_id})
                for key in keys:
                    await writing.change(self._tables.keys, key, date_revoked=writing.now)
                for agent in agents:
                    for row in await _agent_rows(self._tables, writing.conn, caller.customer_id, agent.agent_id):
                        await writing.change(self._tables.agents, row, date_removed=writing.now)
                for row in await _space_rows(self._tables, writing.conn, caller.customer_id, space.space_id):
                    await writing.change(self._tables.spaces, row, date_removed=writing.now)
                # after their space's row was changed, which a key's registration changes too: none is missed
                own = await person_key_rows(self._tables.person_keys, caller.customer_id, user_id, conn=writing.conn)
                for key in own:
                    if key["date_revoked"] is None:
                        await writing.change(self._tables.person_keys, key, date_revoked=writing.now)
                for grant, row_scope in made:
                    if grant.grant_id in taken:
                        await self._tables.assignments.delete((row_scope, grant.grant_id), conn=writing.conn)
                        writing.groups = (*writing.groups, grant.group_id)

            return work

        act = _act("remove_person", caller, user_id=user_id, kept=tuple(keep), taken_back=tuple(take_back))
        await self._command(caller, plan, act)

    # ---- what the commands share

    async def _command[T](
        self, caller: Person, plan: Callable[[_CustomerReading, Space], Awaitable[_Work[T]]], act: Act
    ) -> T:
        """run one command: read the customer's version, check, then write over that version, and again if it moved.

        :param caller: who gives it
        :ptype caller: Person
        :param plan: the checks, given what to read with and the ``system`` space; it answers what to write
        :ptype plan: Callable[[_CustomerReading, Space], Awaitable[_Work[T]]]
        :param act: what the audit trail calls it; the ids of what it makes are added
        :ptype act: Act
        :return: what the command answers
        :rtype: T
        :raises DirectoryRefused: when a check refuses it
        """

        async def once() -> T:
            reading = _CustomerReading(self._tables, caller.customer_id)
            # read before any check: what another command writes after this moves the version, and this one starts again
            version = await reading.customer()
            if version is None:
                raise _not_set_up()
            work = await plan(reading, await self._system_space(reading))

            async def fenced(writing: _Writing) -> T:
                await writing.change(self._tables.customers, version, commands=version["commands"] + 1)
                answer = await work(writing)
                made = ("agent_id", "inbox_id", "space_id")
                await recording.within(
                    writing.conn, **{name: getattr(answer, name) for name in made if hasattr(answer, name)}
                )
                return answer

            return await self._write(caller.customer_id, fenced)

        async with audited(self._audit, act) as recording:
            return await again(once, tries=self._tries)

    async def _write[T](self, customer_id: UUID, work: _Work[T]) -> T:
        """do a command's writes in one transaction, then tell the shared cache.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param work: the writes
        :ptype work: _Work[T]
        :return: what they answer
        :rtype: T
        """
        async with self._tables.customers.required_l3_pool.acquire() as conn:
            writing = _Writing(self._tables, self._roles, customer_id, conn)
            try:
                async with CallerTransaction(conn):
                    answer = await work(writing)
            finally:
                # once it has ended, whichever way: a commit whose reply was lost may have landed
                evict_after_rbac_write(
                    self._cache,
                    member_actors=[
                        ("user" if member.kind == MemberType.USER else "agent", member.id) for member in writing.members
                    ],
                    group_ids=writing.groups,
                )
        return answer

    async def _system_space(self, reading: _CustomerReading) -> Space:
        """the customer's ``system`` space.

        :param reading: what to read with
        :ptype reading: _CustomerReading
        :return: the space
        :rtype: Space
        :raises DirectoryRefused: when the customer is not set up
        """
        row = await reading.customer()
        space = None if row is None else await reading.space(row["system_space_id"])
        if space is None:
            raise _not_set_up()
        return space

    async def _free(self, reading: _CustomerReading, name: str) -> None:
        """refuse a readable name somebody has or had.

        :param reading: what to read with
        :ptype reading: _CustomerReading
        :param name: the name
        :ptype name: str
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when it is not free
        """
        if name == _SYSTEM or await reading.names_id(name) is not None:
            raise _taken(name)

    async def _managed_inbox(self, reading: _CustomerReading, caller: Person, inbox_id: UUID) -> Inbox:
        """an inbox the caller is in charge of.

        :param reading: what to read with
        :ptype reading: _CustomerReading
        :param caller: who asks
        :ptype caller: Person
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :return: the inbox
        :rtype: Inbox
        :raises DirectoryRefused: when they are not
        """
        inbox = await reading.inbox(inbox_id)
        if inbox is None or not await reading.manages(caller, inbox):
            raise _not_yours()
        return inbox

    async def _own_agent(self, reading: _CustomerReading, caller: Person, agent_id: UUID, system: Space) -> Agent:
        """an agent the caller may add to things: their own, or a system agent when they are an administrator.

        :param reading: what to read with
        :ptype reading: _CustomerReading
        :param caller: who asks
        :ptype caller: Person
        :param agent_id: the agent
        :ptype agent_id: UUID
        :param system: the ``system`` space
        :ptype system: Space
        :return: the agent
        :rtype: Agent
        :raises DirectoryRefused: when it is neither
        """
        agent = await reading.agent(agent_id)
        if agent is None:
            raise _not_yours()
        theirs = (
            await reading.manages(caller, system)
            if agent.owner_user_id is None
            else agent.owner_user_id == caller.user_id
        )
        if not theirs:
            raise _not_yours()
        return agent

    async def _both(
        self, reading: _CustomerReading, caller: Person, who: UUID, on: UUID
    ) -> tuple[Space | Inbox, Space | Inbox]:
        """the two sides of letting in and taking out, the caller in charge of the one let in to.

        :param reading: what to read with
        :ptype reading: _CustomerReading
        :param caller: who asks
        :ptype caller: Person
        :param who: who is let in
        :ptype who: UUID
        :param on: what to
        :ptype on: UUID
        :return: what they are let in to, and who they are
        :rtype: tuple[Space | Inbox, Space | Inbox]
        :raises DirectoryRefused: when the caller is not in charge, nobody has that id, or a space would be let in to itself
        """
        place = await reading.place(on)
        if place is None or not await reading.manages(caller, place):
            raise _not_yours()
        guest = await reading.place(who)
        if guest is None:
            raise _nobody()
        if isinstance(guest, Space) and guest.space_id == place.space_id:
            raise DirectoryRefused(
                Refusal.OWN_SPACE,
                f"what the people and agents of {guest.name} may do in their own space does not change",
            )
        return place, guest

    async def _grants_by(self, reading: _CustomerReading, user_id: UUID) -> list[tuple[Grant, str]]:
        """the grants a person made on this customer's inboxes and spaces, each with the scope its row is keyed by.

        :param reading: what to read with
        :ptype reading: _CustomerReading
        :param user_id: the person
        :ptype user_id: UUID
        :return: the grants
        :rtype: list[tuple[Grant, str]]
        """
        found: list[tuple[Grant, str]] = []
        for row in await self._tables.assignments.list_granted_by(user_id):
            on = (
                await reading.named(row.scope_namespace_name)
                if row.scope_namespace_id is None
                else await reading.place(row.scope_namespace_id)
            )
            if on is not None:
                grant = Grant(row.id, row.group_id, row.role_id, on.namespace.id, on.name)
                found.append((grant, row.to_dict()["row_scope"]))
        return found

    async def _memberships(self, reading: _CustomerReading, member: _Member) -> list[tuple[UUID, Inbox | None]]:
        """the directory's own groups somebody is in, each with the inbox it works. A host's groups are not among them.

        :param reading: what to read with
        :ptype reading: _CustomerReading
        :param member: who
        :ptype member: _Member
        :return: the groups
        :rtype: list[tuple[UUID, Inbox | None]]
        """
        members = self._tables.members
        rows = await (
            members.load_for_user(member.id) if member.kind == MemberType.USER else members.load_for_agent(member.id)
        )
        found: list[tuple[UUID, Inbox | None]] = []
        for group in await self._tables.groups.get_many(tuple({row.group_id for row in rows})):
            # the directory names its groups after the space or inbox they are of, and that row names the group back
            of = await reading.named(group.name.rpartition(".")[0])
            if of is not None and group.id in _groups_of(of):
                found.append((group.id, of if isinstance(of, Inbox) else None))
        return found


def _taken(name: str) -> DirectoryRefused:
    """the refusal of a readable name somebody has or had.

    :param name: the name
    :ptype name: str
    :return: the refusal
    :rtype: DirectoryRefused
    """
    return DirectoryRefused(Refusal.NAME_TAKEN, f"{name} is taken, or was: a name is not given twice")


def _one_of(user_id: UUID | None, agent_id: UUID | None) -> _Member:
    """the one worker named.

    :param user_id: a person, or ``None``
    :ptype user_id: UUID | None
    :param agent_id: an agent, or ``None``
    :ptype agent_id: UUID | None
    :return: the worker
    :rtype: _Member
    :raises ValueError: unless exactly one is named
    """
    if user_id is not None and agent_id is None:
        return _user(user_id)
    if agent_id is not None and user_id is None:
        return _agent(agent_id)
    raise ValueError("name either a person or an agent")


def _groups_of(of: Space | Inbox) -> tuple[UUID, ...]:
    """the groups the directory made for a space or an inbox, a space's managers first.

    :param of: the space or inbox
    :ptype of: Space | Inbox
    :return: the groups
    :rtype: tuple[UUID, ...]
    """
    if isinstance(of, Inbox):
        return (of.workers_group_id,)
    return (of.managers_group_id,) if of.agents_group_id is None else (of.managers_group_id, of.agents_group_id)
