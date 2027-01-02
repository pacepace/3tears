"""the readable name of whoever an address is, and what a readable name is of.

An address (``agent:<id>``) says who exactly, and nobody can read it. Everything sent out has the name beside it. A name can be
changed, so it is looked up when it is sent and never stored with a message.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid7

from threetears.conversations.requests import Address, AddressKind
from threetears.core.keyed import read_by

from threetears.messaging.directory import DirectoryTables
from threetears.messaging.model import Inbox
from threetears.messaging.permissions import named_id

__all__ = ["Names"]


class Names:
    """looks up names in one directory."""

    def __init__(self, tables: DirectoryTables) -> None:
        """look up names in a directory.

        :param tables: the directory's collections
        :ptype tables: DirectoryTables
        """
        self._tables = tables

    async def of(self, customer_id: UUID, address: Address) -> str | None:
        """the name of a person, an agent or an inbox. An agent's is its first inbox's: ``ann/reviewer``.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param address: who
        :ptype address: Address
        :return: the name, or ``None`` for somebody the directory does not have
        :rtype: str | None
        """
        if address.kind is AddressKind.RIGHT:
            inbox_id = named_id(address.namespace)
            return None if inbox_id is None else await self._inbox(customer_id, inbox_id)
        if address.kind is AddressKind.AGENT:
            agent = await self._tables.agents.get((customer_id, address.id))
            return None if agent is None else await self._inbox(customer_id, agent.to_dict()["inbox_id"])
        return await self._person(customer_id, address.id)

    async def _inbox(self, customer_id: UUID, inbox_id: UUID) -> str | None:
        """an inbox's name.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param inbox_id: the inbox
        :ptype inbox_id: UUID
        :return: the name, or ``None``
        :rtype: str | None
        """
        inbox = await self._tables.inboxes.get((customer_id, inbox_id))
        return None if inbox is None else Inbox.from_row(inbox.to_dict()).name

    async def is_inbox(self, customer_id: UUID, names_id: UUID) -> bool:
        """whether an id is an inbox's.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param names_id: the id
        :ptype names_id: UUID
        :return: whether
        :rtype: bool
        """
        return await self._inbox(customer_id, names_id) is not None

    async def space_of(self, customer_id: UUID, user_id: UUID) -> dict[str, Any] | None:
        """a person's space.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param user_id: the person
        :ptype user_id: UUID
        :return: its row, or ``None`` for a person nobody added
        :rtype: dict[str, Any] | None
        """
        spaces = self._tables.spaces
        rows = await read_by(
            spaces.required_l3_pool, "message_spaces", by={"customer_id": customer_id, "owner_user_id": user_id}
        )
        return next(iter(spaces.coerced(rows)), None)

    async def _person(self, customer_id: UUID, user_id: UUID) -> str | None:
        """a person's name.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param user_id: the person
        :ptype user_id: UUID
        :return: the name, or ``None``
        :rtype: str | None
        """
        space = await self.space_of(customer_id, user_id)
        return None if space is None else str(space["name"])

    async def means(self, customer_id: UUID, named: str) -> UUID:
        """the id a caller means by an id or a readable name of a space or an inbox.

        A name that is nobody's gets an id that is nobody's, so the call goes on and is refused exactly as one for something
        that exists and the caller may not know of.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param named: the id or the name
        :ptype named: str
        :return: the id
        :rtype: UUID
        """
        try:
            return UUID(named)
        except ValueError:
            # NOSILENT: what is not an id is a name, which the rest of this function looks up
            row = await self._tables.names.get((customer_id, named))
        names_id: UUID = uuid7() if row is None else row.to_dict()["names_id"]
        inbox = await self._tables.inboxes.get((customer_id, names_id))
        # a name an inbox had before is not its name now
        return names_id if inbox is None or inbox.to_dict()["name"] == named else uuid7()
