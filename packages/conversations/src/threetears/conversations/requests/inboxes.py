"""
inboxes: an address several agents work, each message of it taken by one of them.

an inbox is a ``right:`` address the app names as one (``right:message.work@<namespace>``): whoever holds the right
works the inbox. the broker knows nothing of how the app keeps them. it asks an :class:`Inboxes`, which the app gives
it, which addresses are inboxes, which of them an agent works and who works one, whether an agent may still take from
one, whether whoever sent a message still may, whether anything holds one back, and whether an agent is gone. an app that
gives none has no inboxes, and nothing here applies to it.

the app is asked each time, never once at connection: as a stream looks for messages, as one is handed over, and as
one is read or answered. so a right taken away stops at the next check, and what the agent had not read goes back.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from threetears.conversations.requests.model import Address, ConversationRequest

__all__ = [
    "Inboxes",
]


class Inboxes(Protocol):
    """what an app says about its inboxes, and the agents that work them.

    an answer that cannot be had is an error, raised: a stream that gets one looks again later. answering "no" in
    its place would take an agent's messages away from it.
    """

    def names_inbox(self, address: Address) -> bool:
        """
        whether an address is an inbox, by its form alone.

        :param address: any address
        :ptype address: Address
        :return: whether
        :rtype: bool
        """
        ...

    async def worked_by(self, customer_id: UUID, agent: Address) -> Sequence[Address]:
        """
        the inboxes an agent works now.

        :param customer_id: the agent's tenant
        :ptype customer_id: UUID
        :param agent: an ``agent:`` address
        :ptype agent: Address
        :return: their addresses
        :rtype: Sequence[Address]
        """
        ...

    async def agents_of(self, customer_id: UUID, inbox: Address) -> Sequence[Address]:
        """
        the agents that work an inbox now: who a message sent to each of them goes to.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :return: their ``agent:`` addresses
        :rtype: Sequence[Address]
        """
        ...

    async def may_send(self, request: ConversationRequest, inbox: Address) -> bool:
        """
        whether who sent a waiting message may still send to the inbox it waits in, asked as it is handed over.

        never asked about an answer: giving one needs no right to reach the asker.

        :param request: the message
        :ptype request: ConversationRequest
        :param inbox: the inbox it was sent to
        :ptype inbox: Address
        :return: whether
        :rtype: bool
        """
        ...

    async def holds_back(self, request: ConversationRequest, reader: Address) -> str | None:
        """
        why a waiting message is not handed over now, asked as it is looked at: what it is for was paused, say.

        it goes on waiting, in its place, and everything behind it in its conversation waits too.

        :param request: the message, or a notice the broker stored (:attr:`ConversationRequest.notice`)
        :ptype request: ConversationRequest
        :param reader: who would be handed it
        :ptype reader: Address
        :return: a word for why, or ``None`` when it may go
        :rtype: str | None
        """
        ...

    async def may_work(self, customer_id: UUID, inbox: Address, agent: Address) -> bool:
        """
        whether an agent may take an inbox's messages and answer them now.

        for an agent that works for a person, both must hold the right. the app knows the owner from its own
        records: a caller that leaves the owner out changes nothing.

        :param customer_id: the agent's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param agent: an ``agent:`` address
        :ptype agent: Address
        :return: whether
        :rtype: bool
        """
        ...

    async def is_gone(self, customer_id: UUID, agent: Address) -> bool:
        """
        whether an agent's session is over, so what it had not read should go to another. never true of one that is slow.

        :param customer_id: the agent's tenant
        :ptype customer_id: UUID
        :param agent: an ``agent:`` address
        :ptype agent: Address
        :return: whether
        :rtype: bool
        """
        ...
