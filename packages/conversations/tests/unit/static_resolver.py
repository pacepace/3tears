"""a test's AddressResolver over fixed tables: groups' members and rights' holders, one tenant's."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from uuid import UUID

from threetears.conversations.requests import Address, AddressKind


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
