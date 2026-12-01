"""
where waiting messages are kept: the message, the store protocol and its in-memory tier.

a message sent while a conversation's turn runs waits here until the line takes it into the next turn. the
store is what lets a waiting message outlive the process: the line keeps nothing of its own but locks and
tasks, so a restart loses no message, and :meth:`~threetears.conversations.turnline.line.TurnLine.resume`
picks up every conversation that still has some.

two stores implement it:

- :class:`MemoryTurnLineStore` here: one process, no database; for tests and a tool that never outlives
  its process.
- :class:`~threetears.conversations.turnline.collections.CollectionTurnLineStore`, the production tier,
  over one 3tears collection.

``take_all`` and ``remove`` race by design (the person takes a message back just as a turn starts): each
message leaves the store once, so exactly one of them gets it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

from threetears.core.frozen_state import frozen, with_entry, without_entry

__all__ = [
    "MemoryTurnLineStore",
    "TurnLineStore",
    "Waiting",
]


@dataclass(frozen=True)
class Waiting:
    """
    one message waiting for its conversation's next turn.

    :ivar message_id: the message (a uuid7, so ids sort as they were made)
    :ivar customer_id: the tenant
    :ivar conversation_id: the conversation it waits in
    :ivar text: what was sent
    :ivar by: who sent it: an address string or a label the app gives
    :ivar metadata: the app's own fields (a model choice, attachments); JSON-able
    :ivar date_queued: when it was sent
    """

    message_id: UUID
    customer_id: UUID
    conversation_id: str
    text: str
    by: str
    metadata: dict[str, Any]
    date_queued: datetime

    def to_json(self) -> dict[str, Any]:
        """
        the message as a page reads it.

        :return: ``message_id``, ``text``, ``by``, ``metadata`` and ``date_queued`` (ISO 8601)
        :rtype: dict[str, Any]
        """
        return {
            "message_id": str(self.message_id),
            "text": self.text,
            "by": self.by,
            "metadata": dict(self.metadata),
            "date_queued": self.date_queued.isoformat(),
        }


def sent_order(item: Waiting) -> tuple[datetime, UUID]:
    """
    the key messages are kept in: when each was sent, then its id.

    :param item: a waiting message
    :ptype item: Waiting
    :return: the sort key
    :rtype: tuple[datetime, UUID]
    """
    return (item.date_queued, item.message_id)


class TurnLineStore(Protocol):
    """the operations the line needs; ``take_all`` and ``remove`` are each atomic."""

    async def add(self, w: Waiting) -> None:
        """
        keep a waiting message.

        :param w: the message
        :ptype w: Waiting
        :return: nothing
        :rtype: None
        """
        ...

    async def remove(self, customer_id: UUID, conversation_id: str, message_id: UUID) -> bool:
        """
        take one message back before a turn takes it.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :param message_id: the message
        :ptype message_id: UUID
        :return: ``True`` when it was removed, ``False`` when it was not there (a turn took it, or it never was)
        :rtype: bool
        """
        ...

    async def waiting(self, customer_id: UUID, conversation_id: str) -> list[Waiting]:
        """
        a conversation's waiting messages, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: the messages
        :rtype: list[Waiting]
        """
        ...

    async def take_all(self, customer_id: UUID, conversation_id: str) -> list[Waiting]:
        """
        remove and return every waiting message of a conversation, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: the messages taken; a ``remove`` racing this gets ``False`` for each one returned
        :rtype: list[Waiting]
        """
        ...

    async def conversations_with_waiting(self) -> list[tuple[UUID, str]]:
        """
        every conversation, of every tenant, that has a waiting message: what a restart resumes.

        :return: ``(customer_id, conversation_id)`` pairs, the one waiting longest first
        :rtype: list[tuple[UUID, str]]
        """
        ...


class MemoryTurnLineStore:
    """the in-memory tier of :class:`TurnLineStore`.

    one lock covers every operation, so ``take_all`` and ``remove`` never both get a message. nothing
    survives the process.
    """

    def __init__(self) -> None:
        """start empty."""
        self._lock = asyncio.Lock()
        # a snapshot replaced whole under the lock: a reader holding one never sees it change
        self._waiting: Mapping[tuple[UUID, str], tuple[Waiting, ...]] = frozen()

    async def add(self, w: Waiting) -> None:
        """
        keep a waiting message, in the order it was sent.

        :param w: the message
        :ptype w: Waiting
        :return: nothing
        :rtype: None
        """
        async with self._lock:
            key = (w.customer_id, w.conversation_id)
            held = self._waiting.get(key, ())
            kept = tuple(sorted([item for item in held if item.message_id != w.message_id] + [w], key=sent_order))
            self._waiting = with_entry(self._waiting, key, kept)

    async def remove(self, customer_id: UUID, conversation_id: str, message_id: UUID) -> bool:
        """
        take one message back.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :param message_id: the message
        :ptype message_id: UUID
        :return: whether it was there to remove
        :rtype: bool
        """
        key = (customer_id, conversation_id)
        async with self._lock:
            held = self._waiting.get(key, ())
            kept = tuple(item for item in held if item.message_id != message_id)
            if len(kept) == len(held):
                return False
            self._waiting = with_entry(self._waiting, key, kept) if kept else without_entry(self._waiting, key)
            return True

    async def waiting(self, customer_id: UUID, conversation_id: str) -> list[Waiting]:
        """
        a conversation's waiting messages, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: the messages
        :rtype: list[Waiting]
        """
        return list(self._waiting.get((customer_id, conversation_id), ()))

    async def take_all(self, customer_id: UUID, conversation_id: str) -> list[Waiting]:
        """
        remove and return a conversation's waiting messages, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: str
        :return: the messages taken
        :rtype: list[Waiting]
        """
        key = (customer_id, conversation_id)
        async with self._lock:
            taken = list(self._waiting.get(key, ()))
            self._waiting = without_entry(self._waiting, key)
            return taken

    async def conversations_with_waiting(self) -> list[tuple[UUID, str]]:
        """
        every conversation with a waiting message, the one waiting longest first.

        :return: ``(customer_id, conversation_id)`` pairs
        :rtype: list[tuple[UUID, str]]
        """
        held = [(min(items, key=sent_order), key) for key, items in self._waiting.items() if items]
        return [key for _, key in sorted(held, key=lambda pair: sent_order(pair[0]))]
