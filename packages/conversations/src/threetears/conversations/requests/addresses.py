"""
who an address reaches, and whether an answerer fills it.

the broker never decides group membership or rights on its own. it asks an
:class:`AddressResolver`:

- :meth:`AddressResolver.expand` turns an address into recipients when a request
  is sent. a ``group:`` address becomes its members (nested groups walked), so
  the record says who was asked even if the group changes later. a ``right:``
  address has no list of holders and stays itself.
- :meth:`AddressResolver.fills` says whether an answerer may answer under an
  address: ``user:`` / ``agent:`` by identity, ``group:`` by membership,
  ``right:`` by an ACL decision.

:class:`AclAddressResolver` answers both from ``threetears.agent.acl``.
:class:`StaticAddressResolver` answers from fixed tables, for a consumer without
ACL tables and for tests.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Protocol
from uuid import UUID

from threetears.agent.acl import (
    MAX_GROUP_MEMBERSHIP_DEPTH,
    AclCache,
    EvaluationContext,
    GroupMembership,
    MemberType,
    Namespace,
    evaluate_decision,
)
from threetears.conversations.requests.model import Address, AddressKind

__all__ = [
    "AclAddressResolver",
    "AddressResolver",
    "StaticAddressResolver",
]

#: reads a namespace row by the customer it is asked for and its name; ``None`` when there is none.
NamespaceLookup = Callable[[UUID, str], Awaitable[Namespace | None]]

#: reads the direct members of a group.
GroupMembersLookup = Callable[[UUID], Awaitable[Sequence[GroupMembership]]]


class AddressResolver(Protocol):
    """the two questions the broker asks about an address."""

    async def expand(self, customer_id: UUID, address: Address) -> tuple[Address, ...]:
        """
        the recipients an address reaches when a request is sent.

        :param customer_id: the request's tenant
        :ptype customer_id: UUID
        :param address: the address on the request
        :ptype address: Address
        :return: the people and agents it reaches; a ``right:`` address returns itself
        :rtype: tuple[Address, ...]
        """
        ...

    async def fills(self, customer_id: UUID, address: Address, answerer: Address) -> bool:
        """
        whether ``answerer`` may answer under ``address``.

        :param customer_id: the request's tenant
        :ptype customer_id: UUID
        :param address: one of the request's addresses
        :ptype address: Address
        :param answerer: a ``user:`` or ``agent:`` address
        :ptype answerer: Address
        :return: ``True`` when the answerer is, belongs to, or holds what the address names
        :rtype: bool
        """
        ...


class StaticAddressResolver:
    """an :class:`AddressResolver` over fixed tables.

    :param groups: each group's members, by group id
    :ptype groups: Mapping[UUID, Iterable[Address]] | None
    :param rights: each right's holders, by ``<action>@<namespace>``
    :ptype rights: Mapping[str, Iterable[Address]] | None
    """

    def __init__(
        self,
        groups: Mapping[UUID, Iterable[Address]] | None = None,
        rights: Mapping[str, Iterable[Address]] | None = None,
    ) -> None:
        """
        keep the tables.

        :param groups: each group's members, by group id
        :ptype groups: Mapping[UUID, Iterable[Address]] | None
        :param rights: each right's holders, by ``<action>@<namespace>``
        :ptype rights: Mapping[str, Iterable[Address]] | None
        """
        self._groups = {group: tuple(members) for group, members in (groups or {}).items()}
        self._rights = {right: frozenset(holders) for right, holders in (rights or {}).items()}

    async def expand(self, customer_id: UUID, address: Address) -> tuple[Address, ...]:
        """
        a group's members from the table; every other address is itself.

        :param customer_id: the request's tenant (unused: the tables are one tenant's)
        :ptype customer_id: UUID
        :param address: the address on the request
        :ptype address: Address
        :return: the recipients
        :rtype: tuple[Address, ...]
        """
        result: tuple[Address, ...] = (address,)
        if address.kind is AddressKind.GROUP:
            result = self._groups.get(address.id, ())
        return result

    async def fills(self, customer_id: UUID, address: Address, answerer: Address) -> bool:
        """
        identity, table membership, or table holding.

        :param customer_id: the request's tenant (unused)
        :ptype customer_id: UUID
        :param address: one of the request's addresses
        :ptype address: Address
        :param answerer: who answers
        :ptype answerer: Address
        :return: whether the answerer fills the address
        :rtype: bool
        """
        if address.kind is AddressKind.GROUP:
            result = answerer in self._groups.get(address.id, ())
        elif address.kind is AddressKind.RIGHT:
            result = answerer in self._rights.get(address.value, frozenset())
        else:
            result = answerer == address
        return result


class AclAddressResolver:
    """an :class:`AddressResolver` that asks ``threetears.agent.acl``.

    ``fills`` reads group membership through the cache's membership loader,
    walking parent groups as the evaluator does, and decides ``right:`` with
    :func:`~threetears.agent.acl.evaluate_decision` on the named namespace.
    ``expand`` reads a group's members through ``group_members`` and walks nested
    groups to the same depth.

    :param cache: the ACL cache carrying the membership and grant loaders
    :ptype cache: AclCache
    :param namespace_for: reads a namespace by customer and name
    :ptype namespace_for: NamespaceLookup
    :param group_members: reads a group's direct members
    :ptype group_members: GroupMembersLookup
    """

    def __init__(
        self,
        *,
        cache: AclCache,
        namespace_for: NamespaceLookup,
        group_members: GroupMembersLookup,
    ) -> None:
        """
        keep the ACL handles.

        :param cache: the ACL cache
        :ptype cache: AclCache
        :param namespace_for: reads a namespace by customer and name
        :ptype namespace_for: NamespaceLookup
        :param group_members: reads a group's direct members
        :ptype group_members: GroupMembersLookup
        """
        self._cache = cache
        self._namespace_for = namespace_for
        self._group_members = group_members

    async def expand(self, customer_id: UUID, address: Address) -> tuple[Address, ...]:
        """
        a group's people and agents, nested groups walked; every other address is itself.

        :param customer_id: the request's tenant
        :ptype customer_id: UUID
        :param address: the address on the request
        :ptype address: Address
        :return: the recipients, each once, in the order first reached
        :rtype: tuple[Address, ...]
        """
        if address.kind is not AddressKind.GROUP:
            return (address,)
        found: dict[Address, None] = {}
        seen: set[UUID] = set()
        frontier = [address.id]
        for _ in range(MAX_GROUP_MEMBERSHIP_DEPTH + 1):
            next_frontier: list[UUID] = []
            for group_id in frontier:
                if group_id in seen:
                    continue
                seen.add(group_id)
                for member in await self._group_members(group_id):
                    if member.member_type is MemberType.GROUP:
                        next_frontier.append(member.member_id)
                    elif member.member_type is MemberType.USER:
                        found[Address.user(member.member_id)] = None
                    else:
                        found[Address.agent(member.member_id)] = None
            frontier = next_frontier
        return tuple(found)

    async def fills(self, customer_id: UUID, address: Address, answerer: Address) -> bool:
        """
        identity, group membership (parents walked), or an ACL decision on the right.

        :param customer_id: the request's tenant
        :ptype customer_id: UUID
        :param address: one of the request's addresses
        :ptype address: Address
        :param answerer: a ``user:`` or ``agent:`` address
        :ptype answerer: Address
        :return: whether the answerer fills the address
        :rtype: bool
        """
        if address.kind is AddressKind.GROUP:
            result = address.id in await self._groups_of(answerer)
        elif address.kind is AddressKind.RIGHT:
            result = await self._holds(customer_id, address, answerer)
        else:
            result = answerer == address
        return result

    async def _groups_of(self, answerer: Address) -> set[UUID]:
        """
        every group the answerer belongs to, directly or through nested groups.

        :param answerer: a ``user:`` or ``agent:`` address
        :ptype answerer: Address
        :return: the group ids
        :rtype: set[UUID]
        """
        loader = self._cache.membership_loader
        if answerer.is_person:
            rows = await loader.load_for_user(answerer.id)
        else:
            rows = await loader.load_for_agent(answerer.id)
        groups: set[UUID] = set()
        frontier = [row.group_id for row in rows]
        for _ in range(MAX_GROUP_MEMBERSHIP_DEPTH + 1):
            fresh = [group for group in frontier if group not in groups]
            groups.update(fresh)
            frontier = [row.group_id for group in fresh for row in await loader.load_for_group(group)]
        return groups

    async def _holds(self, customer_id: UUID, address: Address, answerer: Address) -> bool:
        """
        whether the answerer holds the right's action on its namespace.

        :param customer_id: the request's tenant
        :ptype customer_id: UUID
        :param address: a ``right:`` address
        :ptype address: Address
        :param answerer: a ``user:`` or ``agent:`` address
        :ptype answerer: Address
        :return: the ACL decision; ``False`` when the namespace does not exist (fail closed)
        :rtype: bool
        """
        namespace = await self._namespace_for(customer_id, address.namespace)
        result = False
        if namespace is not None:
            context = EvaluationContext(
                namespace=namespace,
                action=address.action,
                user_id=answerer.id if answerer.is_person else None,
                agent_id=answerer.id if answerer.is_agent else None,
            )
            result = await evaluate_decision(context, cache=self._cache)
        return result
