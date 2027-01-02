"""
where requests are kept: the store protocol and its in-memory tier.

the broker talks to a :class:`RequestStore` and to nothing else. every change is
a compare-and-set against the row's ``version`` (its ``date_updated``): a write
made against a version that is no longer current raises
:class:`StaleRequestError`, and the broker re-reads and decides again. that is
what makes an answer settle a request once, a claim go to one sender, and a held
call run at most once, with any number of workers.

**joining a caller's transaction.** the writes the broker makes for :meth:`RequestBroker.record` and
:meth:`RequestBroker.answer`, and the reads those decide on, take a keyword ``conn``: the connection of a
transaction the caller opened with :class:`~threetears.core.collections.CallerTransaction`, so the request
commits or rolls back with the caller's own rows. the broker passes ``conn`` only when its caller gave it a
transaction (``within``); without one the call is made exactly as before, with no ``conn``, so a store
written before the parameter existed keeps working for every caller that does not ask for one. a store that
cannot join a transaction refuses a ``conn`` rather than ignoring it.

**one pending request per key.** a write that would leave a request with a ``dedupe_key`` pending and unclosed while
another request with the same key is pending and unclosed in the tenant is refused with :class:`DuplicatePendingError`:
recording one, and reopening a settled or closed one, alike. a closed request stays pending but holds no key.

two stores implement it:

- :class:`MemoryRequestStore` here, the in-memory tier: one process, no database.
  for tests, and for a tool that never outlives its process.
- :class:`~threetears.conversations.requests.collections.CollectionRequestStore`,
  the production tier, over three 3tears collections.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from threetears.conversations.requests.model import (
    Address,
    Answer,
    ConversationRequest,
    Delivery,
    DeliveryStatus,
    RequestKind,
    RequestStatus,
)
from threetears.conversations.requests.forgetting import answer_without_words, request_without_words
from threetears.core.frozen_state import frozen, with_entry

__all__ = [
    "DuplicatePendingError",
    "MemoryRequestStore",
    "RequestStore",
    "StaleRequestError",
    "StoredNotice",
]


class StaleRequestError(Exception):
    """a compare-and-set lost: the row changed since it was read.

    :param what: which row, for the message
    :ptype what: str
    """


class DuplicatePendingError(StaleRequestError):
    """a new request's ``dedupe_key`` is held by a request still pending in the tenant.

    :param what: the message
    :ptype what: str
    :param existing_request_id: the pending request holding the key, or ``None`` when it settled before it could be
        read back
    :ptype existing_request_id: UUID | None
    """

    def __init__(self, what: str, *, existing_request_id: UUID | None) -> None:
        """
        keep the pending request's id.

        :param what: the message
        :ptype what: str
        :param existing_request_id: the pending request holding the key, or ``None``
        :ptype existing_request_id: UUID | None
        """
        self.existing_request_id = existing_request_id
        super().__init__(what)


def duplicate_pending(dedupe_key: str, holder: UUID | None) -> DuplicatePendingError:
    """
    the refusal of a write that would leave a second request pending under ``dedupe_key``.

    :param dedupe_key: the key
    :ptype dedupe_key: str
    :param holder: the pending request holding it, or ``None`` when it settled before it could be read back
    :ptype holder: UUID | None
    :return: the error, naming the holder when there is one
    :rtype: DuplicatePendingError
    """
    held = (
        f"pending request {holder}"
        if holder is not None
        else "a pending request that settled before it could be read back"
    )
    return DuplicatePendingError(f"dedupe key {dedupe_key!r} is held by {held}", existing_request_id=holder)


@dataclass(frozen=True)
class StoredNotice:
    """what an asker is told of its request, as the message it is stored as.

    :ivar request: the message, addressed to the asker
    :ivar deliveries: its delivery row
    """

    request: ConversationRequest
    deliveries: tuple[Delivery, ...]


class RequestStore(Protocol):
    """the operations the broker needs, each one atomic on its own row.

    ``conn`` (on the writes and reads :meth:`RequestBroker.record` and :meth:`RequestBroker.answer` make) is the
    connection of a caller's ``CallerTransaction``; the broker passes it only when its caller asked to join one.
    """

    async def insert(self, request: ConversationRequest, deliveries: Sequence[Delivery], *, conn: Any = None) -> None:
        """
        store a new request and its delivery rows, all of them or none.

        :param request: the request
        :ptype request: ConversationRequest
        :param deliveries: one row per recipient
        :ptype deliveries: Sequence[Delivery]
        :param conn: the caller's transaction's connection, or ``None`` for the store's own
        :ptype conn: Any
        :return: nothing
        :rtype: None
        :raises DuplicatePendingError: when its ``dedupe_key`` is held by a pending request
        :raises StaleRequestError: when a request with the same key exists
        """
        ...

    async def get(self, customer_id: UUID, request_id: UUID, *, conn: Any = None) -> ConversationRequest | None:
        """
        read one request.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param conn: the caller's transaction's connection, read as it sees the row, or ``None``
        :ptype conn: Any
        :return: the request, or ``None``
        :rtype: ConversationRequest | None
        """
        ...

    async def replace(
        self,
        request: ConversationRequest,
        *,
        expected: datetime,
        conn: Any = None,
        notice: StoredNotice | None = None,
    ) -> ConversationRequest:
        """
        write a changed request if its stored version is still ``expected``.

        :param request: the changed request; its ``version`` is ignored
        :ptype request: ConversationRequest
        :param expected: the version it was read at
        :ptype expected: datetime
        :param conn: the caller's transaction's connection, or ``None`` for the store's own
        :ptype conn: Any
        :param notice: what its asker is told of it, stored with it or not at all; ``None`` for nothing
        :ptype notice: StoredNotice | None
        :return: the request as stored, with its new version
        :rtype: ConversationRequest
        :raises DuplicatePendingError: when it leaves the request pending while another pending request holds its
            ``dedupe_key``
        :raises StaleRequestError: when the stored version moved on
        """
        ...

    async def add_answer(
        self,
        answer: Answer,
        *,
        conn: Any = None,
        notice: StoredNotice | None = None,
        read: Delivery | None = None,
    ) -> bool:
        """
        store an answer unless its answerer already answered this revision of the request.

        a second answer refused on ``conn`` leaves the caller's transaction usable, and ``read`` as it was.

        :param answer: the answer
        :ptype answer: Answer
        :param conn: the caller's transaction's connection, or ``None`` for the store's own
        :ptype conn: Any
        :param notice: what its asker is told of it, stored with it or not at all; ``None`` for nothing
        :ptype notice: StoredNotice | None
        :param read: the inbox's copy it was given from, marked read, its ``version`` the one it was read at: stored with
            the answer or not at all; ``None`` for an answer given from no inbox
        :ptype read: Delivery | None
        :return: ``True`` when stored, ``False`` when the answerer had answered this revision already
        :rtype: bool
        :raises StaleRequestError: when the copy's stored version moved on; nothing is stored
        """
        ...

    async def answers(self, customer_id: UUID, request_id: UUID, *, conn: Any = None) -> list[Answer]:
        """
        a request's answers, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param conn: the caller's transaction's connection, read as it sees the rows, or ``None``
        :ptype conn: Any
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

    async def replace_delivery(
        self, delivery: Delivery, *, expected: datetime, notice: StoredNotice | None = None
    ) -> Delivery:
        """
        write a changed delivery row if its stored version is still ``expected``.

        :param delivery: the changed row; its ``version`` is ignored
        :ptype delivery: Delivery
        :param expected: the version it was read at
        :ptype expected: datetime
        :param notice: what its asker is told of it, stored with it or not at all; ``None`` for nothing
        :ptype notice: StoredNotice | None
        :return: the row as stored
        :rtype: Delivery
        :raises StaleRequestError: when the stored version moved on
        """
        ...

    async def asked_by(self, customer_id: UUID, asker: Address) -> list[ConversationRequest]:
        """
        what somebody asked that is pending and not closed, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param asker: who asked
        :ptype asker: Address
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        ...

    async def open_requests(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        *,
        statuses: Collection[RequestStatus] = (RequestStatus.PENDING,),
    ) -> list[ConversationRequest]:
        """
        a conversation's requests in these statuses, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param statuses: the statuses wanted; only pending by default
        :ptype statuses: Collection[RequestStatus]
        :return: the requests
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

    async def forget_words(
        self, before: datetime, limit: int, *, now: datetime, keep: Collection[str] = ()
    ) -> list[ConversationRequest]:
        """
        take away the words of requests that settled before an instant, and their answers', the longest settled first,
        every tenant. a message that nobody has been given yet is left as it is.

        :param before: the instant
        :ptype before: datetime
        :param limit: the most to change
        :ptype limit: int
        :param now: the current instant
        :ptype now: datetime
        :param keep: the fields of a payload that hold no words, by the app that wrote them
        :ptype keep: Collection[str]
        :return: the requests as they are now
        :rtype: list[ConversationRequest]
        """
        ...

    async def unread_messages(self, before: datetime, limit: int) -> list[ConversationRequest]:
        """
        messages sent before an instant that somebody was never given, the oldest first, every tenant.

        :param before: the instant
        :ptype before: datetime
        :param limit: the most to return
        :ptype limit: int
        :return: the messages
        :rtype: list[ConversationRequest]
        """
        ...

    async def forget_words_of(
        self, request: ConversationRequest, *, now: datetime, keep: Collection[str] = ()
    ) -> ConversationRequest | None:
        """
        take away the words of one settled request and its answers', over the version read.

        :param request: the request as read
        :ptype request: ConversationRequest
        :param now: the current instant
        :ptype now: datetime
        :param keep: the fields of its payload that hold no words, by the app that wrote them
        :ptype keep: Collection[str]
        :return: the request as it is now, or ``None`` when it was changed meanwhile
        :rtype: ConversationRequest | None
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
        self,
        *,
        limit: int,
        recipient: Address | None = None,
        routed: Collection[str] | None = None,
        besides: Collection[str] = (),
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
        :param besides: addresses left out of ``routed``: another path sends theirs
        :ptype besides: Collection[str]
        :return: the pending rows
        :rtype: list[Delivery]
        """
        ...

    async def ready_deliveries(
        self,
        recipient: Address,
        *,
        now: datetime,
        limit: int,
        customer_id: UUID | None = None,
        asking: bool | None = None,
    ) -> list[Delivery]:
        """
        one recipient's rows that may be handed over now, in the order they were recorded.

        a row may go when it is pending, or when it was claimed for a receiver that confirms and the confirmation
        is overdue. within a conversation only the earliest waiting row may go, so a later one waits until the one
        before it went or failed; rows of no conversation wait for nobody. ``limit`` counts rows that may go.

        :param recipient: whose rows
        :ptype recipient: Address
        :param now: the instant a claim's confirmation time is compared against
        :ptype now: datetime
        :param limit: the most to return
        :ptype limit: int
        :param customer_id: only this tenant's rows, or ``None`` for every tenant's
        :ptype customer_id: UUID | None
        :param asking: only the conversations in which a question waits, a plain message before it included, or only
            the others; ``None`` for all. a row of no conversation is one by itself
        :ptype asking: bool | None
        :return: the rows, at most one of a conversation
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

    async def silent_deliveries(self, now: datetime, limit: int) -> list[Delivery]:
        """
        rows whose ``look_at`` has passed, earliest first, every tenant.

        :param now: the current instant
        :ptype now: datetime
        :param limit: the most to return
        :ptype limit: int
        :return: the rows
        :rtype: list[Delivery]
        """
        ...

    async def taken_deliveries(self, customer_id: UUID, inbox: Address) -> list[Delivery]:
        """
        an inbox's rows that an agent has and has not read, in the order they were recorded.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: whose rows
        :ptype inbox: Address
        :return: the claimed and sent rows that name the agent that took them
        :rtype: list[Delivery]
        """
        ...

    async def takers(
        self, customer_id: UUID, inbox: Address, conversations: Collection[UUID]
    ) -> Mapping[UUID, Address]:
        """
        who was last given a message of each conversation in an inbox.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param conversations: the conversations asked about
        :ptype conversations: Collection[UUID]
        :return: the agent by conversation; one nobody has taken from is absent
        :rtype: Mapping[UUID, Address]
        """
        ...


def may_be_claimed(row: Delivery, now: datetime) -> bool:
    """
    whether a delivery may be claimed for a receiver that confirms: nobody has it, or whoever had it never confirmed.

    a claim that asked for no confirmation has no time to lapse; ``reopen_claims_of`` gives those back.

    :param row: the delivery
    :ptype row: Delivery
    :param now: the instant its confirmation time is compared against
    :ptype now: datetime
    :return: whether
    :rtype: bool
    """
    lapsed = row.status is DeliveryStatus.CLAIMED and row.confirm_by is not None and row.confirm_by <= now
    return row.status is DeliveryStatus.PENDING or lapsed


class ConversationGate:
    """lets one recipient's waiting rows through in order: the first of each conversation, when it may be claimed.

    both stores pass their rows through one of these, in recorded order, so they hold the same rows back. a claim that
    waits for no confirmation is not handed over and holds nothing back.

    :param now: the instant a claim's confirmation time is compared against
    :ptype now: datetime
    """

    def __init__(self, now: datetime) -> None:
        """
        start with no conversation seen.

        :param now: the instant a claim's confirmation time is compared against
        :ptype now: datetime
        """
        self._now = now
        self._seen: set[UUID] = set()

    @property
    def holding(self) -> tuple[UUID, ...]:
        """the conversations whose first row was asked about: none of their later rows passes, so none need be read.

        :return: the conversations
        :rtype: tuple[UUID, ...]
        """
        return tuple(self._seen)

    def passes(self, row: Delivery, conversation_id: UUID | str | None) -> bool:
        """
        whether the next waiting row may be handed over.

        :param row: the row, the earliest not yet asked about
        :ptype row: Delivery
        :param conversation_id: its request's conversation, or ``None`` for none
        :ptype conversation_id: UUID | str | None
        :return: whether
        :rtype: bool
        """
        if row.status is DeliveryStatus.CLAIMED and row.confirm_by is None:
            # nothing says when this claim ends (made before confirmations, or for a channel without them): if its
            # sender died, a conversation waiting for it would wait for ever
            return False
        if conversation_id is not None:
            conversation = UUID(str(conversation_id))
            if conversation in self._seen:
                return False
            self._seen.add(conversation)
        return may_be_claimed(row, self._now)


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


def _refuse_conn(conn: Any, operation: str) -> None:
    """
    refuse a caller's transaction the in-memory tier cannot join.

    :param conn: what the broker was handed
    :ptype conn: Any
    :param operation: the store method, for the message
    :ptype operation: str
    :return: nothing
    :rtype: None
    :raises ValueError: when ``conn`` is not ``None``
    """
    if conn is not None:
        raise ValueError(
            f"MemoryRequestStore.{operation} cannot join a caller's transaction: nothing it holds rolls back with "
            f"one, so a rolled-back caller would leave the write standing"
        )


class MemoryRequestStore:
    """the in-memory tier of :class:`RequestStore`.

    one lock covers every operation, so each compare-and-set is atomic within
    the process. nothing survives the process. it joins no caller's
    transaction: handed a ``conn`` it raises ``ValueError``.
    """

    def __init__(self) -> None:
        """start empty."""
        self._lock = asyncio.Lock()
        # each a snapshot replaced whole under the lock: a reader holding one never sees it change
        self._requests: Mapping[tuple[UUID, UUID], ConversationRequest] = frozen()
        self._answers: Mapping[tuple[UUID, UUID], tuple[Answer, ...]] = frozen()
        self._deliveries: Mapping[tuple[UUID, UUID], Mapping[str, Delivery]] = frozen()

    async def insert(self, request: ConversationRequest, deliveries: Sequence[Delivery], *, conn: Any = None) -> None:
        """
        store a new request and its delivery rows.

        :param request: the request
        :ptype request: ConversationRequest
        :param deliveries: one row per recipient
        :ptype deliveries: Sequence[Delivery]
        :param conn: must be ``None``
        :ptype conn: Any
        :return: nothing
        :rtype: None
        :raises DuplicatePendingError: when its ``dedupe_key`` is held by a pending request
        :raises StaleRequestError: when the key is taken
        :raises ValueError: when handed a ``conn``
        """
        _refuse_conn(conn, "insert")
        key = (request.customer_id, request.request_id)
        async with self._lock:
            if key in self._requests:
                raise StaleRequestError(f"request {request.request_id} exists")
            self._refuse_a_held_key(request)
            self._keep(request, deliveries)

    def _keep(self, request: ConversationRequest, deliveries: Sequence[Delivery]) -> None:
        """
        hold a new request and its delivery rows. called under the lock.

        :param request: the request
        :ptype request: ConversationRequest
        :param deliveries: one row per recipient
        :ptype deliveries: Sequence[Delivery]
        :return: nothing
        :rtype: None
        """
        key = (request.customer_id, request.request_id)
        self._requests = with_entry(self._requests, key, request)
        self._answers = with_entry(self._answers, key, ())
        self._deliveries = with_entry(self._deliveries, key, frozen((str(item.recipient), item) for item in deliveries))

    async def get(self, customer_id: UUID, request_id: UUID, *, conn: Any = None) -> ConversationRequest | None:
        """
        read one request.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param conn: must be ``None``
        :ptype conn: Any
        :return: the request, or ``None``
        :rtype: ConversationRequest | None
        :raises ValueError: when handed a ``conn``
        """
        _refuse_conn(conn, "get")
        return self._requests.get((customer_id, request_id))

    async def replace(
        self,
        request: ConversationRequest,
        *,
        expected: datetime,
        conn: Any = None,
        notice: StoredNotice | None = None,
    ) -> ConversationRequest:
        """
        compare-and-set one request.

        :param request: the changed request
        :ptype request: ConversationRequest
        :param expected: the version it was read at
        :ptype expected: datetime
        :param conn: must be ``None``
        :ptype conn: Any
        :param notice: what its asker is told of it, stored with it or not at all; ``None`` for nothing
        :ptype notice: StoredNotice | None
        :return: the stored request
        :rtype: ConversationRequest
        :raises DuplicatePendingError: when it leaves the request pending while another pending request holds its
            ``dedupe_key``
        :raises StaleRequestError: when the stored version moved on
        :raises ValueError: when handed a ``conn``
        """
        _refuse_conn(conn, "replace")
        key = (request.customer_id, request.request_id)
        async with self._lock:
            current = self._requests.get(key)
            if current is None or current.version != expected:
                raise StaleRequestError(f"request {request.request_id} changed")
            self._refuse_a_held_key(request)
            stored = replace(request, version=next_version(current.version, request.version))
            self._requests = with_entry(self._requests, key, stored)
            if notice is not None:
                self._keep(notice.request, notice.deliveries)
        return stored

    def _refuse_a_held_key(self, request: ConversationRequest) -> None:
        """
        refuse writing ``request`` pending and unclosed while another such request in its tenant holds its ``dedupe_key``.

        called under the lock by every write of a whole request, so the rule holds whichever write would break it,
        as the database's partial unique index holds it for the production tier.

        :param request: the request about to be written
        :ptype request: ConversationRequest
        :return: nothing
        :rtype: None
        :raises DuplicatePendingError: naming the pending request that holds the key
        """
        if request.dedupe_key is None or request.status is not RequestStatus.PENDING or request.is_closed:
            return
        for (customer, request_id), held in self._requests.items():
            if (
                customer == request.customer_id
                and request_id != request.request_id
                and held.dedupe_key == request.dedupe_key
                and held.status is RequestStatus.PENDING
                and not held.is_closed
            ):
                raise duplicate_pending(request.dedupe_key, held.request_id)

    async def add_answer(
        self,
        answer: Answer,
        *,
        conn: Any = None,
        notice: StoredNotice | None = None,
        read: Delivery | None = None,
    ) -> bool:
        """
        store an answer once per answerer per revision.

        :param answer: the answer
        :ptype answer: Answer
        :param conn: must be ``None``
        :ptype conn: Any
        :param notice: what its asker is told of it, stored with it or not at all; ``None`` for nothing
        :ptype notice: StoredNotice | None
        :param read: the inbox's copy it was given from, marked read, its ``version`` the one it was read at: stored with
            the answer or not at all; ``None`` for an answer given from no inbox
        :ptype read: Delivery | None
        :return: whether it was stored
        :rtype: bool
        :raises StaleRequestError: when the copy's stored version moved on; nothing is stored
        :raises ValueError: when handed a ``conn``
        """
        _refuse_conn(conn, "add_answer")
        key = (answer.customer_id, answer.request_id)
        async with self._lock:
            answers = self._answers.get(key, ())
            stored = all(item.answerer != answer.answerer or item.revision != answer.revision for item in answers)
            if stored:
                if read is not None:
                    self._swap(read, expected=read.version)
                self._answers = with_entry(self._answers, key, (*answers, answer))
                if notice is not None:
                    self._keep(notice.request, notice.deliveries)
        return stored

    async def answers(self, customer_id: UUID, request_id: UUID, *, conn: Any = None) -> list[Answer]:
        """
        a request's answers, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param request_id: the request
        :ptype request_id: UUID
        :param conn: must be ``None``
        :ptype conn: Any
        :return: the answers
        :rtype: list[Answer]
        :raises ValueError: when handed a ``conn``
        """
        _refuse_conn(conn, "answers")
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

    async def replace_delivery(
        self, delivery: Delivery, *, expected: datetime, notice: StoredNotice | None = None
    ) -> Delivery:
        """
        compare-and-set one delivery row.

        :param delivery: the changed row
        :ptype delivery: Delivery
        :param expected: the version it was read at
        :ptype expected: datetime
        :param notice: what its asker is told of it, stored with it or not at all; ``None`` for nothing
        :ptype notice: StoredNotice | None
        :return: the stored row
        :rtype: Delivery
        :raises StaleRequestError: when the stored version moved on
        """
        async with self._lock:
            stored = self._swap(delivery, expected=expected)
            if notice is not None:
                self._keep(notice.request, notice.deliveries)
        return stored

    def _swap(self, delivery: Delivery, *, expected: datetime) -> Delivery:
        """
        compare-and-set one delivery row. called under the lock.

        :param delivery: the changed row
        :ptype delivery: Delivery
        :param expected: the version it was read at
        :ptype expected: datetime
        :return: the stored row
        :rtype: Delivery
        :raises StaleRequestError: when the stored version moved on
        """
        key = (delivery.customer_id, delivery.request_id)
        rows = self._deliveries.get(key, frozen())
        current = rows.get(str(delivery.recipient))
        if current is None or current.version != expected:
            raise StaleRequestError(f"delivery {delivery.request_id}/{delivery.recipient} changed")
        stored = replace(delivery, version=next_version(current.version, delivery.version))
        self._deliveries = with_entry(self._deliveries, key, with_entry(rows, str(delivery.recipient), stored))
        return stored

    async def asked_by(self, customer_id: UUID, asker: Address) -> list[ConversationRequest]:
        """
        what somebody asked that is pending and not closed, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param asker: who asked
        :ptype asker: Address
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        found = [
            request
            for (customer, _), request in self._requests.items()
            if customer == customer_id
            and request.asker == asker
            and request.status is RequestStatus.PENDING
            and not request.is_closed
        ]
        return sorted(found, key=lambda request: (request.date_created, request.request_id))

    async def open_requests(
        self,
        customer_id: UUID,
        conversation_id: UUID,
        *,
        statuses: Collection[RequestStatus] = (RequestStatus.PENDING,),
    ) -> list[ConversationRequest]:
        """
        a conversation's requests in these statuses, oldest first.

        :param customer_id: the tenant
        :ptype customer_id: UUID
        :param conversation_id: the conversation
        :ptype conversation_id: UUID
        :param statuses: the statuses wanted; only pending by default
        :ptype statuses: Collection[RequestStatus]
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        found = [
            request
            for (customer, _), request in self._requests.items()
            if customer == customer_id and request.conversation_id == conversation_id and request.status in statuses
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

    async def forget_words(
        self, before: datetime, limit: int, *, now: datetime, keep: Collection[str] = ()
    ) -> list[ConversationRequest]:
        """
        take away the words of requests that settled before an instant, and their answers', the longest settled first.

        :param before: the instant
        :ptype before: datetime
        :param limit: the most to change
        :ptype limit: int
        :param now: the current instant
        :ptype now: datetime
        :param keep: the fields of a payload that hold no words, by the app that wrote them
        :ptype keep: Collection[str]
        :return: the requests as they are now
        :rtype: list[ConversationRequest]
        """
        async with self._lock:
            found = [request for request in self._with_words(before) if not self._waits(request)][:limit]
            return [self._without_words(request, now, keep) for request in found]

    async def unread_messages(self, before: datetime, limit: int) -> list[ConversationRequest]:
        """
        messages sent before an instant that somebody was never given, the oldest first.

        :param before: the instant
        :ptype before: datetime
        :param limit: the most to return
        :ptype limit: int
        :return: the messages
        :rtype: list[ConversationRequest]
        """
        return [request for request in self._with_words(before) if self._waits(request)][:limit]

    async def forget_words_of(
        self, request: ConversationRequest, *, now: datetime, keep: Collection[str] = ()
    ) -> ConversationRequest | None:
        """
        take away the words of one settled request and its answers', over the version read.

        :param request: the request as read
        :ptype request: ConversationRequest
        :param now: the current instant
        :ptype now: datetime
        :param keep: the fields of its payload that hold no words, by the app that wrote them
        :ptype keep: Collection[str]
        :return: the request as it is now, or ``None`` when it was changed meanwhile
        :rtype: ConversationRequest | None
        """
        async with self._lock:
            held = self._requests.get((request.customer_id, request.request_id))
            if held is None or held.version != request.version:
                return None
            return self._without_words(held, now, keep)

    def _with_words(self, before: datetime) -> list[ConversationRequest]:
        """
        the requests that settled before an instant and still have their words, the longest settled first.

        :param before: the instant
        :ptype before: datetime
        :return: the requests
        :rtype: list[ConversationRequest]
        """
        found = [
            (request.date_settled, request)
            for request in self._requests.values()
            if request.date_settled is not None and request.date_settled < before and request.date_words_gone is None
        ]
        found.sort(key=lambda pair: (pair[0], pair[1].customer_id, pair[1].request_id))
        return [request for _, request in found]

    def _waits(self, request: ConversationRequest) -> bool:
        """
        whether a message still waits for somebody to be given it.

        :param request: the message
        :ptype request: ConversationRequest
        :return: whether
        :rtype: bool
        """
        copies = self._deliveries[(request.customer_id, request.request_id)].values()
        return request.kind is RequestKind.MESSAGE and any(
            copy.status in (DeliveryStatus.PENDING, DeliveryStatus.CLAIMED) for copy in copies
        )

    def _without_words(self, request: ConversationRequest, now: datetime, keep: Collection[str]) -> ConversationRequest:
        """
        keep a request and its answers without their words.

        :param request: the request
        :ptype request: ConversationRequest
        :param now: the current instant
        :ptype now: datetime
        :param keep: the fields of its payload that stay
        :ptype keep: Collection[str]
        :return: the request as it is now
        :rtype: ConversationRequest
        """
        key = (request.customer_id, request.request_id)
        left = request_without_words(request, now=now, keep=keep)
        self._requests = with_entry(self._requests, key, left)
        answers = tuple(answer_without_words(answer) for answer in self._answers.get(key, ()))
        self._answers = with_entry(self._answers, key, answers)
        return left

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
        self,
        *,
        limit: int,
        recipient: Address | None = None,
        routed: Collection[str] | None = None,
        besides: Collection[str] = (),
    ) -> list[Delivery]:
        """
        rows no sender has taken yet, oldest first.

        :param limit: the most to return
        :ptype limit: int
        :param recipient: only this recipient's, or ``None`` for everyone's
        :ptype recipient: Address | None
        :param routed: only rows for these addresses or address kinds, or ``None`` for any
        :ptype routed: Collection[str] | None
        :param besides: addresses left out of ``routed``: another path sends theirs
        :ptype besides: Collection[str]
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
            and (routed is None or str(row.recipient) not in besides)
        ]
        found.sort(key=lambda row: row.version)
        return found[:limit]

    async def ready_deliveries(
        self,
        recipient: Address,
        *,
        now: datetime,
        limit: int,
        customer_id: UUID | None = None,
        asking: bool | None = None,
    ) -> list[Delivery]:
        """
        one recipient's rows that may be handed over now, in the order they were recorded.

        :param recipient: whose rows
        :ptype recipient: Address
        :param now: the instant a claim's confirmation time is compared against
        :ptype now: datetime
        :param limit: the most to return
        :ptype limit: int
        :param customer_id: only this tenant's rows, or ``None`` for every tenant's
        :ptype customer_id: UUID | None
        :param asking: only the conversations in which a question waits, a plain message before it included, or only
            the others; ``None`` for all. a row of no conversation is one by itself
        :ptype asking: bool | None
        :return: the rows, at most one of a conversation
        :rtype: list[Delivery]
        """
        waiting = [
            (self._requests[key], row)
            for key, rows in self._deliveries.items()
            for row in rows.values()
            if row.recipient == recipient
            and customer_id in (None, row.read_in)
            and row.status in (DeliveryStatus.PENDING, DeliveryStatus.CLAIMED)
        ]
        waiting.sort(key=lambda pair: (pair[0].date_created, pair[1].customer_id, pair[1].request_id))
        if asking is not None:
            talks = {request.conversation_id for request, row in waiting if row.asks} - {None}
            waiting = [pair for pair in waiting if (pair[1].asks or pair[0].conversation_id in talks) is asking]
        gate = ConversationGate(now)
        return [row for request, row in waiting if gate.passes(row, request.conversation_id)][:limit]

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

    async def silent_deliveries(self, now: datetime, limit: int) -> list[Delivery]:
        """
        rows whose ``look_at`` has passed, earliest first, every tenant.

        :param now: the current instant
        :ptype now: datetime
        :param limit: the most to return
        :ptype limit: int
        :return: the rows
        :rtype: list[Delivery]
        """
        found = [
            (row.look_at, row)
            for rows in self._deliveries.values()
            for row in rows.values()
            if row.look_at is not None and row.look_at <= now
        ]
        found.sort(key=lambda pair: (pair[0], pair[1].customer_id, pair[1].request_id, str(pair[1].recipient)))
        return [row for _, row in found][:limit]

    async def taken_deliveries(self, customer_id: UUID, inbox: Address) -> list[Delivery]:
        """
        an inbox's rows that an agent has and has not read, in the order they were recorded.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: whose rows
        :ptype inbox: Address
        :return: the rows
        :rtype: list[Delivery]
        """
        found = [
            (self._requests[key].date_created, row)
            for key, rows in self._deliveries.items()
            for row in rows.values()
            if row.recipient == inbox
            and row.read_in == customer_id
            and row.taken_by is not None
            and row.status in (DeliveryStatus.CLAIMED, DeliveryStatus.SENT)
        ]
        found.sort(key=lambda pair: (pair[0], pair[1].customer_id, pair[1].request_id))
        return [row for _, row in found]

    async def takers(
        self, customer_id: UUID, inbox: Address, conversations: Collection[UUID]
    ) -> Mapping[UUID, Address]:
        """
        who was last given a message of each conversation in an inbox.

        :param customer_id: the inbox's tenant
        :ptype customer_id: UUID
        :param inbox: the inbox
        :ptype inbox: Address
        :param conversations: the conversations asked about
        :ptype conversations: Collection[UUID]
        :return: the agent by conversation
        :rtype: Mapping[UUID, Address]
        """
        given = [
            (row.date_sent, row.conversation_id, row.taken_by)
            for rows in self._deliveries.values()
            for row in rows.values()
            if row.recipient == inbox and row.read_in == customer_id and row.conversation_id in conversations
        ]
        last: dict[UUID, tuple[datetime, Address]] = {}
        for sent, conversation, agent in given:
            if sent is None or conversation is None or agent is None:
                continue
            if conversation not in last or last[conversation][0] < sent:
                last[conversation] = (sent, agent)
        return {conversation: agent for conversation, (_, agent) in last.items()}
