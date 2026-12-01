"""
where requests are kept: the store protocol and its in-memory tier.

the broker talks to a :class:`RequestStore` and to nothing else. every change is
a compare-and-set against the row's ``version`` (its ``date_updated``): a write
made against a version that is no longer current raises
:class:`StaleRequestError`, and the broker re-reads and decides again. that is
what makes an answer settle a request once, a claim go to one sender, and a held
call run at most once, with any number of workers.

two stores implement it:

- :class:`MemoryRequestStore` here, the in-memory tier: one process, no database.
  for tests, and for a tool that never outlives its process.
- :class:`~threetears.conversations.requests.collections.CollectionRequestStore`,
  the production tier, over three 3tears collections.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID

from threetears.conversations.requests.model import (
    Address,
    Answer,
    ConversationRequest,
    Delivery,
    DeliveryStatus,
    RequestStatus,
)
from threetears.core.frozen_state import frozen, with_entry

__all__ = [
    "MemoryRequestStore",
    "RequestStore",
    "StaleRequestError",
]


class StaleRequestError(Exception):
    """a compare-and-set lost: the row changed since it was read.

    :param what: which row, for the message
    :ptype what: str
    """


class RequestStore(Protocol):
    """the operations the broker needs, each one atomic on its own row."""

    async def insert(self, request: ConversationRequest, deliveries: Sequence[Delivery]) -> None:
        """
        store a new request and its delivery rows.

        :param request: the request
        :ptype request: ConversationRequest
        :param deliveries: one row per recipient
        :ptype deliveries: Sequence[Delivery]
        :return: nothing
        :rtype: None
        :raises StaleRequestError: when a request with the same key exists
        """
        ...

    async def get(self, customer_id: UUID, request_id: UUID) -> ConversationRequest | None:
        """
        read one request.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: the request, or ``None``
        :rtype: ConversationRequest | None
        """
        ...

    async def replace(self, request: ConversationRequest, *, expected: datetime) -> ConversationRequest:
        """
        write a changed request if its stored version is still ``expected``.

        :param request: the changed request; its ``version`` is ignored
        :ptype request: ConversationRequest
        :param expected: the version it was read at
        :ptype expected: datetime
        :return: the request as stored, with its new version
        :rtype: ConversationRequest
        :raises StaleRequestError: when the stored version moved on
        """
        ...

    async def add_answer(self, answer: Answer) -> bool:
        """
        store an answer unless its answerer already answered this revision of the request.

        :param answer: the answer
        :ptype answer: Answer
        :return: ``True`` when stored, ``False`` when the answerer had answered this revision already
        :rtype: bool
        """
        ...

    async def answers(self, customer_id: UUID, request_id: UUID) -> list[Answer]:
        """
        a request's answers, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: the answers
        :rtype: list[Answer]
        """
        ...

    async def deliveries(self, customer_id: UUID, request_id: UUID) -> list[Delivery]:
        """
        a request's delivery rows.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: one row per recipient
        :rtype: list[Delivery]
        """
        ...

    async def replace_delivery(self, delivery: Delivery, *, expected: datetime) -> Delivery:
        """
        write a changed delivery row if its stored version is still ``expected``.

        :param delivery: the changed row; its ``version`` is ignored
        :ptype delivery: Delivery
        :param expected: the version it was read at
        :ptype expected: datetime
        :return: the row as stored
        :rtype: Delivery
        :raises StaleRequestError: when the stored version moved on
        """
        ...

    async def open_requests(self, customer_id: UUID, conversation_id: UUID) -> list[ConversationRequest]:
        """
        a conversation's pending requests, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :return: the pending requests
        :rtype: list[ConversationRequest]
        """
        ...

    async def addressed_to(
        self,
        customer_id: UUID,
        address: Address | None,
        statuses: Sequence[RequestStatus],
    ) -> list[ConversationRequest]:
        """
        the tenant's requests in these statuses that went to ``address``, oldest first.

        matched on the recorded recipients: a person reached through a group finds the request.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param address: the recipient, or ``None`` for every request in the tenant
        :ptype address: Address | None
        :param statuses: the statuses wanted
        :ptype statuses: Sequence[RequestStatus]
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        ...

    async def due(self, now: datetime, limit: int) -> list[ConversationRequest]:
        """
        pending, unclosed requests whose ``expires_at`` has passed, every tenant.

        :param now: the instant to compare against
        :ptype now: datetime
        :param limit: the most to return
        :ptype limit: int
        :return: the due requests, earliest first
        :rtype: list[ConversationRequest]
        """
        ...

    async def claims_of(self, workers: Iterable[str]) -> list[Delivery]:
        """
        delivery rows claimed by any of ``workers`` and not yet sent.

        :param workers: sender ids
        :ptype workers: Iterable[str]
        :return: the claimed rows
        :rtype: list[Delivery]
        """
        ...

    async def pending_deliveries(
        self, *, limit: int, recipient: Address | None = None, routed: Collection[str] | None = None
    ) -> list[Delivery]:
        """
        delivery rows no sender has taken yet, every tenant, oldest first: a sender's sweep.

        :param limit: the most to return
        :ptype limit: int
        :param recipient: only this recipient's, or ``None`` for everyone's
        :ptype recipient: Address | None
        :param routed: only rows whose recipient is one of these addresses (``str(address)``) or of these address
            kinds (``"agent"``, ``"user"``), or ``None`` for any: a sweep reads only what it can send, so rows
            nobody sends (a person's, read on a page) never fill its ``limit``
        :ptype routed: Collection[str] | None
        :return: the pending rows
        :rtype: list[Delivery]
        """
        ...

    async def unread_deliveries(self, customer_id: UUID, recipient: Address, *, limit: int) -> list[Delivery]:
        """
        one recipient's rows that went and are not read yet, oldest first: a recipient's inbox.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param recipient: whose rows
        :ptype recipient: Address
        :param limit: the most to return
        :ptype limit: int
        :return: the sent, unread rows
        :rtype: list[Delivery]
        """
        ...


def next_version(previous: datetime, now: datetime) -> datetime:
    """
    a version later than ``previous``: ``now``, or one microsecond past ``previous``.

    two writes inside one clock tick must still get different versions, or a CAS
    against the first would pass against the second.

    :param previous: the version being replaced
    :ptype previous: datetime
    :param now: the clock's reading
    :ptype now: datetime
    :return: the new version
    :rtype: datetime
    """
    return now if now > previous else previous + timedelta(microseconds=1)


class MemoryRequestStore:
    """the in-memory tier of :class:`RequestStore`.

    one lock covers every operation, so each compare-and-set is atomic within
    the process. nothing survives the process.
    """

    def __init__(self) -> None:
        """start empty."""
        self._lock = asyncio.Lock()
        # each a snapshot replaced whole under the lock: a reader holding one never sees it change
        self._requests: Mapping[tuple[UUID, UUID], ConversationRequest] = frozen()
        self._answers: Mapping[tuple[UUID, UUID], tuple[Answer, ...]] = frozen()
        self._deliveries: Mapping[tuple[UUID, UUID], Mapping[str, Delivery]] = frozen()

    async def insert(self, request: ConversationRequest, deliveries: Sequence[Delivery]) -> None:
        """
        store a new request and its delivery rows.

        :param request: the request
        :ptype request: ConversationRequest
        :param deliveries: one row per recipient
        :ptype deliveries: Sequence[Delivery]
        :return: nothing
        :rtype: None
        :raises StaleRequestError: when the key is taken
        """
        key = (request.customer_id, request.request_id)
        async with self._lock:
            if key in self._requests:
                raise StaleRequestError(f"request {request.request_id} exists")
            self._requests = with_entry(self._requests, key, request)
            self._answers = with_entry(self._answers, key, ())
            self._deliveries = with_entry(
                self._deliveries, key, frozen((str(item.recipient), item) for item in deliveries)
            )

    async def get(self, customer_id: UUID, request_id: UUID) -> ConversationRequest | None:
        """
        read one request.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: the request, or ``None``
        :rtype: ConversationRequest | None
        """
        return self._requests.get((customer_id, request_id))

    async def replace(self, request: ConversationRequest, *, expected: datetime) -> ConversationRequest:
        """
        compare-and-set one request.

        :param request: the changed request
        :ptype request: ConversationRequest
        :param expected: the version it was read at
        :ptype expected: datetime
        :return: the stored request
        :rtype: ConversationRequest
        :raises StaleRequestError: when the stored version moved on
        """
        key = (request.customer_id, request.request_id)
        async with self._lock:
            current = self._requests.get(key)
            if current is None or current.version != expected:
                raise StaleRequestError(f"request {request.request_id} changed")
            stored = replace(request, version=next_version(current.version, request.version))
            self._requests = with_entry(self._requests, key, stored)
        return stored

    async def add_answer(self, answer: Answer) -> bool:
        """
        store an answer once per answerer per revision.

        :param answer: the answer
        :ptype answer: Answer
        :return: whether it was stored
        :rtype: bool
        """
        key = (answer.customer_id, answer.request_id)
        async with self._lock:
            answers = self._answers.get(key, ())
            stored = all(item.answerer != answer.answerer or item.revision != answer.revision for item in answers)
            if stored:
                self._answers = with_entry(self._answers, key, (*answers, answer))
        return stored

    async def answers(self, customer_id: UUID, request_id: UUID) -> list[Answer]:
        """
        a request's answers, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: the answers
        :rtype: list[Answer]
        """
        return list(self._answers.get((customer_id, request_id), ()))

    async def deliveries(self, customer_id: UUID, request_id: UUID) -> list[Delivery]:
        """
        a request's delivery rows.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :return: the rows
        :rtype: list[Delivery]
        """
        return list(self._deliveries.get((customer_id, request_id), {}).values())

    async def replace_delivery(self, delivery: Delivery, *, expected: datetime) -> Delivery:
        """
        compare-and-set one delivery row.

        :param delivery: the changed row
        :ptype delivery: Delivery
        :param expected: the version it was read at
        :ptype expected: datetime
        :return: the stored row
        :rtype: Delivery
        :raises StaleRequestError: when the stored version moved on
        """
        key = (delivery.customer_id, delivery.request_id)
        async with self._lock:
            rows = self._deliveries.get(key, frozen())
            current = rows.get(str(delivery.recipient))
            if current is None or current.version != expected:
                raise StaleRequestError(f"delivery {delivery.request_id}/{delivery.recipient} changed")
            stored = replace(delivery, version=next_version(current.version, delivery.version))
            self._deliveries = with_entry(self._deliveries, key, with_entry(rows, str(delivery.recipient), stored))
        return stored

    async def open_requests(self, customer_id: UUID, conversation_id: UUID) -> list[ConversationRequest]:
        """
        a conversation's pending requests, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :return: the pending requests
        :rtype: list[ConversationRequest]
        """
        found = [
            request
            for (customer, _), request in self._requests.items()
            if customer == customer_id
            and request.conversation_id == conversation_id
            and request.status is RequestStatus.PENDING
        ]
        return sorted(found, key=lambda request: request.date_created)

    async def addressed_to(
        self,
        customer_id: UUID,
        address: Address | None,
        statuses: Sequence[RequestStatus],
    ) -> list[ConversationRequest]:
        """
        the tenant's requests in these statuses that went to ``address``, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param address: the recipient, or ``None`` for every request in the tenant
        :ptype address: Address | None
        :param statuses: the statuses wanted
        :ptype statuses: Sequence[RequestStatus]
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        wanted = set(statuses)
        found = [
            request
            for (customer, _), request in self._requests.items()
            if customer == customer_id
            and request.status in wanted
            and (address is None or any(item.address == address for item in request.recipients))
        ]
        return sorted(found, key=lambda request: request.date_created)

    async def due(self, now: datetime, limit: int) -> list[ConversationRequest]:
        """
        pending, unclosed requests past their time, earliest first.

        :param now: the instant to compare against
        :ptype now: datetime
        :param limit: the most to return
        :ptype limit: int
        :return: the due requests
        :rtype: list[ConversationRequest]
        """
        found = [
            request
            for request in self._requests.values()
            if request.status is RequestStatus.PENDING
            and not request.is_closed
            and request.expires_at is not None
            and request.expires_at <= now
        ]
        found.sort(key=lambda request: request.expires_at or now)
        return found[:limit]

    async def claims_of(self, workers: Iterable[str]) -> list[Delivery]:
        """
        unsent rows claimed by any of ``workers``.

        :param workers: sender ids
        :ptype workers: Iterable[str]
        :return: the claimed rows
        :rtype: list[Delivery]
        """
        wanted = set(workers)
        return [
            row
            for rows in self._deliveries.values()
            for row in rows.values()
            if row.status is DeliveryStatus.CLAIMED and row.claimed_by in wanted
        ]

    async def pending_deliveries(
        self, *, limit: int, recipient: Address | None = None, routed: Collection[str] | None = None
    ) -> list[Delivery]:
        """
        rows no sender has taken yet, oldest first.

        :param limit: the most to return
        :ptype limit: int
        :param recipient: only this recipient's, or ``None`` for everyone's
        :ptype recipient: Address | None
        :param routed: only rows for these addresses or address kinds, or ``None`` for any
        :ptype routed: Collection[str] | None
        :return: the pending rows
        :rtype: list[Delivery]
        """
        found = [
            row
            for rows in self._deliveries.values()
            for row in rows.values()
            if row.status is DeliveryStatus.PENDING
            and (recipient is None or row.recipient == recipient)
            and (routed is None or str(row.recipient) in routed or row.recipient.kind.value in routed)
        ]
        found.sort(key=lambda row: row.version)
        return found[:limit]

    async def unread_deliveries(self, customer_id: UUID, recipient: Address, *, limit: int) -> list[Delivery]:
        """
        one recipient's sent, unread rows, oldest sent first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param recipient: whose rows
        :ptype recipient: Address
        :param limit: the most to return
        :ptype limit: int
        :return: the rows
        :rtype: list[Delivery]
        """
        found = [
            row
            for rows in self._deliveries.values()
            for row in rows.values()
            if row.customer_id == customer_id and row.recipient == recipient and row.status is DeliveryStatus.SENT
        ]
        found.sort(key=lambda row: (row.date_sent or row.version, row.version))
        return found[:limit]
