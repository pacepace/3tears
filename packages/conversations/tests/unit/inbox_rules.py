"""a test's inboxes: who works which, changed as the test goes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from uuid import UUID

from threetears.conversations.requests import Address, AddressKind, ConversationRequest, Inboxes

__all__ = ["StaticInboxes", "inbox"]


def inbox(name: str) -> Address:
    """the address of a test's inbox.

    :param name: its name
    :ptype name: str
    :return: ``right:message.work@<name>``
    :rtype: Address
    """
    return Address.right("message.work", f"messages.{name}")


class StaticInboxes(Inboxes):
    """inboxes over a table the test replaces. an agent is asked about together with its owner.

    :param workers: the agents that work each inbox
    :ptype workers: Mapping[Address, Iterable[Address]]
    """

    def __init__(self, workers: Mapping[Address, Iterable[Address]]) -> None:
        """
        keep the table.

        :param workers: the agents that work each inbox
        :ptype workers: Mapping[Address, Iterable[Address]]
        """
        self.workers = {name: frozenset(agents) for name, agents in workers.items()}
        #: agents whose owner lost the right: still listed as working it, refused when asked
        self.owner_refused: frozenset[Address] = frozenset()
        self.gone: frozenset[Address] = frozenset()
        #: senders that may send no more
        self.shut_out: frozenset[Address] = frozenset()
        #: why each conversation is held back
        self.held: Mapping[UUID | None, str] = {}
        self.broken = False
        #: run once, as the next question about the right is answered
        self.meanwhile: Callable[[], Awaitable[object]] | None = None

    def names_inbox(self, address: Address) -> bool:
        """
        whether an address is an inbox.

        :param address: any address
        :ptype address: Address
        :return: whether
        :rtype: bool
        """
        return address.kind is AddressKind.RIGHT and address.action == "message.work"

    async def worked_by(self, customer_id: UUID, agent: Address) -> Sequence[Address]:
        """
        the inboxes an agent works.

        :param customer_id: the tenant (unused: the table is one tenant's)
        :ptype customer_id: UUID
        :param agent: the agent
        :ptype agent: Address
        :return: their addresses
        :rtype: Sequence[Address]
        """
        return [name for name, agents in self.workers.items() if agent in agents]

    async def agents_of(self, customer_id: UUID, inbox: Address) -> Sequence[Address]:
        """
        the agents that work an inbox.

        :param customer_id: the tenant (unused)
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :return: their addresses
        :rtype: Sequence[Address]
        """
        return sorted(self.workers.get(inbox, frozenset()), key=str)

    async def may_send(self, request: ConversationRequest, inbox: Address) -> bool:
        """
        whether who sent a message may still send.

        :param request: the message
        :ptype request: ConversationRequest
        :param inbox: the inbox
        :ptype inbox: Address
        :return: whether
        :rtype: bool
        """
        return request.asker not in self.shut_out

    async def holds_back(self, request: ConversationRequest, reader: Address) -> str | None:
        """
        why a message's conversation is held back.

        :param request: the message
        :ptype request: ConversationRequest
        :param reader: who would get it (unused)
        :ptype reader: Address
        :return: why, or ``None``
        :rtype: str | None
        """
        return self.held.get(request.conversation_id)

    async def may_work(self, customer_id: UUID, inbox: Address, agent: Address) -> bool:
        """
        whether the agent and its owner both hold the right.

        :param customer_id: the tenant (unused)
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param agent: the agent
        :ptype agent: Address
        :return: whether
        :rtype: bool
        :raises ConnectionError: while the table is ``broken``
        """
        if self.broken:
            raise ConnectionError("the grants cannot be read")
        answer = agent in self.workers.get(inbox, frozenset()) and agent not in self.owner_refused
        if self.meanwhile is not None:
            step, self.meanwhile = self.meanwhile, None
            await step()
        return answer

    async def is_gone(self, customer_id: UUID, agent: Address) -> bool:
        """
        whether the agent's session is over.

        :param customer_id: the tenant (unused)
        :ptype customer_id: UUID
        :param agent: the agent
        :ptype agent: Address
        :return: whether
        :rtype: bool
        """
        return agent in self.gone
